"""Durable synthetic tests for the PaperPull foreground process supervisor."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from statement_fetch.paperpull import supervisor


def _pid_alive(pid: int) -> bool:
    """Return True if pid still exists as a non-zombie live process."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        # os.kill(pid, 0) terminates a process on Windows.
        import ctypes
        kernel = ctypes.WinDLL("kernel32")
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x100000, 0, pid)
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(ctypes.c_void_p(handle), 0) == 258
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            stat_text = stat_path.read_text(encoding="utf-8", errors="ignore")
            rparen = stat_text.rfind(")")
            if rparen != -1:
                fields = stat_text[rparen + 2 :].split()
                if fields and fields[0] == "Z":
                    return False
        except OSError:
            return False
    return True


def _wait_pid_gone(pid: int, *, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.025)
    return not _pid_alive(pid)


def _wait_file_text(path: Path, *, timeout: float = 5.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            content = path.read_text(encoding="utf-8").strip()
            if content:
                return content
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for {path}")


def _spawn_unrelated_sleeper() -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _stop_unrelated_sleeper(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.kill()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


def test_execute_returns_zero_and_nonzero_exit_codes_in_cwd(tmp_path: Path) -> None:
    work = tmp_path / "app"
    work.mkdir()
    script = (
        "import pathlib, sys; "
        "pathlib.Path('marker.txt').write_text(str(pathlib.Path.cwd()), encoding='utf-8'); "
        "sys.exit(int(sys.argv[1]))"
    )

    rc_ok = supervisor.execute((sys.executable, "-c", script, "0"), cwd=work, timeout=10.0)
    assert rc_ok == 0
    assert (work / "marker.txt").read_text(encoding="utf-8") == str(work)

    for code in (1, 7):
        assert supervisor.execute(
            (sys.executable, "-c", script, str(code)), cwd=work, timeout=10.0
        ) == code


def test_execute_forwards_literal_argv_without_shell_and_uses_devnull_stdio(tmp_path: Path) -> None:
    out_file = tmp_path / "observed.json"
    shell_metachars = [
        "$(echo injected)",
        "; touch should_not_exist",
        "$HOME",
        '"quoted value"',
        "space arg",
    ]
    script = (
        "import json, pathlib, sys; "
        "stdin_data = sys.stdin.read(); "
        "sys.stdout.write('x' * 200000); sys.stdout.flush(); "
        "sys.stderr.write('y' * 200000); sys.stderr.flush(); "
        "pathlib.Path(sys.argv[1]).write_text("
        "json.dumps({'argv': sys.argv[2:], 'stdin': stdin_data}), encoding='utf-8')"
    )

    rc = supervisor.execute(
        (sys.executable, "-c", script, str(out_file), *shell_metachars),
        cwd=tmp_path,
        timeout=10.0,
    )

    assert rc == 0
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["argv"] == shell_metachars
    assert payload["stdin"] == ""
    assert not (tmp_path / "should_not_exist").exists()


def test_execute_uses_fresh_allowlisted_child_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_file = tmp_path / "child_env.json"

    allowed_values = {
        "HOME": str(tmp_path / "home"),
        "DISPLAY": ":99",
        "WAYLAND_DISPLAY": "wayland-9",
        "XAUTHORITY": str(tmp_path / "xauth"),
        "XDG_RUNTIME_DIR": str(tmp_path / "xdg-run"),
        "LANG": "C.UTF-8",
        "TZ": "UTC",
    }
    if sys.platform == "win32":
        allowed_values = {"TZ": "UTC"}
    for key, value in allowed_values.items():
        monkeypatch.setenv(key, value)

    forbidden_vars = {
        "STATEMENT_FETCH_TOKEN": "demo",
        "STATEMENT_FETCH_AL_TOKEN": "demo",
        "OP_SERVICE_ACCOUNT_TOKEN": "demo",
        "HTTP_PROXY": "http://127.0.0.1:8888",
        "HTTPS_PROXY": "http://127.0.0.1:8888",
        "ALL_PROXY": "socks5://127.0.0.1:1080",
        "NO_PROXY": "*",
        "http_proxy": "http://127.0.0.1:8888",
        "https_proxy": "http://127.0.0.1:8888",
        "PYTHONPATH": str(tmp_path / "injected-pythonpath"),
        "PYTHONSTARTUP": str(tmp_path / "injected-startup.py"),
        "PYTHONHOME": str(tmp_path / "injected-pythonhome"),
        "PYTHONINSPECT": "1",
        "VIRTUAL_ENV": str(tmp_path / "venv"),
        "LD_PRELOAD": "/tmp/fake.so",
        "NODE_OPTIONS": "--require=/tmp/fake.js",
    }
    for key, value in forbidden_vars.items():
        monkeypatch.setenv(key, value)

    script = (
        "import json, os, pathlib, sys; "
        "pathlib.Path(sys.argv[1]).write_text(json.dumps(dict(os.environ)), encoding='utf-8')"
    )
    rc = supervisor.execute((sys.executable, "-c", script, str(env_file)), cwd=tmp_path, timeout=10.0)
    assert rc == 0

    child_env = json.loads(env_file.read_text(encoding="utf-8"))
    assert child_env["PYTHONUTF8"] == "1"
    assert child_env["PYTHONIOENCODING"] == "utf-8"
    assert "PATH" in child_env
    for key, expected in allowed_values.items():
        assert child_env.get(key) == expected
    for key in forbidden_vars:
        assert key not in child_env, f"Forbidden env var leaked to child: {key}"


def test_build_child_env_windows_allowlist_and_filtering() -> None:
    source = {
        "SystemRoot": r"C:\Windows",
        "ComSpec": r"C:\Windows\System32\cmd.exe",
        "Path": r"C:\Windows\System32",
        "UserProfile": r"C:\Users\example",
        "AppData": r"C:\Users\example\AppData\Roaming",
        "LocalAppData": r"C:\Users\example\AppData\Local",
        "Temp": r"C:\Temp",
        "STATEMENT_FETCH_PERSON": "demo",
        "HTTPS_PROXY": "http://127.0.0.1:3128",
        "PYTHONPATH": r"C:\injected",
        "PYTHONSTARTUP": r"C:\startup.py",
    }
    env = supervisor.build_child_env(source, platform="win32")

    assert env["SystemRoot"] == r"C:\Windows"
    assert env["ComSpec"] == r"C:\Windows\System32\cmd.exe"
    assert env["Path"] == r"C:\Windows\System32"
    assert env["UserProfile"] == r"C:\Users\example"
    assert env["AppData"] == r"C:\Users\example\AppData\Roaming"
    assert env["LocalAppData"] == r"C:\Users\example\AppData\Local"
    assert env["Temp"] == r"C:\Temp"
    assert env["PYTHONUTF8"] == "1"
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert "STATEMENT_FETCH_PERSON" not in env
    assert "HTTPS_PROXY" not in env
    assert "PYTHONPATH" not in env
    assert "PYTHONSTARTUP" not in env


def test_execute_raises_oserror_on_launch_failure_and_restores_handlers(tmp_path: Path) -> None:
    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)

    with pytest.raises(OSError):
        supervisor.execute((str(tmp_path / "missing-binary"),), cwd=tmp_path, timeout=5.0)

    with pytest.raises(OSError):
        supervisor.execute((sys.executable, "-c", "pass"), cwd=tmp_path / "missing-cwd", timeout=5.0)

    assert signal.getsignal(signal.SIGINT) is prev_int
    assert signal.getsignal(signal.SIGTERM) is prev_term


@pytest.mark.parametrize(
    ("argv", "timeout"),
    [
        ((), 5.0),
        (("",), 5.0),
        ((sys.executable, "-c", "pass"), 0.0),
        ((sys.executable, "-c", "pass"), -1.0),
        ((sys.executable, "-c", "pass"), float("nan")),
        ((sys.executable, "-c", "pass"), float("inf")),
    ],
)
def test_execute_validates_arguments(tmp_path: Path, argv: tuple[str, ...], timeout: float) -> None:
    with pytest.raises(ValueError):
        supervisor.execute(argv, cwd=tmp_path, timeout=timeout)


def test_execute_timeout_cleans_stubborn_descendants_and_leaves_unrelated_alive(
    tmp_path: Path,
) -> None:
    unrelated = _spawn_unrelated_sleeper()
    child_pid_file = tmp_path / "child.pid"
    grandchild_pid_file = tmp_path / "grandchild.pid"
    grandchild_script = (
        "import os, pathlib, signal, sys, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()), encoding='utf-8'); "
        "time.sleep(60)"
    )
    child_script = (
        "import os, pathlib, subprocess, sys, time; "
        "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()), encoding='utf-8'); "
        "subprocess.Popen([sys.executable, '-c', sys.argv[3], sys.argv[2]]); "
        "time.sleep(60)"
    )

    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)
    try:
        with pytest.raises(TimeoutError) as exc_info:
            supervisor.execute(
                (
                    sys.executable,
                    "-c",
                    child_script,
                    str(child_pid_file),
                    str(grandchild_pid_file),
                    grandchild_script,
                ),
                cwd=tmp_path,
                timeout=1.0,
            )

        assert str(child_pid_file) not in str(exc_info.value)
        child_pid = int(_wait_file_text(child_pid_file, timeout=1.0))
        grandchild_pid = int(_wait_file_text(grandchild_pid_file, timeout=1.0))
        assert _wait_pid_gone(child_pid), f"Child {child_pid} survived timeout cleanup"
        assert _wait_pid_gone(grandchild_pid), f"Grandchild {grandchild_pid} survived timeout cleanup"
        assert unrelated.poll() is None, "Unrelated process was terminated"
        assert signal.getsignal(signal.SIGINT) is prev_int
        assert signal.getsignal(signal.SIGTERM) is prev_term
    finally:
        _stop_unrelated_sleeper(unrelated)


def test_execute_cleans_lingering_descendant_after_normal_exit(tmp_path: Path) -> None:
    unrelated = _spawn_unrelated_sleeper()
    grandchild_pid_file = tmp_path / "lingering.pid"
    grandchild_script = (
        "import os, pathlib, sys, time; "
        "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()), encoding='utf-8'); "
        "time.sleep(60)"
    )
    child_script = (
        "import pathlib, subprocess, sys, time; "
        "subprocess.Popen([sys.executable, '-c', sys.argv[2], sys.argv[1]]); "
        "p = pathlib.Path(sys.argv[1]); "
        "deadline = time.monotonic() + 5.0\n"
        "while time.monotonic() < deadline and not (p.is_file() and p.read_text().strip()):\n"
        "    time.sleep(0.02)\n"
    )
    try:
        rc = supervisor.execute(
            (sys.executable, "-c", child_script, str(grandchild_pid_file), grandchild_script),
            cwd=tmp_path,
            timeout=10.0,
        )
        assert rc == 0
        grandchild_pid = int(_wait_file_text(grandchild_pid_file, timeout=1.0))
        assert _wait_pid_gone(grandchild_pid), f"Lingering grandchild {grandchild_pid} survived exit"
        assert unrelated.poll() is None, "Unrelated process was terminated"
    finally:
        _stop_unrelated_sleeper(unrelated)


@pytest.mark.parametrize("cancel_signal", [signal.SIGINT, signal.SIGTERM])
def test_execute_cancellation_kills_tree_and_restores_signal_handlers(
    tmp_path: Path,
    cancel_signal: int,
) -> None:
    unrelated = _spawn_unrelated_sleeper()
    child_pid_file = tmp_path / "child.pid"
    grandchild_pid_file = tmp_path / "grandchild.pid"
    ready_file = tmp_path / "ready.flag"

    grandchild_script = (
        "import os, pathlib, sys, time; "
        "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()), encoding='utf-8'); "
        "time.sleep(60)"
    )
    child_script = (
        "import os, pathlib, subprocess, sys, time; "
        "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()), encoding='utf-8'); "
        "subprocess.Popen([sys.executable, '-c', sys.argv[4], sys.argv[2]]); "
        "gp = pathlib.Path(sys.argv[2]); "
        "deadline = time.monotonic() + 5.0\n"
        "while time.monotonic() < deadline and not (gp.is_file() and gp.read_text().strip()):\n"
        "    time.sleep(0.02)\n"
        "pathlib.Path(sys.argv[3]).write_text('ready', encoding='utf-8'); "
        "time.sleep(60)"
    )

    def sentinel_handler(_signum: int, _frame: Any) -> None:
        return None

    orig_int = signal.getsignal(signal.SIGINT)
    orig_term = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, sentinel_handler)
    signal.signal(signal.SIGTERM, sentinel_handler)

    def send_cancel_when_ready() -> None:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if ready_file.is_file():
                signal.raise_signal(cancel_signal)
                return
            time.sleep(0.02)

    trigger = threading.Thread(target=send_cancel_when_ready, daemon=True)
    trigger.start()

    try:
        with pytest.raises(KeyboardInterrupt):
            supervisor.execute(
                (
                    sys.executable,
                    "-c",
                    child_script,
                    str(child_pid_file),
                    str(grandchild_pid_file),
                    str(ready_file),
                    grandchild_script,
                ),
                cwd=tmp_path,
                timeout=15.0,
            )

        trigger.join(timeout=2.0)
        child_pid = int(_wait_file_text(child_pid_file, timeout=1.0))
        grandchild_pid = int(_wait_file_text(grandchild_pid_file, timeout=1.0))
        assert _wait_pid_gone(child_pid), f"Child {child_pid} survived {cancel_signal}"
        assert _wait_pid_gone(grandchild_pid), f"Grandchild {grandchild_pid} survived {cancel_signal}"
        assert unrelated.poll() is None, "Unrelated process was terminated"
        assert signal.getsignal(signal.SIGINT) is sentinel_handler
        assert signal.getsignal(signal.SIGTERM) is sentinel_handler
    finally:
        signal.signal(signal.SIGINT, orig_int)
        signal.signal(signal.SIGTERM, orig_term)
        _stop_unrelated_sleeper(unrelated)


def test_execute_works_from_worker_thread(tmp_path: Path) -> None:
    result: dict[str, int | BaseException] = {}

    def run_in_thread() -> None:
        try:
            result["rc"] = supervisor.execute(
                (sys.executable, "-c", "import sys; sys.exit(5)"),
                cwd=tmp_path,
                timeout=10.0,
            )
        except BaseException as exc:  # pragma: no cover - surfaced by assertion
            result["exc"] = exc

    worker = threading.Thread(target=run_in_thread)
    worker.start()
    worker.join(timeout=10.0)
    assert not worker.is_alive()
    assert "exc" not in result
    assert result["rc"] == 5
