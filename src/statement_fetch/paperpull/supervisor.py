"""Foreground process supervisor for a trusted external PaperPull app."""

from __future__ import annotations

import ctypes
import math
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from types import FrameType

_POSIX_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "TMPDIR",
        "TEMP",
        "TMP",
        "TZ",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XAUTHORITY",
        "XDG_RUNTIME_DIR",
        "XDG_SESSION_TYPE",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
    }
)

_WINDOWS_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "PATH",
        "PATHEXT",
        "COMSPEC",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "OS",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "TEMP",
        "TMP",
        "TZ",
    }
)

_TERM_GRACE_SECONDS: float = 2.0
_KILL_GRACE_SECONDS: float = 2.0
_POLL_INTERVAL_SECONDS: float = 0.025


def build_child_env(
    source_env: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
) -> dict[str, str]:
    """Build a minimal allowlisted environment for the supervised child."""
    env = os.environ if source_env is None else source_env
    target_platform = sys.platform if platform is None else platform
    child_env: dict[str, str] = {}

    if target_platform == "win32":
        for key, value in env.items():
            if key.upper() in _WINDOWS_ENV_ALLOWLIST:
                child_env[key] = value
    else:
        for key in _POSIX_ENV_ALLOWLIST:
            found = env.get(key)
            if found is not None:
                child_env[key] = found

    child_env["PYTHONUTF8"] = "1"
    child_env["PYTHONIOENCODING"] = "utf-8"
    return child_env


def _wait(
    proc: subprocess.Popen[bytes], timeout: float, cancelled: Callable[[], bool]
) -> int:
    deadline = time.monotonic() + timeout
    while not cancelled():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("provider_timeout")
        try:
            return proc.wait(timeout=min(remaining, 0.15))
        except subprocess.TimeoutExpired:
            continue
    raise KeyboardInterrupt


def _reap_bounded(proc: subprocess.Popen[bytes], deadline_seconds: float) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.wait(timeout=deadline_seconds)
    except subprocess.TimeoutExpired:
        pass


if sys.platform != "win32":

    def _posix_group_exists(pgid: int) -> bool:
        if pgid <= 0 or pgid == os.getpgrp():
            return False
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def _posix_signal_group(pgid: int, sig: int) -> None:
        if pgid <= 0 or pgid == os.getpgrp():
            return
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def _posix_wait_group_gone(
        proc: subprocess.Popen[bytes],
        pgid: int,
        timeout: float,
    ) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if proc.poll() is None:
                if remaining <= 0:
                    return False
                try:
                    proc.wait(timeout=min(remaining, _POLL_INTERVAL_SECONDS))
                except subprocess.TimeoutExpired:
                    continue
            if not _posix_group_exists(pgid):
                return True
            if remaining <= 0:
                return False
            time.sleep(min(remaining, _POLL_INTERVAL_SECONDS))

    def _posix_cleanup_tree(proc: subprocess.Popen[bytes], pgid: int) -> None:
        """Terminate the child process group and bound reaping on POSIX."""
        if proc.poll() is not None and not _posix_group_exists(pgid):
            return
        _posix_signal_group(pgid, signal.SIGTERM)
        if not _posix_wait_group_gone(proc, pgid, _TERM_GRACE_SECONDS):
            _posix_signal_group(pgid, signal.SIGKILL)
            _posix_wait_group_gone(proc, pgid, _KILL_GRACE_SECONDS)
        _reap_bounded(proc, _KILL_GRACE_SECONDS)

    def _execute_posix(
        argv: tuple[str, ...],
        cwd: Path,
        child_env: dict[str, str],
        timeout: float,
        stdout: int,
        cancelled: Callable[[], bool],
    ) -> int:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=child_env,
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        try:
            return _wait(proc, timeout, cancelled)
        finally:
            _posix_cleanup_tree(proc, proc.pid)


if sys.platform == "win32":

    class _JobObjectBasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JobObjectExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JobObjectBasicLimitInformation),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _JOB_OBJECT_EXTENDED_LIMIT_INFO_CLASS = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001

    class _WindowsJob:
        """Fail-closed Windows Job Object with KILL_ON_JOB_CLOSE."""

        def __init__(self) -> None:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
            kernel32.CreateJobObjectW.restype = ctypes.c_void_p
            kernel32.SetInformationJobObject.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.c_uint32,
            ]
            kernel32.SetInformationJobObject.restype = ctypes.c_int
            kernel32.OpenProcess.argtypes = [
                ctypes.c_uint32,
                ctypes.c_int,
                ctypes.c_uint32,
            ]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.AssignProcessToJobObject.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
            ]
            kernel32.AssignProcessToJobObject.restype = ctypes.c_int
            kernel32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            kernel32.TerminateJobObject.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int

            self._kernel32 = kernel32
            handle = kernel32.CreateJobObjectW(None, None)
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())
            self._handle: int = int(handle)
            info = _JobObjectExtendedLimitInformation()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                ctypes.c_void_p(self._handle),
                _JOB_OBJECT_EXTENDED_LIMIT_INFO_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                err = ctypes.get_last_error()
                self.close()
                raise ctypes.WinError(err)

        def assign_pid(self, pid: int) -> None:
            proc_handle = self._kernel32.OpenProcess(
                _PROCESS_SET_QUOTA | _PROCESS_TERMINATE,
                False,
                pid,
            )
            if not proc_handle:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                ok = self._kernel32.AssignProcessToJobObject(
                    ctypes.c_void_p(self._handle),
                    ctypes.c_void_p(proc_handle),
                )
                if not ok:
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                self._kernel32.CloseHandle(ctypes.c_void_p(proc_handle))

        def terminate(self, exit_code: int = 1) -> None:
            if self._handle:
                self._kernel32.TerminateJobObject(
                    ctypes.c_void_p(self._handle), exit_code
                )

        def close(self) -> None:
            if self._handle:
                handle = self._handle
                self._handle = 0
                self._kernel32.CloseHandle(ctypes.c_void_p(handle))

    # Hold a trusted bootstrap on an input byte until job assignment. A
    # provider (or venv redirector) started before assignment could spawn
    # children outside the job. No input ever reaches the actual app.
    # Only the bootstrap can write to this error pipe. Keep launch errors
    # distinct from all provider exit codes without forwarding diagnostics.
    _BOOTSTRAP = """
import subprocess, sys
if sys.stdin.buffer.read(1) != b'1':
    sys.exit(1)
try:
    child = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL,
                             stdout=sys.stdout, stderr=subprocess.DEVNULL)
except OSError:
    sys.stderr.buffer.write(b'!')
    sys.exit(1)
sys.exit(child.wait())
"""

    def _execute_win32(
        argv: tuple[str, ...],
        cwd: Path,
        child_env: dict[str, str],
        timeout: float,
        stdout: int,
        cancelled: Callable[[], bool],
    ) -> int:
        job = _WindowsJob()
        try:
            proc = subprocess.Popen(
                (
                    getattr(sys, "_base_executable", sys.executable),
                    "-I",
                    "-S",
                    "-c",
                    _BOOTSTRAP,
                    *argv,
                ),
                cwd=cwd,
                env=child_env,
                shell=False,
                stdin=subprocess.PIPE,
                stdout=stdout,
                stderr=subprocess.PIPE,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
                close_fds=True,
            )
            try:
                assert proc.stdin is not None and proc.stderr is not None
                with proc.stderr:
                    with proc.stdin:
                        job.assign_pid(proc.pid)
                        if cancelled():
                            raise KeyboardInterrupt
                        proc.stdin.write(b"1")
                    code = _wait(proc, timeout, cancelled)
                    if code and proc.stderr.read(1) == b"!":
                        raise OSError("provider_launch_failed")
                    return code
            finally:
                job.terminate()
                if proc.poll() is None:
                    proc.kill()
                    _reap_bounded(proc, _KILL_GRACE_SECONDS)
        finally:
            job.close()


def execute(
    argv: tuple[str, ...],
    cwd: Path,
    timeout: float,
    *,
    stdout: int = subprocess.DEVNULL,
    mark: str = "",
) -> int:
    """Run a trusted external Python app in the foreground with bounded cleanup.

    Returns the child process exit code (including nonzero).
    Raises TimeoutError on timeout, KeyboardInterrupt on SIGINT/SIGTERM,
    OSError on launch failure, and ValueError on invalid arguments.
    """
    if (
        not isinstance(argv, tuple)
        or not argv
        or not all(isinstance(a, str) for a in argv)
        or not argv[0]
    ):
        raise ValueError("argv must be a non-empty tuple of strings")
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError("timeout must be a positive finite number")

    work_dir = Path(cwd)
    child_env = build_child_env()
    if mark:
        child_env["PAPERPULL_RUN_MARK"] = mark

    # A signal handler raising inside Popen could lose the only child
    # handle. Defer cancellation until the cleanup handlers are in place.
    stopped = False

    def cancel(_signum: int, _frame: FrameType | None) -> None:
        nonlocal stopped
        stopped = True

    previous = {}
    try:
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous[sig] = signal.signal(sig, cancel)
        if sys.platform == "win32":
            code = _execute_win32(
                argv, work_dir, child_env, timeout, stdout, lambda: stopped
            )
        else:
            code = _execute_posix(
                argv, work_dir, child_env, timeout, stdout, lambda: stopped
            )
        if stopped:
            raise KeyboardInterrupt
        return code
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
