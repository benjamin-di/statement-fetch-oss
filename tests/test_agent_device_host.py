"""Unit tests for the private `AgentDeviceHost` and `AgentDeviceHostPlugin`."""
from __future__ import annotations

import asyncio
import json
import stat
import time
from pathlib import Path
from typing import Any

import pytest

from statement_fetch import _agent_device, api, cli


class _FakeSubproc:
    def __init__(self, rc: int, out: str = "", err: str = "") -> None:
        self.returncode = rc
        self._out = out.encode("utf-8")
        self._err = err.encode("utf-8")
        self.killed = False

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._out, self._err

    def kill(self) -> None:
        self.killed = True


def _devices_payload(
    serial: str = "PIXEL-01",
    claimed_by: str | dict[str, Any] = "",
    *,
    include_linux_desktop: bool = True,
) -> str:
    dev: dict[str, Any] = {"id": serial, "platform": "android", "state": "device"}
    if claimed_by:
        dev["claimedBy"] = claimed_by
    devices: list[dict[str, Any]] = [dev]
    if include_linux_desktop:
        devices.append({"platform": "linux", "id": "local", "name": "workstation", "target": "desktop"})
    return json.dumps({"success": True, "data": {"devices": devices}})


def test_agent_device_host_plugin_registered_and_config_validation() -> None:
    reg = cli.get_plugin_registry()
    assert "agent-device" in reg.list_host_ids()
    plugin = reg.get_host("agent-device")
    assert isinstance(plugin, api.HostPlugin)
    assert plugin.id == "agent-device"
    assert plugin.target_kind == "android"
    assert reg.default_host_for("android") == "agent-device"
    assert reg.default_host_for("web") == "playwright"

    plugin.validate_config({"serial": "emulator-5554", "lock_dir": "/tmp"})
    with pytest.raises(ValueError, match="Unknown host option"):
        plugin.validate_config({"bogus": "1"})
    with pytest.raises(ValueError, match="Invalid Android device serial"):
        plugin.validate_config({"serial": "bad serial with spaces"})
    with pytest.raises(ValueError, match="Invalid Android device serial"):
        plugin.validate_config({"serial": "--flag-like"})


def test_agent_device_flock_contention_raises_device_busy_and_releases_on_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    async def _fake_exec(*cmd: str, **_kw: Any) -> _FakeSubproc:
        argv = list(cmd)
        calls.append(argv)
        if argv[1:3] == ["devices", "--json"]:
            return _FakeSubproc(0, _devices_payload("SER-123"))
        if argv[1] == "open":
            return _FakeSubproc(0, "ok")
        if argv[1] == "close":
            return _FakeSubproc(0, "closed")
        return _FakeSubproc(0, "")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    target = _agent_device.AndroidTarget(package="com.example.wallet")

    async def _run() -> None:
        host1 = _agent_device.AgentDeviceHost(serial="SER-123", lock_dir=tmp_path)
        host2 = _agent_device.AgentDeviceHost(serial="SER-123", lock_dir=tmp_path)
        sess1 = await host1.open(target)
        assert isinstance(sess1, _agent_device.AgentDeviceSession)
        assert sess1.session_id.startswith("sf-")

        # Second host targeting same serial hits non-blocking flock -> HostBusyError
        with pytest.raises(api.HostBusyError, match="already locked"):
            await host2.open(target)

        await host1.close()
        # Close sent `agent-device close --session <id>`
        assert any(c[1] == "close" and sess1.session_id in c for c in calls)

        # After host1 releases lock, host2 acquires cleanly with a distinct session id
        sess2 = await host2.open(target)
        assert isinstance(sess2, _agent_device.AgentDeviceSession)
        assert sess2.session_id != sess1.session_id
        await host2.close()

    asyncio.run(_run())


def test_agent_device_foreign_claimed_by_raises_device_busy_and_releases_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_exec(*cmd: str, **_kw: Any) -> _FakeSubproc:
        argv = list(cmd)
        if argv[1:3] == ["devices", "--json"]:
            return _FakeSubproc(0, _devices_payload("SER-CLAIMED", claimed_by="foreign-agent-99"))
        return _FakeSubproc(0, "")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    target = _agent_device.AndroidTarget(package="com.example.wallet")

    async def _run() -> None:
        host = _agent_device.AgentDeviceHost(serial="SER-CLAIMED", lock_dir=tmp_path)
        with pytest.raises(api.HostBusyError, match="foreign-agent-99"):
            await host.open(target)
        # Lock must have been released on preflight failure
        assert host._lock_fd is None

    asyncio.run(_run())


def test_agent_device_pull_download_ignores_stale_files_and_cleans_only_new_phone_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    phone_files: dict[str, bytes] = {
        "/sdcard/Download/stale-old.pdf": b"%PDF-1.4\nstale\n%%EOF\n",
        "/sdcard/Documents/keep-me.pdf": b"%PDF-1.4\nkeep\n%%EOF\n",
    }
    deleted_on_phone: list[str] = []

    async def _fake_exec(*cmd: str, **_kw: Any) -> _FakeSubproc:
        argv = list(cmd)
        if argv[0] == "agent-device":
            if argv[1:3] == ["devices", "--json"]:
                return _FakeSubproc(0, _devices_payload("SER-DL"))
            return _FakeSubproc(0, "ok")
        # adb commands
        args = argv[3:] if len(argv) > 3 and argv[1] == "-s" else argv[1:]
        if args[0] == "shell":
            shell_cmd = args[1]
            if "find " in shell_cmd:
                folder = shell_cmd.split("find ", 1)[1].split()[0].strip("'\"")
                matches = [p for p in sorted(phone_files) if p.startswith(folder + "/")]
                return _FakeSubproc(0, "\n".join(matches) + ("\n" if matches else ""))
            if shell_cmd.startswith("stat -c %s -- "):
                remote = shell_cmd[len("stat -c %s -- ") :].split()[0].strip("'\"")
                if remote in phone_files:
                    return _FakeSubproc(0, f"{len(phone_files[remote])}\n")
                return _FakeSubproc(1, "", "No such file")
            if shell_cmd.startswith("rm -f -- "):
                remote = shell_cmd[len("rm -f -- ") :].strip().strip("'\"")
                deleted_on_phone.append(remote)
                phone_files.pop(remote, None)
                return _FakeSubproc(0, "")
        if args[0] == "pull":
            remote, local = args[1], Path(args[2])
            local.write_bytes(phone_files[remote])
            return _FakeSubproc(0, "1 file pulled")
        return _FakeSubproc(0, "")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    target = _agent_device.AndroidTarget(package="com.example.wallet")
    fresh_pdf = b"%PDF-1.4\n% fresh export\n%%EOF\n"

    async def _run() -> None:
        host = _agent_device.AgentDeviceHost(serial="SER-DL", lock_dir=tmp_path, poll_interval=0.02)
        sess = await host.open(target)
        try:
            async def _trigger_export() -> None:
                # Partial file and unrelated concurrent photo should be ignored and NOT deleted
                phone_files["/sdcard/Download/export.pdf.tmp"] = b"partial"
                phone_files["/sdcard/Download/concurrent-photo.jpg"] = b"jpegbytes"
                phone_files["/sdcard/Download/fresh-statement.pdf"] = fresh_pdf

            local_path = await sess.pull_download(_trigger_export, suffixes=(".pdf",), timeout_s=5.0, cleanup=True)
            assert local_path.is_file()
            assert local_path.read_bytes() == fresh_pdf
            assert stat.S_IMODE(local_path.stat().st_mode) == 0o600
            assert stat.S_IMODE(local_path.parent.stat().st_mode) == 0o700

            # Pre-existing stale files and unrelated concurrent files MUST NOT be deleted;
            # ONLY the chosen pulled file is cleaned up.
            assert "/sdcard/Download/stale-old.pdf" in phone_files
            assert "/sdcard/Documents/keep-me.pdf" in phone_files
            assert "/sdcard/Download/concurrent-photo.jpg" in phone_files
            assert "/sdcard/Download/stale-old.pdf" not in deleted_on_phone
            assert "/sdcard/Documents/keep-me.pdf" not in deleted_on_phone
            assert "/sdcard/Download/concurrent-photo.jpg" not in deleted_on_phone
            assert deleted_on_phone == ["/sdcard/Download/fresh-statement.pdf"]
            assert "/sdcard/Download/fresh-statement.pdf" not in phone_files

            # Timeout when no new matching file appears (even though stale-old.pdf exists)
            async def _noop_trigger() -> None:
                return None

            with pytest.raises(api.DownloadTimeoutError):
                await sess.pull_download(_noop_trigger, suffixes=(".pdf",), timeout_s=0.1, cleanup=True)
        finally:
            await host.close()

    asyncio.run(_run())


def test_agent_device_check_health_verifies_adb_awake_agent_device_and_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _agent_device.AgentDeviceHostPlugin()
    monkeypatch.setattr(_agent_device.shutil, "which", lambda name: f"/usr/bin/{name}")

    state: dict[str, Any] = {
        "devices_json": _devices_payload("PIXEL-9"),
        "adb_state": (0, "device\n", ""),
        "power": (0, "Display Power: state=ON\nmWakefulness=Awake\n", ""),
    }

    def _fake_sync(cmd: list[str], *, timeout_s: float = 15.0) -> tuple[int, str, str]:
        if cmd[0].endswith("agent-device") and cmd[1:3] == ["devices", "--json"]:
            return (0, state["devices_json"], "")
        if "get-state" in cmd:
            return state["adb_state"]
        if "power" in cmd:
            return state["power"]
        return (0, "", "")

    monkeypatch.setattr(_agent_device, "_run_subprocess_sync", _fake_sync)

    # 1. Healthy device
    ok_res = plugin.check_health({"serial": "PIXEL-9"})
    assert ok_res["ok"] is True
    assert ok_res["serial"] == "PIXEL-9"
    assert ok_res["awake"] is True

    # 2. Foreign claimedBy -> unhealthy
    state["devices_json"] = _devices_payload("PIXEL-9", claimed_by="other-session")
    claimed_res = plugin.check_health({"serial": "PIXEL-9"})
    assert claimed_res["ok"] is False
    assert "other-session" in claimed_res["error"]

    # 3. Screen asleep -> still ok=True (open() wakes display), reports awake=False
    state["devices_json"] = _devices_payload("PIXEL-9")
    state["power"] = (0, "Display Power: state=OFF\nmWakefulness=Asleep\n", "")
    asleep_res = plugin.check_health({"serial": "PIXEL-9"})
    assert asleep_res["ok"] is True
    assert asleep_res["awake"] is False

    # 4. ADB offline -> unhealthy
    state["power"] = (0, "mWakefulness=Awake\n", "")
    state["adb_state"] = (1, "offline\n", "error: device offline")
    offline_res = plugin.check_health({"serial": "PIXEL-9"})
    assert offline_res["ok"] is False
    assert "not online" in offline_res["error"].lower()

    # 5. Object-shaped claimedBy (real agent-device output) -> unhealthy
    state["adb_state"] = (0, "device\n", "")
    state["devices_json"] = _devices_payload("PIXEL-9", claimed_by={"session": "t3-abc123", "workspace": "/tmp"})
    obj_claimed = plugin.check_health({"serial": "PIXEL-9"})
    assert obj_claimed["ok"] is False
    assert "t3-abc123" in obj_claimed["error"]

    # 6. Only linux desktop device present -> unhealthy (never select non-Android entry)
    state["devices_json"] = json.dumps(
        {"success": True, "data": {"devices": [{"platform": "linux", "id": "local", "name": "workstation"}]}}
    )
    no_android = plugin.check_health({})
    assert no_android["ok"] is False
    assert "no matching android device" in no_android["error"].lower()


def test_agent_device_lock_rejects_symlink_and_open_uses_activity_and_scroll_loops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    (tmp_path / "sf-android-SER-SYM.lock").symlink_to(victim)

    host_sym = _agent_device.AgentDeviceHost(serial="SER-SYM", lock_dir=tmp_path)
    with pytest.raises(OSError):
        host_sym._acquire_lock("SER-SYM")
    assert victim.read_text(encoding="utf-8") == "keep"

    seen_cmds: list[list[str]] = []

    async def _fake_exec(*cmd: str, **_kw: Any) -> _FakeSubproc:
        argv = list(cmd)
        seen_cmds.append(argv)
        if argv[0] == "agent-device" and argv[1:3] == ["devices", "--json"]:
            return _FakeSubproc(0, _devices_payload("SER-ACT"))
        if argv[0] == "adb" and "find " in " ".join(argv):
            return _FakeSubproc(1, "", "error: device offline")
        return _FakeSubproc(0, "ok")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    async def _run() -> None:
        host = _agent_device.AgentDeviceHost(serial="SER-ACT", lock_dir=tmp_path)
        sess = await host.open(_agent_device.AndroidTarget(package="com.example.wallet", activity=".MainActivity"))
        try:
            open_cmds = [c for c in seen_cmds if c[0] == "agent-device" and c[1] == "open"]
            assert len(open_cmds) == 1
            assert open_cmds[0][2] == "com.example.wallet"
            assert "--activity" in open_cmds[0]
            assert ".MainActivity" in open_cmds[0]

            await sess.scroll("down", amount=3)
            scroll_cmds = [c for c in seen_cmds if c[0] == "agent-device" and "scroll" in c]
            assert len(scroll_cmds) == 3
            assert all(c[1:3] == ["scroll", "down"] and "3" not in c for c in scroll_cmds)

            # adb error on before-snapshot MUST fail closed instead of returning empty set
            async def _noop() -> None:
                return None

            with pytest.raises(RuntimeError, match="adb snapshot failed"):
                await sess.pull_download(_noop, suffixes=(".pdf",), timeout_s=1.0, cleanup=True)
        finally:
            await host.close()

    asyncio.run(_run())


def test_agent_device_snapshot_force_full_size_stability_and_expected_packages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_cmds: list[list[str]] = []
    # Simulated growing file: poll 1 -> 100 bytes, poll 2 -> 200 bytes, poll 3 -> 200 bytes (stable)
    size_sequence = [100, 200, 200]
    stat_calls = 0
    pull_count = 0
    foreground_pkg = "com.example.wallet"
    phone_files: dict[str, bytes] = {}

    async def _fake_exec(*cmd: str, **_kw: Any) -> _FakeSubproc:
        nonlocal stat_calls, pull_count
        argv = list(cmd)
        seen_cmds.append(argv)
        if argv[0] == "agent-device":
            if argv[1:3] == ["devices", "--json"]:
                return _FakeSubproc(0, _devices_payload("SER-STABLE"))
            if argv[1] == "snapshot":
                return _FakeSubproc(0, "full tree")
            return _FakeSubproc(0, "ok")
        args = argv[3:] if len(argv) > 3 and argv[1] == "-s" else argv[1:]
        if args[0] == "shell":
            shell_cmd = args[1]
            if "dumpsys" in " ".join(args):
                return _FakeSubproc(0, f"  mCurrentFocus=Window{{abc u0 {foreground_pkg}/.MainActivity}}\n")
            if "find " in shell_cmd:
                folder = shell_cmd.split("find ", 1)[1].split()[0].strip("'\"")
                matches = [p for p in sorted(phone_files) if p.startswith(folder + "/")]
                return _FakeSubproc(0, "\n".join(matches) + ("\n" if matches else ""))
            if shell_cmd.startswith("stat -c %s -- "):
                idx = min(stat_calls, len(size_sequence) - 1)
                reported = size_sequence[idx]
                stat_calls += 1
                # File content reaches final 200 bytes on poll 2
                if reported == 200:
                    phone_files["/sdcard/Download/growing.pdf"] = b"%PDF-1.4\n" + (b"x" * 185) + b"\n%%EOF"
                return _FakeSubproc(0, f"{reported}\n")
            if shell_cmd.startswith("rm -f -- "):
                remote = shell_cmd[len("rm -f -- ") :].strip().strip("'\"")
                phone_files.pop(remote, None)
                return _FakeSubproc(0, "")
        if args[0] == "pull":
            pull_count += 1
            remote, local = args[1], Path(args[2])
            local.write_bytes(phone_files[remote])
            return _FakeSubproc(0, "1 file pulled")
        return _FakeSubproc(0, "")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    target = _agent_device.AndroidTarget(
        package="com.example.wallet",
        expected_packages=("com.android.documentsui",),
    )

    async def _run() -> None:
        nonlocal foreground_pkg
        host = _agent_device.AgentDeviceHost(serial="SER-STABLE", lock_dir=tmp_path, poll_interval=0.02)
        sess = await host.open(target)
        assert isinstance(sess, _agent_device.AgentDeviceSession)
        try:
            # 1. snapshot() must pass --force-full
            snap = await sess.snapshot()
            assert snap == "full tree"
            snap_cmds = [c for c in seen_cmds if c[0] == "agent-device" and c[1] == "snapshot"]
            assert len(snap_cmds) == 1
            assert "--force-full" in snap_cmds[0]

            # 2. expected_packages enforcement via assert_expected_package()
            assert sess.allowed_packages == frozenset({"com.example.wallet", "com.android.documentsui"})
            assert await sess.assert_expected_package() == "com.example.wallet"
            foreground_pkg = "com.android.documentsui"
            assert await sess.assert_expected_package() == "com.android.documentsui"
            foreground_pkg = "com.evil.other"
            with pytest.raises(RuntimeError, match="Unexpected foreground Android package"):
                await sess.assert_expected_package()

            # 3. pull_download() must wait for 2 consecutive identical sizes (100 -> 200 -> 200)
            async def _trigger() -> None:
                phone_files["/sdcard/Download/growing.pdf"] = b"x" * 100

            pulled = await sess.pull_download(_trigger, suffixes=(".pdf",), timeout_s=5.0, cleanup=True)
            assert stat_calls == 3
            assert pull_count == 1
            assert len(pulled.read_bytes()) == 200

            # 4. Leading-dash selectors are rejected to prevent CLI flag injection; negative fill values are allowed
            with pytest.raises(ValueError, match="flag-like selector"):
                await sess.tap("--relaunch")
            await sess.fill("Amount", "-42.50")
        finally:
            await host.close()

    asyncio.run(_run())


def test_cli_providers_includes_target_kind_and_target(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class _DummyAndroidProvider:
        spec = api.ProviderSpec(
            id="demo-android",
            display_name="Demo Android Wallet",
            target=_agent_device.AndroidTarget(package="com.demo.wallet"),
            artifacts=(api.ArtifactSpec(id="pdf", default=True),),
        )

        async def is_logged_in(self, session: Any) -> bool:
            return True

        async def fetch(self, session: Any, req: api.FetchRequest, stage: api.Stage) -> None:
            return None

        async def logoff(self, session: Any) -> None:
            return None

    reg = api.PluginRegistry()
    reg.register_provider(_DummyAndroidProvider())
    from statement_fetch.providers.example_bank import ExampleBankProvider

    web_prov = ExampleBankProvider()
    reg.register_provider(web_prov)
    monkeypatch.setattr(cli, "get_plugin_registry", lambda: reg)

    assert cli.run_providers(json_output=True) == 0
    payload = json.loads(capsys.readouterr().out)
    by_id = {p["id"]: p for p in payload["providers"]}
    assert by_id["demo-android"]["target_kind"] == "android"
    assert by_id["demo-android"]["target"]["package"] == "com.demo.wallet"
    assert by_id["example-bank"]["target_kind"] == "web"
    assert by_id["example-bank"]["target"]["login_url"] == web_prov.spec.login_url

    assert cli.run_providers(json_output=False) == 0
    text_out = capsys.readouterr().out
    assert "com.demo.wallet" in text_out
    assert web_prov.spec.login_url in text_out


def test_agent_device_module_imports_without_fcntl_for_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Importing _agent_device and registering CLI plugins must not fail on Windows (no fcntl)."""
    import importlib
    import sys

    monkeypatch.setitem(sys.modules, "fcntl", None)
    reloaded = importlib.reload(_agent_device)
    try:
        assert reloaded._fcntl is None
        host = reloaded.AgentDeviceHost(serial="emulator-5554")
        with pytest.raises(RuntimeError, match="POSIX fcntl"):
            host._acquire_lock("emulator-5554")
    finally:
        monkeypatch.undo()
        importlib.reload(_agent_device)


def test_agent_device_current_package_order_and_open_wakes_display(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_cmds: list[list[str]] = []
    mode = "displays"

    async def _fake_exec(*cmd: str, **_kw: Any) -> _FakeSubproc:
        argv = list(cmd)
        seen_cmds.append(argv)
        if argv[0] == "agent-device" and argv[1:3] == ["devices", "--json"]:
            return _FakeSubproc(0, _devices_payload("SER-WAKE"))
        if argv[0] == "adb" and "dumpsys" in argv:
            joined = " ".join(argv)
            if mode == "displays" and "window displays" in joined:
                return _FakeSubproc(0, "  mCurrentFocus=Window{1 u0 com.revolut.revolut/.Main}\n")
            if mode == "activities" and "activity activities" in joined:
                return _FakeSubproc(0, "  topResumedActivity=ActivityRecord{2 u0 com.revolut.revolut/.Home}\n")
            if mode == "windows" and "window windows" in joined:
                return _FakeSubproc(0, "  mFocusedApp=ActivityRecord{3 u0 com.revolut.revolut/.Docs}\n")
            return _FakeSubproc(0, "")
        return _FakeSubproc(0, "ok")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    async def _run() -> None:
        nonlocal mode
        host = _agent_device.AgentDeviceHost(serial="SER-WAKE", lock_dir=tmp_path)
        sess = await host.open(_agent_device.AndroidTarget(package="com.revolut.revolut"))
        try:
            # open() must wake the display and dismiss keyguard BEFORE agent-device open
            open_idx = next(i for i, c in enumerate(seen_cmds) if c[0] == "agent-device" and c[1] == "open")
            pre_open = [" ".join(c) for c in seen_cmds[:open_idx]]
            assert any("KEYCODE_WAKEUP" in s for s in pre_open)
            assert any("dismiss-keyguard" in s for s in pre_open)

            # 1. Fast path: dumpsys window displays succeeds on first call
            seen_cmds.clear()
            mode = "displays"
            assert await sess.current_package() == "com.revolut.revolut"
            dumpsys_calls = [" ".join(c) for c in seen_cmds if "dumpsys" in c]
            assert len(dumpsys_calls) == 1
            assert "dumpsys window displays" in dumpsys_calls[0]

            # 2. Fallback to dumpsys activity activities
            seen_cmds.clear()
            mode = "activities"
            assert await sess.current_package() == "com.revolut.revolut"
            dumpsys_calls = [" ".join(c) for c in seen_cmds if "dumpsys" in c]
            assert len(dumpsys_calls) == 2
            assert "dumpsys window displays" in dumpsys_calls[0]
            assert "dumpsys activity activities" in dumpsys_calls[1]

            # 3. Fallback to dumpsys window windows
            seen_cmds.clear()
            mode = "windows"
            assert await sess.current_package() == "com.revolut.revolut"
            dumpsys_calls = [" ".join(c) for c in seen_cmds if "dumpsys" in c]
            assert len(dumpsys_calls) == 3
            assert "dumpsys window windows" in dumpsys_calls[2]
        finally:
            await host.close()

    asyncio.run(_run())


def test_agent_device_pull_download_silently_skips_pending_and_checks_statement_sink_first(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert _agent_device.DEFAULT_PHONE_DOWNLOAD_DIRS[0] == "/sdcard/Download/StatementSink"

    phone_files: dict[str, bytes] = {}
    poll_count = 0

    async def _fake_exec(*cmd: str, **_kw: Any) -> _FakeSubproc:
        nonlocal poll_count
        argv = list(cmd)
        if argv[0] == "agent-device":
            if argv[1:3] == ["devices", "--json"]:
                return _FakeSubproc(0, _devices_payload("SER-SINK"))
            return _FakeSubproc(0, "ok")
        args = argv[3:] if len(argv) > 3 and argv[1] == "-s" else argv[1:]
        if args[0] == "shell":
            shell_cmd = args[1]
            if "find " in shell_cmd:
                folder = shell_cmd.split("find ", 1)[1].split()[0].strip("'\"")
                if folder == "/sdcard/Download/StatementSink" and "/sdcard/Download/StatementSink/.pending-1-stmt.csv" in phone_files:
                    poll_count += 1
                    if poll_count >= 2:
                        # MediaStore flips IS_PENDING=0 -> removes .pending- prefix
                        phone_files.pop("/sdcard/Download/StatementSink/.pending-1-stmt.csv", None)
                        phone_files["/sdcard/Download/StatementSink/1-stmt.csv"] = b"Type,Amount\nTOPUP,10.00\n"
                matches = [p for p in sorted(phone_files) if p.startswith(folder + "/")]
                return _FakeSubproc(0, "\n".join(matches) + ("\n" if matches else ""))
            if shell_cmd.startswith("stat -c %s -- "):
                remote = shell_cmd[len("stat -c %s -- ") :].split()[0].strip("'\"")
                if remote in phone_files:
                    return _FakeSubproc(0, f"{len(phone_files[remote])}\n")
                return _FakeSubproc(1, "", "No such file")
            if shell_cmd.startswith("rm -f -- "):
                remote = shell_cmd[len("rm -f -- ") :].strip().strip("'\"")
                phone_files.pop(remote, None)
                return _FakeSubproc(0, "")
        if args[0] == "pull":
            remote, local = args[1], Path(args[2])
            local.write_bytes(phone_files[remote])
            return _FakeSubproc(0, "1 file pulled")
        return _FakeSubproc(0, "")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    from statement_fetch._diagnostics import DiagnosticRecorder

    diag = DiagnosticRecorder()

    async def _run() -> None:
        host = _agent_device.AgentDeviceHost(serial="SER-SINK", lock_dir=tmp_path, poll_interval=0.02)
        sess = await host.open(_agent_device.AndroidTarget(package="com.revolut.revolut"))
        assert isinstance(sess, _agent_device.AgentDeviceSession)
        sess.attach_diagnostics(diag)
        try:
            async def _trigger() -> None:
                phone_files["/sdcard/Download/StatementSink/.pending-1-stmt.csv"] = b"partial"
                phone_files["/sdcard/Download/StatementSink/inprogress.csv.tmp"] = b"partial"

            with caplog.at_level("WARNING", logger="statement-fetch.agent-device"):
                pulled = await sess.pull_download(_trigger, suffixes=(".csv",), timeout_s=5.0, cleanup=True)
            assert pulled.read_bytes() == b"Type,Amount\nTOPUP,10.00\n"
            assert not any("pull_download ignored unexpected file" in r.message for r in caplog.records)
            assert not any(ev.get("action") == "pull_download.unexpected" for ev in diag.to_dict().get("steps", []))
        finally:
            await host.close()

    asyncio.run(_run())


def test_agent_device_check_health_required_packages_and_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _agent_device.AgentDeviceHostPlugin()
    monkeypatch.setattr(_agent_device.shutil, "which", lambda name: f"/usr/bin/{name}")
    installed_set = {"com.revolut.revolut", "io.github.statementfetch.sink"}
    pm_calls: list[list[str]] = []

    def _fake_sync(cmd: list[str], *, timeout_s: float = 15.0) -> tuple[int, str, str]:
        if cmd[0].endswith("agent-device") and cmd[1:3] == ["devices", "--json"]:
            return (0, _devices_payload("PIXEL-9"), "")
        if "get-state" in cmd:
            return (0, "device\n", "")
        if "power" in cmd:
            return (0, "mWakefulness=Asleep\n", "")
        if "shell" in cmd and "pm path" in cmd[-1]:
            pm_calls.append(cmd)
            lines = []
            for pkg in ("com.revolut.revolut", "io.github.statementfetch.sink", "com.missing.app"):
                if pkg in cmd[-1]:
                    lines.append(f"OK:{pkg}" if pkg in installed_set else f"MISSING:{pkg}")
            return (0, "\n".join(lines) + "\n", "")
        return (0, "", "")

    monkeypatch.setattr(_agent_device, "_run_subprocess_sync", _fake_sync)

    # All required packages present -> single adb shell call, ok=True
    res_ok = plugin.check_health(
        {"serial": "PIXEL-9"},
        required_packages=("com.revolut.revolut", "io.github.statementfetch.sink"),
    )
    assert res_ok["ok"] is True
    assert res_ok["awake"] is False
    assert res_ok["missing_packages"] == []
    assert len(pm_calls) == 1

    # Missing package via env var -> ok=False
    monkeypatch.setenv("STATEMENT_FETCH_ANDROID_REQUIRED_PACKAGES", "com.revolut.revolut,com.missing.app")
    res_missing = plugin.check_health({"serial": "PIXEL-9"})
    assert res_missing["ok"] is False
    assert res_missing["missing_packages"] == ["com.missing.app"]
    assert "com.missing.app" in res_missing["error"]


def test_agent_device_login_waiter_throttles_and_gates_snapshot_on_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    real_sleep = asyncio.sleep

    async def _fake_sleep(secs: float) -> None:
        slept.append(secs)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    pkgs = ["com.android.launcher", "com.revolut.revolut", "com.revolut.revolut"]
    pkg_idx = 0
    check_calls = 0

    sess = _agent_device.AgentDeviceSession(
        session_id="sf-test",
        serial="PIXEL-9",
        download_dir=tmp_path,
        allowed_packages=frozenset({"com.revolut.revolut"}),
    )
    assert isinstance(sess, api.LoginWaiter)

    async def _fake_current_package() -> str:
        nonlocal pkg_idx
        val = pkgs[min(pkg_idx, len(pkgs) - 1)]
        pkg_idx += 1
        return val

    monkeypatch.setattr(sess, "current_package", _fake_current_package)

    async def _check_logged_in() -> bool:
        nonlocal check_calls
        check_calls += 1
        return check_calls >= 2

    waiting_called = 0

    def _on_waiting() -> None:
        nonlocal waiting_called
        waiting_called += 1

    ok = asyncio.run(
        sess.wait_for_login(
            _check_logged_in,
            display_name="Revolut",
            timeout_s=30.0,
            poll_interval=0.5,
            on_waiting=_on_waiting,
        )
    )
    assert ok is True
    assert waiting_called == 1
    # First probe saw com.android.launcher -> skipped check_logged_in completely!
    assert check_calls == 2
    # Throttled to ~2.5s instead of 0.5s
    assert all(s >= 2.5 for s in slept)


def test_agent_device_pull_download_ui_probes_and_serialization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from statement_fetch._diagnostics import DiagnosticRecorder

    # (a) Fast download -> zero probes
    # (b) Slow download arriving after first offset -> exactly one probe, still succeeds
    # (c) Never arrives -> probes for both offsets + "timeout", raises DownloadTimeoutError, focus has pkg/Activity
    # (d) Raising or hanging snapshot does not change download outcome
    # (e) Concurrent agent-device CLI calls on the same session never interleave

    async def _run_case(mode: str) -> tuple[DiagnosticRecorder, _agent_device.AgentDeviceSession, list[str], Any]:
        rec = DiagnosticRecorder()
        sess = _agent_device.AgentDeviceSession(
            session_id=f"sf-{mode}",
            serial="SER-PROBE",
            download_dir=tmp_path / mode,
            phone_download_dirs=("/sdcard/Download",),
            poll_interval=0.02,
            diagnostics=rec,
        )
        sess.download_probe_interval_s = 0.04
        sess.download_probe_dense_window_s = 0.20
        sess.download_probe_sparse_interval_s = 0.12
        sess._download_probe_timeout_s = 0.08

        phone_files: dict[str, bytes] = {}
        snap_labels_seen: list[str] = []
        poll_n = 0
        snap_n = 0

        async def _fake_subproc(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
            nonlocal poll_n, snap_n
            joined = " ".join(cmd)
            if cmd[0] == "agent-device" and len(cmd) > 1 and cmd[1] == "snapshot":
                snap_n += 1
                snap_labels_seen.append(f"snap#{snap_n}")
                if mode == "snap_raises":
                    return 1, "", "uiautomator crashed"
                if mode == "snap_hangs":
                    await asyncio.sleep(5.0)
                    return 0, "", ""
                btn_id = f"com.example.bank:id/genBtn{snap_n}" if mode == "timeout" else "com.example.bank:id/genBtn"
                return (
                    0,
                    f'@e1 [button] "{btn_id}" [disabled]\n'
                    '@e2 [label] "Generating statement, please wait"\n'
                    '@e3 [text] "Alice Example €5,000.00"\n',
                    "",
                )
            if "dumpsys window displays" in joined:
                return 0, "  mCurrentFocus=Window{1 u0 com.example.bank/.StatementsActivity}\n", ""
            if "find /sdcard/Download" in joined:
                poll_n += 1
                if mode == "fast" and poll_n >= 2:
                    phone_files["/sdcard/Download/fast.csv"] = b"a,b\n1,2\n"
                elif mode in ("after_first", "snap_raises", "snap_hangs") and snap_n >= 1:
                    phone_files["/sdcard/Download/delayed.csv"] = b"a,b\n1,2\n"
                matches = sorted(phone_files)
                return 0, ("\n".join(matches) + "\n") if matches else "", ""
            if "stat -c %s -- " in joined:
                for p, data in phone_files.items():
                    if p in joined:
                        return 0, f"{len(data)}\n", ""
                return 1, "", "No such file"
            if cmd[0] == "adb" and "pull" in cmd:
                remote, local = cmd[-2], Path(cmd[-1])
                local.write_bytes(phone_files[remote])
                return 0, "1 file pulled", ""
            if "rm -f -- " in joined:
                return 0, "", ""
            return 0, "", ""

        monkeypatch.setattr(_agent_device, "_run_subprocess_async", _fake_subproc)

        async def _trigger() -> None:
            return None

        if mode == "timeout":
            with pytest.raises(api.DownloadTimeoutError):
                await sess.pull_download(_trigger, suffixes=(".csv",), timeout_s=1.25)
            return rec, sess, snap_labels_seen, None
        pulled = await sess.pull_download(_trigger, suffixes=(".csv",), timeout_s=2.0)
        return rec, sess, snap_labels_seen, pulled

    async def _all_cases() -> None:
        # (a) fast arrival -> no probe
        rec_a, sess_a, snaps_a, pulled_a = await _run_case("fast")
        assert pulled_a is not None and pulled_a.is_file()
        assert snaps_a == []
        assert "ui_probes" not in rec_a.to_dict(include_steps=True)
        assert sess_a.debug_snapshots() == {}

        # (b) arrives after first sample -> sampled once, but a successful wait keeps no probes,
        # no raw snapshots and no per-sample command steps (only the ui_samples summary step)
        rec_b, sess_b, snaps_b, pulled_b = await _run_case("after_first")
        assert pulled_b is not None and pulled_b.is_file()
        assert len(snaps_b) == 1
        dict_b = rec_b.to_dict(include_steps=True)
        assert "ui_probes" not in dict_b
        assert sess_b.debug_snapshots() == {}
        assert not any("snapshot" in str(st.get("detail", "")) for st in dict_b.get("steps", []))
        assert any(
            st["action"] == "pull_download.ui_samples" and st.get("detail") == "samples=1 distinct=1"
            for st in dict_b["steps"]
        )

        # (c) never arrives -> distinct wait probes + timeout probe, raises DownloadTimeoutError
        rec_c, sess_c, snaps_c, _ = await _run_case("timeout")
        assert len(snaps_c) >= 3
        probes_c = rec_c.to_dict(include_steps=True)["ui_probes"]
        assert len(probes_c) >= 3
        assert probes_c[0]["at"].startswith("wait+")
        assert probes_c[-1]["at"] == "timeout"
        assert probes_c[-1]["focus"] == "com.example.bank/.StatementsActivity"
        assert "Alice Example" not in json.dumps(probes_c)
        assert len(sess_c.debug_snapshots()) == min(len(snaps_c), 6)

        # (d) snapshot raises -> download still succeeds
        _rec_d1, _sess_d1, snaps_d1, pulled_d1 = await _run_case("snap_raises")
        assert pulled_d1 is not None and pulled_d1.is_file()
        assert len(snaps_d1) == 1

        # (d2) snapshot hangs -> bounded and download still succeeds
        _rec_d2, _sess_d2, snaps_d2, pulled_d2 = await _run_case("snap_hangs")
        assert pulled_d2 is not None and pulled_d2.is_file()
        assert len(snaps_d2) == 1

        # (e) Concurrent agent-device CLI calls on the same session are serialized
        in_flight = 0
        max_in_flight = 0

        async def _slow_ad(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
            nonlocal in_flight, max_in_flight
            if cmd[0] == "agent-device":
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                try:
                    await asyncio.sleep(0.03)
                finally:
                    in_flight -= 1
                return 0, '@e1 [button] "Ok"\n', ""
            return 0, "", ""

        monkeypatch.setattr(_agent_device, "_run_subprocess_async", _slow_ad)
        sess_lock = _agent_device.AgentDeviceSession(
            session_id="sf-lock",
            serial="SER-LOCK",
            download_dir=tmp_path / "lock",
        )
        await asyncio.gather(sess_lock.snapshot(), sess_lock.tap("@e1"), sess_lock.snapshot())
        assert max_in_flight == 1

    asyncio.run(_all_cases())


def test_agent_device_diagnostic_snapshot_gates_by_allowed_packages_and_runner_focus(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    from statement_fetch._diagnostics import DiagnosticRecorder

    # 1. Foreground package outside allowed_packages -> zero snapshot() calls, focus recorded, nodes==0, nothing in debug_snapshots
    rec_out = DiagnosticRecorder()
    sess_out = _agent_device.AgentDeviceSession(
        session_id="sf-gate-out",
        serial="SER-GATE",
        download_dir=tmp_path / "out",
        allowed_packages=frozenset({"com.example.bank"}),
        diagnostics=rec_out,
    )
    snap_calls_out = 0

    async def _subproc_out(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
        nonlocal snap_calls_out
        joined = " ".join(cmd)
        if "dumpsys window displays" in joined:
            return 0, "  mCurrentFocus=Window{1 u0 com.other.messenger/.ChatActivity}\n", ""
        if cmd[0] == "agent-device" and len(cmd) > 1 and cmd[1] == "snapshot":
            snap_calls_out += 1
            return 0, '@e1 [text] "Private Message"\n', ""
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", _subproc_out)
    focus_out, ui_out = asyncio.run(sess_out.diagnostic_snapshot())
    assert focus_out == "com.other.messenger/.ChatActivity"
    assert ui_out is None
    assert snap_calls_out == 0

    sample_out = asyncio.run(sess_out._sample_download_ui("wait+4s"))
    assert snap_calls_out == 0
    assert sample_out is not None
    key_out, summary_out, raw_out = sample_out
    assert raw_out is None
    assert key_out == ("com.other.messenger/.ChatActivity", "")
    assert summary_out["focus"] == "com.other.messenger/.ChatActivity"
    assert summary_out["nodes"] == 0
    assert summary_out["fp"] == ""
    # Sampling alone commits nothing (probes are committed only when a wait times out).
    assert sess_out.debug_snapshots() == {}
    assert "ui_probes" not in rec_out.to_dict(include_steps=True)

    # 2. Foreground package inside allowed_packages -> snapshot taken
    rec_in = DiagnosticRecorder()
    sess_in = _agent_device.AgentDeviceSession(
        session_id="sf-gate-in",
        serial="SER-GATE",
        download_dir=tmp_path / "in",
        allowed_packages=frozenset({"com.example.bank"}),
        diagnostics=rec_in,
    )
    snap_calls_in = 0

    async def _subproc_in(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
        nonlocal snap_calls_in
        joined = " ".join(cmd)
        if "dumpsys window displays" in joined:
            return 0, "  mCurrentFocus=Window{1 u0 com.example.bank/.StatementsActivity}\n", ""
        if cmd[0] == "agent-device" and len(cmd) > 1 and cmd[1] == "snapshot":
            snap_calls_in += 1
            return 0, '@e1 [button] "Export"\n', ""
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", _subproc_in)
    focus_in, ui_in = asyncio.run(sess_in.diagnostic_snapshot())
    assert focus_in == "com.example.bank/.StatementsActivity"
    assert ui_in is not None and "Export" in ui_in
    assert snap_calls_in == 1

    sample_in = asyncio.run(sess_in._sample_download_ui("wait+4s"))
    assert snap_calls_in == 2
    assert sample_in is not None
    key_in, summary_in, raw_in = sample_in
    assert raw_in is not None and "Export" in raw_in
    assert key_in[0] == "com.example.bank/.StatementsActivity"
    assert summary_in["focus"] == "com.example.bank/.StatementsActivity"
    assert summary_in["nodes"] == 1
    # Successful diagnostic snapshot commands are not recorded as steps.
    assert not any("snapshot" in str(st.get("detail", "")) for st in rec_in.to_dict(include_steps=True).get("steps", []))

    # 3. Runner close probe prefers diagnostic_snapshot() and attaches focus
    target = _agent_device.AndroidTarget(package="com.example.bank")
    spec = api.ProviderSpec(
        id="focus-app",
        display_name="Focus App",
        target=target,
        artifacts=(api.ArtifactSpec(id="csv"),),
    )

    class _DiagSnapSession:
        def __init__(self) -> None:
            self.bare_snapshot_calls = 0
            self.diag_snapshot_calls = 0

        async def diagnostic_snapshot(self) -> tuple[str, str | None]:
            self.diag_snapshot_calls += 1
            return "com.example.bank/.ExportActivity", '@e1 [button] "Retry"\n'

        async def snapshot(self) -> str:
            self.bare_snapshot_calls += 1
            raise AssertionError("bare snapshot() must not be called when diagnostic_snapshot() exists")

    class _DiagHost:
        name = "diag-host"
        target_kind = "android"

        def __init__(self) -> None:
            self.session = _DiagSnapSession()

        async def open(self, tgt: Any) -> _DiagSnapSession:
            return self.session

        async def close(self) -> None:
            return None

    class _FailProv:
        def __init__(self) -> None:
            self.spec = spec

        async def is_logged_in(self, session: Any) -> bool:
            return True

        async def fetch(self, session: Any, req: api.FetchRequest, stage: api.Stage) -> None:
            raise RuntimeError("export failed")

        async def logoff(self, session: Any) -> None:
            return None

    host = _DiagHost()
    req = api.FetchRequest(period_start=date(2026, 10, 1), period_end=date(2026, 10, 31), artifacts=("csv",))
    res = asyncio.run(api.run_async_fetch(_FailProv(), host, req, stage_dir=tmp_path / "runner_focus"))
    assert res.status == "error"
    assert host.session.diag_snapshot_calls == 1
    assert host.session.bare_snapshot_calls == 0
    assert res.diagnostics["ui_probes"][0]["at"] == "close"
    assert res.diagnostics["ui_probes"][0]["focus"] == "com.example.bank/.ExportActivity"


def test_agent_device_pull_download_guard_window_and_deterministic_probe_labels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from statement_fetch._diagnostics import DiagnosticRecorder

    # 1. Guard window: file arriving near deadline is returned without running a slow intermediate probe
    rec_guard = DiagnosticRecorder()
    sess_guard = _agent_device.AgentDeviceSession(
        session_id="sf-guard",
        serial="SER-GUARD",
        download_dir=tmp_path / "guard",
        phone_download_dirs=("/sdcard/Download",),
        poll_interval=0.02,
        diagnostics=rec_guard,
    )
    sess_guard.download_probe_interval_s = 0.04
    sess_guard._download_probe_timeout_s = 0.25  # guard window = 1.25s; timeout_s=0.35 < 1.25s

    guard_files: dict[str, bytes] = {}
    guard_polls = 0
    guard_snaps = 0

    async def _subproc_guard(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
        nonlocal guard_polls, guard_snaps
        joined = " ".join(cmd)
        if cmd[0] == "agent-device" and len(cmd) > 1 and cmd[1] == "snapshot":
            guard_snaps += 1
            await asyncio.sleep(0.5)
            return 0, '@e1 [button] "Export"\n', ""
        if "dumpsys window displays" in joined:
            return 0, "  mCurrentFocus=Window{1 u0 com.example.bank/.StatementsActivity}\n", ""
        if "find /sdcard/Download" in joined:
            guard_polls += 1
            if guard_polls >= 4:
                guard_files["/sdcard/Download/near_deadline.csv"] = b"a,b\n1,2\n"
            matches = sorted(guard_files)
            return 0, ("\n".join(matches) + "\n") if matches else "", ""
        if "stat -c %s -- " in joined:
            return 0, "8\n", ""
        if cmd[0] == "adb" and "pull" in cmd:
            Path(cmd[-1]).write_bytes(b"a,b\n1,2\n")
            return 0, "1 file pulled", ""
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", _subproc_guard)
    pulled = asyncio.run(
        sess_guard.pull_download(lambda: asyncio.sleep(0), suffixes=(".csv",), timeout_s=0.35)
    )
    assert pulled.is_file()
    assert guard_snaps == 0
    assert "ui_probes" not in rec_guard.to_dict(include_steps=True)

    # 2. Elapsed labels wait+<elapsed:.1f>s and distinct debug_snapshots() keys for distinct states
    rec_lbl = DiagnosticRecorder()
    sess_lbl = _agent_device.AgentDeviceSession(
        session_id="sf-lbl",
        serial="SER-LBL",
        download_dir=tmp_path / "lbl",
        phone_download_dirs=("/sdcard/Download",),
        poll_interval=0.02,
        diagnostics=rec_lbl,
    )
    sess_lbl.download_probe_interval_s = 0.06
    sess_lbl.download_probe_dense_window_s = 0.25
    sess_lbl.download_probe_sparse_interval_s = 0.25
    sess_lbl._download_probe_timeout_s = 0.08  # guard window = 1.08s; timeout_s=1.25s
    lbl_snap_n = 0

    async def _subproc_lbl(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
        nonlocal lbl_snap_n
        joined = " ".join(cmd)
        if cmd[0] == "agent-device" and len(cmd) > 1 and cmd[1] == "snapshot":
            lbl_snap_n += 1
            return 0, f'@e1 [button] "com.example.bank:id/export{lbl_snap_n}"\n', ""
        if "dumpsys window displays" in joined:
            return 0, "  mCurrentFocus=Window{1 u0 com.example.bank/.StatementsActivity}\n", ""
        if "find /sdcard/Download" in joined:
            return 0, "", ""
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", _subproc_lbl)
    with pytest.raises(api.DownloadTimeoutError):
        asyncio.run(sess_lbl.pull_download(lambda: asyncio.sleep(0), suffixes=(".csv",), timeout_s=1.25))

    probes_lbl = rec_lbl.to_dict(include_steps=True)["ui_probes"]
    labels = [p["at"] for p in probes_lbl]
    assert len(labels) >= 2
    assert labels[-1] == "timeout"
    assert all(lbl.startswith("wait+") and lbl.endswith("s") for lbl in labels[:-1])
    assert len(set(sess_lbl.debug_snapshots().keys())) == len(sess_lbl.debug_snapshots())
    assert "timeout" in sess_lbl.debug_snapshots()


def test_agent_device_diagnostic_snapshot_budget_and_focus_failures(tmp_path: Path) -> None:
    async def _run() -> None:
        sess = _agent_device.AgentDeviceSession(
            serial="",
            session_id="sid",
            download_dir=tmp_path / "dl",
            allowed_packages=("com.example.bank",),
            agent_device_exe="agent-device",
        )

        # The timeout is one budget for focus + snapshot: a slow focus read leaves less for the snapshot.
        async def _slow_focus() -> tuple[str, str]:
            await asyncio.sleep(0.2)
            return "com.example.bank", ".StatementsActivity"

        async def _hanging_snapshot() -> str:
            await asyncio.sleep(5.0)
            return ""

        sess._query_focus = _slow_focus  # type: ignore[method-assign]
        sess.snapshot = _hanging_snapshot  # type: ignore[method-assign]
        t0 = time.monotonic()
        focus, ui = await sess.diagnostic_snapshot(timeout_s=0.3)
        elapsed = time.monotonic() - t0
        assert (focus, ui) == ("com.example.bank/.StatementsActivity", None)
        assert elapsed < 0.42, elapsed

        # Unknown foreground (empty package) fails closed: no snapshot.
        calls = {"n": 0}

        async def _empty_focus() -> tuple[str, str]:
            return "", ""

        async def _counting_snapshot() -> str:
            calls["n"] += 1
            return '@e1 [button] "Generate"'

        sess._query_focus = _empty_focus  # type: ignore[method-assign]
        sess.snapshot = _counting_snapshot  # type: ignore[method-assign]
        assert await sess.diagnostic_snapshot(timeout_s=0.3) == ("", None)
        assert calls["n"] == 0

        # A focus read that raises never reaches the snapshot and never breaks a download probe.
        async def _raising_focus() -> tuple[str, str]:
            raise RuntimeError("dumpsys failed")

        sess._query_focus = _raising_focus  # type: ignore[method-assign]
        with pytest.raises(RuntimeError):
            await sess.diagnostic_snapshot(timeout_s=0.3)
        assert await sess._sample_download_ui("wait+4s") is None
        assert calls["n"] == 0
        assert sess.debug_snapshots() == {}

    asyncio.run(_run())


def test_agent_device_pull_download_change_detected_sampling_and_timeout_dedup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from statement_fetch._diagnostics import DiagnosticRecorder, write_debug_bundle

    clock = [1000.0]
    real_sleep = asyncio.sleep

    def _fake_monotonic() -> float:
        return clock[0]

    async def _fake_sleep(secs: float) -> None:
        clock[0] += max(0.0, float(secs))
        await real_sleep(0)

    monkeypatch.setattr(_agent_device.time, "monotonic", _fake_monotonic)
    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    snap_a = '@e1 [button] "com.example.bank:id/genBtn"\n@e2 [label] "Select period"\n'
    snap_b = (
        '@e1 [button] "com.example.bank:id/genBtn" [disabled]\n'
        '@e2 [label] "Error: something went wrong, try again"\n'
    )
    sequence = [snap_a, snap_a, snap_b, snap_a, snap_a, snap_a, snap_a]
    snap_idx = 0

    rec = DiagnosticRecorder()
    sess = _agent_device.AgentDeviceSession(
        session_id="sf-sample-dedup",
        serial="SER-SAMPLE",
        download_dir=tmp_path / "dl",
        phone_download_dirs=("/sdcard/Download",),
        poll_interval=0.5,
        diagnostics=rec,
    )
    assert not hasattr(sess, "download_probe_offsets_s")
    assert sess.download_probe_interval_s == 1.5
    assert sess.download_probe_dense_window_s == 20.0
    assert sess.download_probe_sparse_interval_s == 10.0

    async def _fake_subproc(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
        nonlocal snap_idx
        joined = " ".join(cmd)
        if cmd[0] == "agent-device" and len(cmd) > 1 and cmd[1] == "snapshot":
            text = sequence[min(snap_idx, len(sequence) - 1)]
            snap_idx += 1
            return 0, text, ""
        if "dumpsys window displays" in joined:
            return 0, "  mCurrentFocus=Window{1 u0 com.example.bank/.StatementsActivity}\n", ""
        if "find /sdcard/Download" in joined:
            return 0, "", ""
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", _fake_subproc)

    with pytest.raises(api.DownloadTimeoutError):
        asyncio.run(sess.pull_download(lambda: real_sleep(0), suffixes=(".pdf",), timeout_s=16.0))

    diag = rec.to_dict(include_steps=True)
    probes = diag["ui_probes"]
    assert [p["at"] for p in probes] == ["wait+1.5s", "wait+4.5s", "wait+6.0s"]
    assert probes[0]["fp"] == probes[2]["fp"]
    assert probes[0]["fp"] != probes[1]["fp"]

    steps = diag["steps"]
    ui_probe_steps = [s for s in steps if s.get("action") == "ui_probe"]
    assert len(ui_probe_steps) == 1
    assert ui_probe_steps[0]["detail"] == "timeout unchanged since wait+6.0s"

    sample_steps = [s for s in steps if s.get("action") == "pull_download.ui_samples"]
    assert len(sample_steps) == 1
    assert sample_steps[0]["detail"] == "samples=7 distinct=3"

    raw_snaps = sess.debug_snapshots()
    assert list(raw_snaps.keys()) == ["wait+1.5s", "wait+4.5s", "wait+6.0s"]
    assert raw_snaps["wait+1.5s"] == snap_a
    assert raw_snaps["wait+4.5s"] == snap_b
    assert raw_snaps["wait+6.0s"] == snap_a

    # Verify write_debug_bundle keeps wait+1.5s style labels cleanly as distinct files
    bundle_dir = write_debug_bundle(tmp_path / "bundle", diagnostics=diag, extra_snapshots=raw_snaps)
    probe_files = sorted(p.name for p in bundle_dir.glob("ui-probe-*.txt"))
    assert probe_files == [
        "ui-probe-wait-1.5s.txt",
        "ui-probe-wait-4.5s.txt",
        "ui-probe-wait-6.0s.txt",
    ]


def test_agent_device_pull_download_sampling_switches_dense_to_sparse_and_caps_snapshots_at_6(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from statement_fetch._diagnostics import DiagnosticRecorder

    clock = [2000.0]
    real_sleep = asyncio.sleep

    def _fake_monotonic() -> float:
        return clock[0]

    async def _fake_sleep(secs: float) -> None:
        clock[0] += max(0.0, float(secs))
        await real_sleep(0)

    monkeypatch.setattr(_agent_device.time, "monotonic", _fake_monotonic)
    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    sample_elapsed: list[float] = []
    start_t = clock[0]
    snap_seq = 0

    rec = DiagnosticRecorder()
    sess = _agent_device.AgentDeviceSession(
        session_id="sf-dense-sparse",
        serial="SER-DS",
        download_dir=tmp_path / "dl",
        phone_download_dirs=("/sdcard/Download",),
        poll_interval=0.5,
        diagnostics=rec,
    )

    async def _fake_subproc(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
        nonlocal snap_seq
        joined = " ".join(cmd)
        if cmd[0] == "agent-device" and len(cmd) > 1 and cmd[1] == "snapshot":
            snap_seq += 1
            sample_elapsed.append(round(clock[0] - start_t, 2))
            # Emit a distinct structural screen on every sample to also test deque(maxlen=6)
            return 0, f'@e1 [button] "com.example.bank:id/step{snap_seq}"\n', ""
        if "dumpsys window displays" in joined:
            return 0, "  mCurrentFocus=Window{1 u0 com.example.bank/.StatementsActivity}\n", ""
        if "find /sdcard/Download" in joined:
            return 0, "", ""
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", _fake_subproc)

    with pytest.raises(api.DownloadTimeoutError):
        asyncio.run(sess.pull_download(lambda: real_sleep(0), suffixes=(".pdf",), timeout_s=50.0))

    # Last sample is at timeout (50.0s); preceding samples are wait samples while remaining > 6.0s (elapsed < 44.0s)
    assert sample_elapsed[-1] == 50.0
    wait_times = sample_elapsed[:-1]
    assert wait_times[0] == 1.5
    dense_times = [t for t in wait_times if t < 20.0]
    sparse_times = [t for t in wait_times if t >= 20.0]
    assert dense_times == [1.5, 3.0, 4.5, 6.0, 7.5, 9.0, 10.5, 12.0, 13.5, 15.0, 16.5, 18.0, 19.5]
    assert sparse_times == [21.0, 31.0, 41.0]

    # _debug_snapshots retains the last 6 distinct raw snapshots
    raw_snaps = sess.debug_snapshots()
    assert len(raw_snaps) == 6
    assert list(raw_snaps.keys()) == [
        "wait+18.0s",
        "wait+19.5s",
        "wait+21.0s",
        "wait+31.0s",
        "wait+41.0s",
        "timeout",
    ]


def test_agent_device_pull_download_skips_probes_during_partial_download_and_final_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from statement_fetch._diagnostics import DiagnosticRecorder

    clock = [3000.0]
    real_sleep = asyncio.sleep

    def _fake_monotonic() -> float:
        return clock[0]

    async def _fake_sleep(secs: float) -> None:
        clock[0] += max(0.0, float(secs))
        await real_sleep(0)

    monkeypatch.setattr(_agent_device.time, "monotonic", _fake_monotonic)
    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    # 1. Partial download in progress from t=0.5s until completion at t=5.0s -> zero probes
    rec_partial = DiagnosticRecorder()
    sess_partial = _agent_device.AgentDeviceSession(
        session_id="sf-partial",
        serial="SER-PARTIAL",
        download_dir=tmp_path / "partial",
        phone_download_dirs=("/sdcard/Download",),
        poll_interval=0.5,
        diagnostics=rec_partial,
    )
    partial_start = clock[0]
    partial_snaps = 0

    async def _subproc_partial(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
        nonlocal partial_snaps
        joined = " ".join(cmd)
        if cmd[0] == "agent-device" and len(cmd) > 1 and cmd[1] == "snapshot":
            partial_snaps += 1
            return 0, '@e1 [button] "Export"\n', ""
        if "dumpsys window displays" in joined:
            return 0, "  mCurrentFocus=Window{1 u0 com.example.bank/.StatementsActivity}\n", ""
        if "find /sdcard/Download" in joined:
            elapsed = clock[0] - partial_start
            if elapsed < 0.5:
                return 0, "", ""
            if elapsed < 5.0:
                return 0, "/sdcard/Download/stmt.pdf.crdownload\n", ""
            return 0, "/sdcard/Download/stmt.pdf\n", ""
        if "stat -c %s -- " in joined:
            return 0, "1024\n", ""
        if cmd[0] == "adb" and "pull" in cmd:
            Path(cmd[-1]).write_bytes(b"%PDF-1.4\n")
            return 0, "1 file pulled", ""
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", _subproc_partial)
    pulled = asyncio.run(sess_partial.pull_download(lambda: real_sleep(0), suffixes=(".pdf",), timeout_s=20.0))
    assert pulled.is_file()
    assert partial_snaps == 0
    assert "ui_probes" not in rec_partial.to_dict(include_steps=True)

    # 2. Guard window: timeout_s=10.0, _download_probe_timeout_s=5.0 -> no wait probes when remaining <= 6.0s (elapsed >= 4.0s)
    rec_guard = DiagnosticRecorder()
    sess_guard = _agent_device.AgentDeviceSession(
        session_id="sf-guard-final",
        serial="SER-GUARD",
        download_dir=tmp_path / "guard",
        phone_download_dirs=("/sdcard/Download",),
        poll_interval=0.5,
        diagnostics=rec_guard,
    )
    guard_start = clock[0]
    guard_sample_times: list[float] = []

    async def _subproc_guard(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
        joined = " ".join(cmd)
        if cmd[0] == "agent-device" and len(cmd) > 1 and cmd[1] == "snapshot":
            guard_sample_times.append(round(clock[0] - guard_start, 2))
            return 0, f'@e1 [button] "com.example.bank:id/btn{len(guard_sample_times)}"\n', ""
        if "dumpsys window displays" in joined:
            return 0, "  mCurrentFocus=Window{1 u0 com.example.bank/.StatementsActivity}\n", ""
        if "find /sdcard/Download" in joined:
            return 0, "", ""
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", _subproc_guard)
    with pytest.raises(api.DownloadTimeoutError):
        asyncio.run(sess_guard.pull_download(lambda: real_sleep(0), suffixes=(".pdf",), timeout_s=10.0))

    # Only 1.5s and 3.0s are outside the final 6.0s guard window, plus the timeout probe at 10.0s
    assert guard_sample_times == [1.5, 3.0, 10.0]


def test_agent_device_pull_download_success_records_ui_samples_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from statement_fetch._diagnostics import DiagnosticRecorder

    clock = [4000.0]
    real_sleep = asyncio.sleep

    def _fake_monotonic() -> float:
        return clock[0]

    async def _fake_sleep(secs: float) -> None:
        clock[0] += max(0.0, float(secs))
        await real_sleep(0)

    monkeypatch.setattr(_agent_device.time, "monotonic", _fake_monotonic)
    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    rec = DiagnosticRecorder()
    sess = _agent_device.AgentDeviceSession(
        session_id="sf-success-samples",
        serial="SER-OK",
        download_dir=tmp_path / "ok",
        phone_download_dirs=("/sdcard/Download",),
        poll_interval=0.5,
        diagnostics=rec,
    )
    start_t = clock[0]

    async def _subproc_ok(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
        joined = " ".join(cmd)
        if cmd[0] == "agent-device" and len(cmd) > 1 and cmd[1] == "snapshot":
            return 0, '@e1 [button] "com.example.bank:id/genBtn" [disabled]\n', ""
        if "dumpsys window displays" in joined:
            return 0, "  mCurrentFocus=Window{1 u0 com.example.bank/.StatementsActivity}\n", ""
        if "find /sdcard/Download" in joined:
            if clock[0] - start_t >= 3.5:
                return 0, "/sdcard/Download/ok.pdf\n", ""
            return 0, "", ""
        if "stat -c %s -- " in joined:
            return 0, "512\n", ""
        if cmd[0] == "adb" and "pull" in cmd:
            Path(cmd[-1]).write_bytes(b"%PDF-1.4\n")
            return 0, "1 file pulled", ""
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", _subproc_ok)
    pulled = asyncio.run(sess.pull_download(lambda: real_sleep(0), suffixes=(".pdf",), timeout_s=20.0))
    assert pulled.is_file()

    diag = rec.to_dict(include_steps=True)
    # A successful wait keeps no probes: they would otherwise evict an earlier failed wait's evidence.
    assert "ui_probes" not in diag
    assert sess.debug_snapshots() == {}
    sample_steps = [s for s in diag["steps"] if s.get("action") == "pull_download.ui_samples"]
    assert len(sample_steps) == 1
    assert sample_steps[0]["detail"] == "samples=2 distinct=1"


def _fake_clock(monkeypatch: pytest.MonkeyPatch, start: float = 9000.0) -> tuple[list[float], Any]:
    clock = [start]
    real_sleep = asyncio.sleep

    def _fake_monotonic() -> float:
        return clock[0]

    async def _fake_sleep(secs: float) -> None:
        clock[0] += max(0.0, float(secs))
        await real_sleep(0)

    monkeypatch.setattr(_agent_device.time, "monotonic", _fake_monotonic)
    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    return clock, real_sleep


def test_agent_device_wait_samples_keep_navigation_trail_and_failed_wait_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wait samples never flood the step ring, and later healthy waits never evict a failed wait's probes."""
    from statement_fetch._diagnostics import DiagnosticRecorder

    clock, real_sleep = _fake_clock(monkeypatch)
    rec = DiagnosticRecorder()
    sess = _agent_device.AgentDeviceSession(
        session_id="sf-evidence",
        serial="SER-EV",
        download_dir=tmp_path / "ev",
        phone_download_dirs=("/sdcard/Download",),
        poll_interval=0.5,
        diagnostics=rec,
    )
    state = {"phase": "failing", "arrive_at": 0.0, "n": 0}

    async def _subproc(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
        joined = " ".join(cmd)
        if cmd[0] == "agent-device" and len(cmd) > 1 and cmd[1] == "snapshot":
            if state["phase"] == "failing":
                return 0, '@e1 [button] "com.example.bank:id/errorBanner"\n', ""
            return 0, '@e1 [button] "com.example.bank:id/healthyForm"\n', ""
        if cmd[0] == "agent-device":
            return 0, "", ""
        if "dumpsys window displays" in joined:
            return 0, "  mCurrentFocus=Window{1 u0 com.example.bank/.StatementsActivity}\n", ""
        if "find /sdcard/Download" in joined:
            if state["phase"] == "healthy" and clock[0] >= state["arrive_at"]:
                return 0, f"/sdcard/Download/ok{state['n']}.csv\n", ""
            return 0, "", ""
        if "stat -c %s -- " in joined:
            return 0, "64\n", ""
        if cmd[0] == "adb" and "pull" in cmd:
            Path(cmd[-1]).write_bytes(b"a,b\n1,2\n")
            return 0, "1 file pulled", ""
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", _subproc)

    async def _run() -> None:
        for i in range(10):
            rec.record("nav_step", detail=f"screen-{i}")

        # A concurrent task (like the share-sheet watcher) keeps its commands recorded while samples run.
        async def _watcher() -> None:
            for _ in range(5):
                await sess.tap("@e9")
                # Yield without jumping the shared fake clock past diagnostic_snapshot's 5s probe budget.
                await real_sleep(0)

        async def _trigger() -> None:
            return None

        watcher = asyncio.ensure_future(_watcher())
        with pytest.raises(api.DownloadTimeoutError):
            await sess.pull_download(_trigger, suffixes=(".pdf",), timeout_s=60.0)
        await watcher

        steps = rec.to_dict(include_steps=True)["steps"]
        assert [s["detail"] for s in steps if s["action"] == "nav_step"] == [f"screen-{i}" for i in range(10)]
        assert not any("snapshot" in str(s.get("detail", "")) for s in steps)
        assert any(s["action"] == "android_cmd" and "click" in str(s.get("detail", "")) for s in steps)
        failed_fp = rec.to_dict(include_steps=True)["ui_probes"][0]["fp"]

        # Six healthy downloads that each take ~2 s (sampled, distinct screen) after the failure.
        state["phase"] = "healthy"
        for n in range(6):
            state["n"] = n
            state["arrive_at"] = clock[0] + 2.0
            pulled = await sess.pull_download(_trigger, suffixes=(".csv",), timeout_s=30.0)
            assert pulled.is_file()

        probes = rec.to_dict(include_steps=True)["ui_probes"]
        assert [p["fp"] for p in probes] == [failed_fp]
        assert len(probes) == 1 and probes[0]["at"].startswith("wait+")
        # Buffered probes keep their capture time, not the time the failed wait was committed.
        assert probes[0]["t_ms"] < 60_000
        assert all("errorBanner" in text for text in sess.debug_snapshots().values())
        assert len(sess.debug_snapshots()) == 1

    asyncio.run(_run())


def test_agent_device_wait_samples_dedupe_on_focus_and_fingerprint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A foreground change with no readable snapshot is a new screen, not 'timeout unchanged'."""
    from statement_fetch._diagnostics import DiagnosticRecorder

    clock, _real_sleep = _fake_clock(monkeypatch)
    rec = DiagnosticRecorder()
    sess = _agent_device.AgentDeviceSession(
        session_id="sf-focus",
        serial="SER-FOCUS",
        download_dir=tmp_path / "focus",
        phone_download_dirs=("/sdcard/Download",),
        poll_interval=0.5,
        allowed_packages=frozenset({"com.example.bank"}),
        diagnostics=rec,
    )
    start = clock[0]

    async def _subproc(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
        joined = " ".join(cmd)
        if "dumpsys window displays" in joined:
            if clock[0] - start < 10.0:
                return 0, "  mCurrentFocus=Window{1 u0 com.other.app/.FirstActivity}\n", ""
            return 0, "  mCurrentFocus=Window{1 u0 com.other.launcher/.HomeActivity}\n", ""
        if "find /sdcard/Download" in joined:
            return 0, "", ""
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", _subproc)

    async def _trigger() -> None:
        return None

    with pytest.raises(api.DownloadTimeoutError):
        asyncio.run(sess.pull_download(_trigger, suffixes=(".pdf",), timeout_s=20.0))

    diag = rec.to_dict(include_steps=True)
    focuses = [p.get("focus") for p in diag["ui_probes"]]
    assert focuses == ["com.other.app/.FirstActivity", "com.other.launcher/.HomeActivity"]
    # The launcher is still in front at the deadline, so the timeout sample is a true duplicate.
    assert any(s.get("detail", "").startswith("timeout unchanged since wait+") for s in diag["steps"])


def test_agent_device_pull_download_refusal_check_fails_fast_and_preserves_probes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import statement_fetch
    from statement_fetch._diagnostics import DiagnosticRecorder

    assert issubclass(api.DownloadRefusedError, api.DownloadTimeoutError)
    assert statement_fetch.DownloadRefusedError is api.DownloadRefusedError

    clock, _real_sleep = _fake_clock(monkeypatch)
    rec = DiagnosticRecorder()
    sess = _agent_device.AgentDeviceSession(
        session_id="sf-refusal",
        serial="SER-REFUSAL",
        download_dir=tmp_path / "refusal",
        phone_download_dirs=("/sdcard/Download",),
        poll_interval=0.5,
        diagnostics=rec,
    )

    snap_loading = '@e1 [text] "Generating statement"\n'
    snap_refused = '@e1 [text] "Link sent to alice@example.com"\n@e2 [text] "We\u2019ve emailed you a link"\n'
    sequence = [snap_loading, snap_refused]
    snap_idx = 0

    async def _subproc(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
        nonlocal snap_idx
        joined = " ".join(cmd)
        if cmd[0] == "agent-device" and len(cmd) > 1 and cmd[1] == "snapshot":
            text = sequence[min(snap_idx, len(sequence) - 1)]
            snap_idx += 1
            return 0, text, ""
        if "dumpsys window displays" in joined:
            return 0, "  mCurrentFocus=Window{1 u0 com.example.bank/.StatementsActivity}\n", ""
        if "find /sdcard/Download" in joined:
            return 0, "", ""
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", _subproc)

    start_t = clock[0]

    async def _trigger() -> None:
        return None

    def _check(raw: str) -> str | None:
        return "emailed" if "Link sent to" in raw else None

    with pytest.raises(api.DownloadRefusedError) as exc_info:
        asyncio.run(
            sess.pull_download(
                _trigger,
                suffixes=(".pdf",),
                timeout_s=60.0,
                refusal_check=_check,
            )
        )

    assert exc_info.value.reason == "emailed"
    assert isinstance(exc_info.value, api.DownloadTimeoutError)
    # Failed fast on the second wait sample (~3s), nowhere near the 60s timeout.
    assert clock[0] - start_t < 10.0

    diag = rec.to_dict(include_steps=True)
    # Buffered distinct probes committed (both loading and refused screens).
    assert len(diag["ui_probes"]) == 2
    assert len(sess.debug_snapshots()) == 2
    steps = diag["steps"]
    sample_steps = [s for s in steps if s.get("action") == "pull_download.ui_samples"]
    assert len(sample_steps) == 1
    assert sample_steps[0]["detail"] == "samples=2 distinct=2"
    dl_steps = [s for s in steps if s.get("action") == "pull_download"]
    assert len(dl_steps) == 1
    assert dl_steps[0]["detail"] == "refused (emailed)"
    assert dl_steps[0]["ok"] is False
    # Raw snapshot text (including email address) must never appear in the recorder.
    diag_str = str(diag)
    assert "alice@example.com" not in diag_str
    assert "Link sent to" not in diag_str


def test_agent_device_pull_download_refusal_check_exception_does_not_break_wait(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock, _real_sleep = _fake_clock(monkeypatch)
    sess = _agent_device.AgentDeviceSession(
        session_id="sf-refusal-exc",
        serial="SER-REFUSAL-EXC",
        download_dir=tmp_path / "refusal-exc",
        phone_download_dirs=("/sdcard/Download",),
        poll_interval=0.5,
    )
    start_t = clock[0]

    async def _subproc(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
        joined = " ".join(cmd)
        if cmd[0] == "agent-device" and len(cmd) > 1 and cmd[1] == "snapshot":
            return 0, '@e1 [text] "Working"\n', ""
        if "dumpsys window displays" in joined:
            return 0, "  mCurrentFocus=Window{1 u0 com.example.bank/.StatementsActivity}\n", ""
        if "find /sdcard/Download" in joined:
            if clock[0] - start_t >= 3.5:
                return 0, "/sdcard/Download/ok.pdf\n", ""
            return 0, "", ""
        if "stat -c %s -- " in joined:
            return 0, "512\n", ""
        if cmd[0] == "adb" and "pull" in cmd:
            Path(cmd[-1]).write_bytes(b"%PDF-1.4\n")
            return 0, "1 file pulled", ""
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", _subproc)

    def _broken_check(_raw: str) -> str | None:
        raise ValueError("boom")

    async def _trigger() -> None:
        return None

    with caplog.at_level("DEBUG", logger="statement-fetch.agent-device"):
        pulled = asyncio.run(
            sess.pull_download(
                _trigger,
                suffixes=(".pdf",),
                timeout_s=20.0,
                refusal_check=_broken_check,
            )
        )

    assert pulled.is_file()
    assert any("refusal_check" in r.message for r in caplog.records)


def test_reopen_app_runs_agent_device_open_and_respects_handback(tmp_path: Path, monkeypatch: Any) -> None:
    calls: list[list[str]] = []

    async def _subproc(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
        calls.append(cmd)
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", _subproc)
    sess = _agent_device.AgentDeviceSession(
        session_id="sf-reopen",
        serial="DEV123",
        package="com.example.bank",
        activity=".MainActivity",
        download_dir=tmp_path,
        adb_exe="adb",
        agent_device_exe="agent-device",
    )

    asyncio.run(sess.reopen_app())
    assert calls == [
        [
            "agent-device",
            "open",
            "com.example.bank",
            "--platform",
            "android",
            "--activity",
            ".MainActivity",
            "--session",
            "sf-reopen",
            "--serial",
            "DEV123",
        ]
    ]

    sess._handback_active = True
    with pytest.raises(_agent_device.ConfirmationInputBlockedError):
        asyncio.run(sess.reopen_app())


def test_tap_supports_batched_count_and_interval_ms(tmp_path: Path, monkeypatch: Any) -> None:
    calls: list[tuple[list[str], float]] = []

    async def _subproc(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
        calls.append((cmd, timeout_s))
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", _subproc)
    sess = _agent_device.AgentDeviceSession(
        session_id="sf-tap-burst",
        serial="DEV123",
        package="com.example.bank",
        activity=".MainActivity",
        download_dir=tmp_path,
        adb_exe="adb",
        agent_device_exe="agent-device",
    )

    asyncio.run(sess.tap("@e100", count=10, interval_ms=100))
    assert calls[0][0] == [
        "agent-device",
        "click",
        "@e100",
        "--count",
        "10",
        "--interval-ms",
        "100",
        "--session",
        "sf-tap-burst",
        "--serial",
        "DEV123",
    ]
    assert calls[0][1] >= 16.0

    with pytest.raises(ValueError, match="Invalid tap count"):
        asyncio.run(sess.tap("@e100", count=0))
    with pytest.raises(ValueError, match="Invalid tap interval_ms"):
        asyncio.run(sess.tap("@e100", count=2, interval_ms=-5))


def test_tap_point_swipe_and_screenshot_exact_argv_and_guards(tmp_path: Path, monkeypatch: Any) -> None:
    from statement_fetch._diagnostics import DiagnosticRecorder

    calls: list[list[str]] = []
    png_payload = b"\x89PNG\r\n\x1a\nFAKEPNGDATA"
    seen_shot_paths: list[Path] = []
    seen_shot_modes: list[int] = []

    async def _subproc(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
        calls.append(list(cmd))
        if cmd[0] == "agent-device" and len(cmd) >= 3 and cmd[1] == "screenshot":
            shot_path = Path(cmd[2])
            seen_shot_paths.append(shot_path)
            seen_shot_modes.append(shot_path.stat().st_mode & 0o777)
            shot_path.write_bytes(png_payload)
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", _subproc)
    debug_dir = tmp_path / "debug"
    rec = DiagnosticRecorder()
    sess = _agent_device.AgentDeviceSession(
        session_id="sf-geom",
        serial="DEV123",
        package="com.example.bank",
        download_dir=tmp_path / "dl",
        adb_exe="adb",
        agent_device_exe="agent-device",
        diagnostics=rec,
        debug_dir=debug_dir,
    )

    asyncio.run(sess.tap_point(378, 877))
    assert calls[-1] == [
        "agent-device",
        "click",
        "378",
        "877",
        "--session",
        "sf-geom",
        "--serial",
        "DEV123",
    ]

    asyncio.run(sess.swipe(779, 1800, 779, 1690, duration_ms=350))
    assert calls[-1] == [
        "agent-device",
        "gesture",
        "pan",
        "779",
        "1800",
        "0",
        "-110",
        "350",
        "--session",
        "sf-geom",
        "--serial",
        "DEV123",
    ]

    raw = asyncio.run(sess.screenshot())
    assert raw == png_payload
    assert len(seen_shot_paths) == 1
    assert not seen_shot_paths[0].exists()
    assert seen_shot_modes == [0o600]
    assert calls[-1][0:2] == ["agent-device", "screenshot"]
    assert calls[-1][2] == str(seen_shot_paths[0])
    assert calls[-1][3:] == ["--session", "sf-geom", "--serial", "DEV123"]
    # Ordinary screenshots (navigation) are never persisted, even with a debug dir attached;
    # only the failure-path flight recorder may write host-local copies.
    assert list(debug_dir.glob("*.png")) == []

    # Validation
    with pytest.raises(ValueError, match="Invalid x"):
        asyncio.run(sess.tap_point(-1, 10))
    with pytest.raises(ValueError, match="Invalid y"):
        asyncio.run(sess.tap_point(10, True))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Invalid duration_ms"):
        asyncio.run(sess.swipe(10, 20, 30, 40, duration_ms=0))

    # Handback blocks input
    sess._handback_active = True
    with pytest.raises(_agent_device.ConfirmationInputBlockedError):
        asyncio.run(sess.tap_point(10, 20))
    with pytest.raises(_agent_device.ConfirmationInputBlockedError):
        asyncio.run(sess.swipe(10, 20, 30, 40))


def test_current_activity_and_active_mirror_present(tmp_path: Path, monkeypatch: Any) -> None:
    dumpsys_outputs = {
        "focus": "  mCurrentFocus=Window{1 u0 com.example.wallet/.ui.wallet.activity.WalletActivity}\n",
        "display": "",
    }

    async def _subproc(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
        joined = " ".join(cmd)
        if "dumpsys window displays" in joined:
            return 0, dumpsys_outputs["focus"], ""
        if "dumpsys display" in joined:
            return 0, dumpsys_outputs["display"], ""
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", _subproc)
    sess = _agent_device.AgentDeviceSession(
        session_id="sf-act",
        serial="DEV123",
        package="com.example.wallet",
        download_dir=tmp_path / "dl",
    )

    assert asyncio.run(sess.current_activity()) == ".ui.wallet.activity.WalletActivity"
    dumpsys_outputs["focus"] = "  mCurrentFocus=Window{2 u0 com.example.wallet/com.example.wallet.verifyidentity.PinActivity}\n"
    assert asyncio.run(sess.current_activity()) == "com.example.wallet.verifyidentity.PinActivity"

    # Idle VirtualDisplayAdapter or unrelated built-in display -> False
    dumpsys_outputs["display"] = (
        "  VirtualDisplayAdapter\n"
        '  DisplayDeviceInfo{"Built-in Screen": uniqueId="local:123", type INTERNAL, state ON}\n'
        "  scrcpy.Server idle process note\n"
    )
    assert asyncio.run(sess.active_mirror_present()) is False

    # OFF scrcpy virtual display -> False
    dumpsys_outputs["display"] = (
        '  DisplayDeviceInfo{"scrcpy": uniqueId="virtual:com.android.shell,2000,scrcpy,0", type VIRTUAL, state OFF}\n'
    )
    assert asyncio.run(sess.active_mirror_present()) is False

    # Active scrcpy virtual display -> True
    dumpsys_outputs["display"] = (
        '  DisplayDeviceInfo{"scrcpy": uniqueId="virtual:com.android.shell,2000,scrcpy,0", type VIRTUAL, state ON}\n'
    )
    assert asyncio.run(sess.active_mirror_present()) is True


def test_diagnostic_snapshot_falls_back_to_host_local_screenshot(tmp_path: Path, monkeypatch: Any) -> None:
    from statement_fetch._diagnostics import DiagnosticRecorder

    png_payload = b"\x89PNG\r\n\x1a\nFALLBACK"
    mode = {"snap": "empty"}

    async def _subproc(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
        joined = " ".join(cmd)
        if "dumpsys window displays" in joined:
            return 0, "  mCurrentFocus=Window{1 u0 com.example.wallet/.MainActivity}\n", ""
        if cmd[0] == "agent-device" and len(cmd) >= 2 and cmd[1] == "snapshot":
            if mode["snap"] == "empty":
                return 0, "   \n", ""
            return 1, "", "accessibility service unavailable"
        if cmd[0] == "agent-device" and len(cmd) >= 3 and cmd[1] == "screenshot":
            Path(cmd[2]).write_bytes(png_payload)
            return 0, "", ""
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", _subproc)
    debug_dir = tmp_path / "diag-debug"
    rec = DiagnosticRecorder()
    sess = _agent_device.AgentDeviceSession(
        session_id="sf-fb",
        serial="DEV123",
        package="com.example.wallet",
        allowed_packages=frozenset({"com.example.wallet"}),
        download_dir=tmp_path / "dl",
        diagnostics=rec,
        debug_dir=debug_dir,
    )

    focus, ui = asyncio.run(sess.diagnostic_snapshot())
    assert focus == "com.example.wallet/.MainActivity"
    assert ui is None
    assert len(sess.debug_screenshots()) == 1
    assert list(sess.debug_screenshots().values())[0] == png_payload

    mode["snap"] = "error"
    focus2, ui2 = asyncio.run(sess.diagnostic_snapshot())
    assert focus2 == "com.example.wallet/.MainActivity"
    assert ui2 is None
    assert len(sess.debug_screenshots()) == 2
    assert any(p.name.startswith("diagnostic-fallback-") and p.suffix == ".png" for p in debug_dir.iterdir())
    # Diagnostic JSON records only metadata, never PNG bytes
    diag_dict = rec.to_dict(include_steps=True)
    assert any(s.get("action") == "diagnostic_screenshot_fallback" for s in diag_dict.get("steps", []))


def test_agent_device_open_refuses_target_while_mirror_streams(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_cmds: list[list[str]] = []
    mirror = {"on": True}

    async def _fake_exec(*cmd: str, **_kw: Any) -> _FakeSubproc:
        argv = list(cmd)
        seen_cmds.append(argv)
        if argv[0] == "agent-device" and argv[1:3] == ["devices", "--json"]:
            return _FakeSubproc(0, _devices_payload("SER-MIRROR"))
        if argv[0] == "adb" and argv[-2:] == ["dumpsys", "display"]:
            state = "ON" if mirror["on"] else "OFF"
            return _FakeSubproc(
                0,
                '  DisplayDeviceInfo{"scrcpy": uniqueId="virtual:com.android.shell,2000,scrcpy,0", '
                f"type VIRTUAL, state {state}}}\n",
            )
        if argv[0] == "adb" and "dumpsys" in argv:
            return _FakeSubproc(0, "  mCurrentFocus=Window{1 u0 com.example.app/.Main}\n")
        return _FakeSubproc(0, "ok")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    async def _run() -> None:
        target = _agent_device.AndroidTarget(package="com.example.app", refuse_active_mirror=True)
        host = _agent_device.AgentDeviceHost(serial="SER-MIRROR", lock_dir=tmp_path)
        with pytest.raises(RuntimeError, match="active scrcpy mirror"):
            await host.open(target)
        await host.close()
        assert not any(c[0] == "agent-device" and c[1] == "open" for c in seen_cmds)

        # An idle/off mirror does not block, and targets without the flag never probe.
        mirror["on"] = False
        host2 = _agent_device.AgentDeviceHost(serial="SER-MIRROR", lock_dir=tmp_path)
        await host2.open(target)
        await host2.close()
        seen_cmds.clear()
        mirror["on"] = True
        host3 = _agent_device.AgentDeviceHost(serial="SER-MIRROR", lock_dir=tmp_path)
        await host3.open(_agent_device.AndroidTarget(package="com.example.app"))
        await host3.close()
        assert not any(c[-2:] == ["dumpsys", "display"] for c in seen_cmds)

    asyncio.run(_run())


def test_open_deep_link_opens_custom_schemes_only(tmp_path: Path, monkeypatch: Any) -> None:
    calls: list[list[str]] = []

    async def _subproc(cmd: list[str], *, timeout_s: float = 30.0) -> tuple[int, str, str]:
        calls.append(cmd)
        return 0, "", ""

    monkeypatch.setattr(_agent_device, "_run_subprocess_async", _subproc)
    sess = _agent_device.AgentDeviceSession(
        session_id="sf-link",
        serial="DEV123",
        package="com.example.wallet",
        activity="",
        download_dir=tmp_path,
        adb_exe="adb",
        agent_device_exe="agent-device",
    )
    asyncio.run(sess.open_deep_link("examplewallet://wallet/activity"))
    assert calls == [
        ["agent-device", "open", "examplewallet://wallet/activity", "--platform", "android",
         "--session", "sf-link", "--serial", "DEV123"]
    ]
    for bad in ("https://example.test/x", "file:///sdcard/x", "intent://x#Intent;end", "-flag://x", "no-scheme"):
        with pytest.raises(ValueError):
            asyncio.run(sess.open_deep_link(bad))
    assert len(calls) == 1

    sess._handback_active = True
    with pytest.raises(_agent_device.ConfirmationInputBlockedError):
        asyncio.run(sess.open_deep_link("examplewallet://wallet/activity"))
