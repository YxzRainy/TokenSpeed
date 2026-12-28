"""Detect local clients without inspecting arguments, environment or open documents."""

import csv
import ctypes
import os
import subprocess
import sys
from pathlib import PurePosixPath

# Match main executables only. In particular, crash reporters and detached
# opencode-cli / zcode-host-local services can outlive the desktop window.
_EXECUTABLES = {
    "codex": "codex",
    "workbuddy": "workbuddy",
    "qoder cn": "qoder",
    "qoder-cn": "qoder",
    "cursor": "cursor",
    "opencode": "opencode",
    "opencode 2": "opencode",
    "zcode": "zcode",
    "kimi": "kimi",
    "minimax code": "minimax",
    "claude": "claude",
    "deepseek harness": "deepseek",
    "dsh": "deepseek",
    "lm studio": "lmstudio",
    "antigravity": "antigravity",
}
_ELECTRON = {"workbuddy.app": "workbuddy", "qoder cn.app": "qoder"}


def client_for_executable(executable: str) -> str | None:
    path = PurePosixPath(executable.casefold())
    if PurePosixPath(executable).name == "kimi" and path.parent.name != "macos":
        return None
    if path.name == "electron" and path.parent.parts[-2:] == ("contents", "macos"):
        return _ELECTRON.get(path.parents[2].name)
    return _EXECUTABLES.get(path.name.removesuffix(".exe"))


def _mac_executables() -> list[str]:
    """Limit the macOS snapshot to executable paths for the current user.

    Under load, running ps for every poll can time out even with a live
    desktop client. libproc needs neither a subprocess nor command lines.
    """
    lib = ctypes.CDLL("/usr/lib/libproc.dylib")
    lib.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    uid = os.getuid()
    proc_uid_only = 4  # sys/proc_info.h
    size = lib.proc_listpids(proc_uid_only, uid, None, 0)
    if size <= 0:
        return []
    # proc_listpids returns a byte count. Allow for processes starting
    # between calls, and don't report a truncated list as a snapshot.
    width = ctypes.sizeof(ctypes.c_int)
    pids = (ctypes.c_int * (size // width + 128))()
    used = lib.proc_listpids(proc_uid_only, uid, pids, ctypes.sizeof(pids))
    if not 0 < used < ctypes.sizeof(pids) or used % width:
        return []
    path = ctypes.create_string_buffer(4096)  # PROC_PIDPATHINFO_MAXSIZE
    return [
        os.fsdecode(path.value)
        for pid in pids[: used // width]
        if pid > 0 and lib.proc_pidpath(pid, path, len(path)) > 0
    ]


def running_clients() -> set[str] | None:
    """One current-user process snapshot per poll. None means detection failed."""
    if sys.platform == "darwin":
        try:
            if names := _mac_executables():
                return {agent for name in names if (agent := client_for_executable(name))}
        except (OSError, AttributeError):
            pass  # Fall back to ps when libproc is unavailable.
    try:
        if sys.platform == "win32":
            user = os.environ["USERNAME"]
            command = ["tasklist", "/FO", "CSV", "/NH", "/FI", f"USERNAME eq {user}"]
        else:
            command = ["ps", "-U", str(os.getuid()), "-ww", "-o", "stat=,comm="]
        output = subprocess.run(
            command, capture_output=True, text=True, errors="replace", timeout=2, check=True
        ).stdout.splitlines()
        if sys.platform == "win32":
            names = [row[0] for row in csv.reader(output) if len(row) >= 2]
        else:
            names = [
                parts[1]
                for line in output
                if len(parts := line.split(None, 1)) == 2 and parts[0][0] not in "ZX"
            ]
        if not names:
            return None
        return {agent for name in names if (agent := client_for_executable(name))}
    except (OSError, KeyError, csv.Error, subprocess.SubprocessError):
        return None
