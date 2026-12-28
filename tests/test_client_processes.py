import ctypes
import os
import time
from threading import Event
from unittest.mock import Mock

from fastapi.testclient import TestClient

from tokenspeed.app import create_app
from tokenspeed.client_processes import client_for_executable, running_clients


def test_only_main_executables_match(monkeypatch):
    for path, name in [
        ("WorkBuddy.app/Contents/MacOS/Electron", "workbuddy"),
        ("Qoder CN.app/Contents/MacOS/Qoder CN", "qoder"),
        ("OpenCode 2.app/Contents/MacOS/OpenCode", "opencode"),
        ("ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex", "codex"),
        ("Cursor.exe", "cursor"),
        ("Kimi", "kimi"),
        ("MiniMax Code", "minimax"),
        ("ZCode", "zcode"),
    ]:
        assert client_for_executable("/Applications/" + path) == name
    for executable in [
        "CursorUIViewService",
        "ZCode Helper",
        "zcode-host-local-1",
        "opencode-cli",
        "OpenCode 2.app/Contents/Frameworks/Helpers/chrome_crashpad_handler",
        "ChatGPT",
        "CodexBar",
        "Other.app/Contents/MacOS/Electron",
    ]:
        assert client_for_executable(executable) is None

    def failed(*args, **kwargs):
        raise PermissionError

    monkeypatch.setattr("tokenspeed.client_processes._mac_executables", failed)
    monkeypatch.setattr("tokenspeed.client_processes.subprocess.run", failed)
    assert running_clients() is None


def test_macos_checks_current_user_paths_and_skips_exited_processes(monkeypatch):
    monkeypatch.setattr("tokenspeed.client_processes.sys.platform", "darwin")
    monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
    width = ctypes.sizeof(ctypes.c_int)

    def pids(scope, uid, output, size):
        assert (scope, uid) == (4, 501)
        if output is not None:
            assert size == ctypes.sizeof(output)
            output[:3] = (101, 102, 103)
        return 3 * width

    def path(pid, output, size):
        if pid == 102:
            return 0
        output.value = (
            b"/Applications/WorkBuddy.app/Contents/MacOS/Electron"
            if pid == 101
            else b"/Applications/Other.app/Contents/MacOS/Electron"
        )
        return len(output.value)

    lib = Mock()
    lib.proc_listpids.side_effect = pids
    lib.proc_pidpath.side_effect = path
    monkeypatch.setattr(ctypes, "CDLL", lambda name: lib)
    fallback = Mock(return_value=Mock(stdout="S /Applications/Cursor.app/Contents/MacOS/Cursor\n"))
    monkeypatch.setattr("tokenspeed.client_processes.subprocess.run", fallback)
    assert running_clients() == {"workbuddy"}
    fallback.assert_not_called()
    lib.proc_listpids.side_effect = OSError
    assert running_clients() == {"cursor"}
    fallback.assert_called_once()


def test_process_changes_control_background_readers_without_refresh(tmp_path, monkeypatch):
    running = set()
    scanned = Event()
    scans = []

    class Monitor:
        def __init__(self, **kwargs):
            pass

        def scan(self):
            scans.append(time.monotonic())
            scanned.set()
            return [{"timestamp": "2026-10-10T00:00:00Z"}]

        def snapshot(self, observing=True):
            return {
                "status": "watching",
                "active_sessions": [{"session_id": "a", "last_seen": "2026-10-10T00:00:00Z"}],
            }

    monkeypatch.setattr("tokenspeed.app.WorkBuddyMonitor", Monitor)
    monkeypatch.setattr("tokenspeed.app.PROCESS_POLL_SECONDS", 0.04)
    app = create_app(tmp_path, workbuddy_home=tmp_path, client_probe=lambda: running)
    with TestClient(app) as client:

        def wait_for(expected):
            for _ in range(160):
                info = client.get("/api/agents/workbuddy").json()
                if info["status"] == expected:
                    return info
                time.sleep(0.02)
            raise AssertionError(info)

        assert not wait_for("stopped")["listening"]
        assert not client.get("/api/agents?compact=true").json()["workbuddy"]["running"]
        assert not scans
        running.add("workbuddy")
        assert scanned.wait(1)
        assert wait_for("watching")["listening"]
        running.clear()
        closed = wait_for("stopped")
        assert not closed["listening"] and not closed["active_sessions"]
        assert closed["last_scan_at"] and closed["last_record_at"]
        running = None
        unknown = wait_for("unknown")
        assert unknown["running"] is None and not unknown["listening"]
        scanned.clear()
        assert not scanned.wait(2.1)
        running = {"workbuddy"}
        assert scanned.wait(1)
        assert wait_for("watching")["listening"]
        client.post("/api/agents/observation", json={"enabled": False})
        assert not wait_for("paused")["listening"]
