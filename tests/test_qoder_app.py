import json
import time
from threading import Event

from fastapi.testclient import TestClient

from tokenspeed.app import create_app


def terminal_call(**changes):
    return {
        "id": "qoder-call-1",
        "kind": "request",
        "agent": "qoder",
        "source": "qoder_local",
        "session_id": "qoder:local:session-1",
        "request_id": "qoder-local:attempt-1",
        "turn_id": "qoder:turn:1",
        "timestamp": "2026-11-01T04:00:00+00:00",
        "end_time": "2026-11-01T04:00:02+00:00",
        "duration_ms": 2000,
        "duration_scope": "request",
        "timing_source": "qoder_local",
        "model": "test-model",
        "client_version": "test-version",
        "output_tokens": 120,
        "input_tokens": 50,
        "status": "success",
        "prompt": "PRIVATE_PROMPT_CANARY",
        **changes,
    }


def test_qoder_collector_exposes_isolated_calls_conversations_and_pause(tmp_path, monkeypatch):
    class Monitor:
        def __init__(self, home, enabled):
            self.pending = [terminal_call(), terminal_call()]
            self.enabled = enabled

        def scan(self):
            events, self.pending = self.pending, []
            return events

        def snapshot(self, observing=True):
            return {
                "status": "watching" if observing else "paused",
                "installed": True,
                "version": "test-version",
                "message": "正在观察本机 Qoder CN",
            }

    monkeypatch.setattr("tokenspeed.app.QoderMonitor", Monitor)
    with TestClient(
        create_app(tmp_path, client_probe=lambda: {"qoder"}, qoder_home=tmp_path / "client")
    ) as client:
        for _ in range(100):
            snapshot = client.get("/api/agents").json()
            if snapshot["sessions"] and snapshot["conversations"]:
                break
            time.sleep(0.01)
        session = snapshot["sessions"][0]
        assert session["agent"] == "qoder"
        assert session["source"] == "qoder_local"
        assert session["request_count"] == 1
        assert session["output_tokens"] == 120
        assert session["calls"][0]["avg_tps"] == 60
        assert session["calls"][0]["timing_source"] == "qoder_local"
        conversation = snapshot["conversations"][0]
        assert conversation["agent"] == "qoder"
        assert conversation["call_count"] == 1
        assert conversation["total_tokens"] == 170
        assert conversation["avg_tps"] == 60
        assert conversation["duration_scope"] == "observed_calls"
        assert not conversation["boundary_complete"]
        assert "PRIVATE_PROMPT_CANARY" not in client.get("/api/agents").text
        assert snapshot["qoder"]["version"] == "test-version"
        assert client.get("/api/agents/qoder").json()["status"] == "watching"
        client.post("/api/agents/observation", json={"enabled": False})
        assert client.get("/api/agents/qoder").json()["status"] == "paused"
        assert client.get("/api/agents/diagnostics").json()["qoder"]["status"] == "paused"


def test_custom_data_directory_does_not_read_personal_qoder_files(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        assert not client.app.state.qoder.enabled
        assert client.get("/api/agents").json()["sessions"] == []


def test_model_labels_are_exposed_without_rewriting_call_or_conversation_history(tmp_path):
    home = tmp_path / "client"
    cache = home / ".qoder-cn/.auth/dynamic-texts.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(
        json.dumps(
            {"locales": {"zh-CN": {"modelSelector.item.qmodel_latest": "Qwen4-Max-Preview"}}}
        )
    )
    with TestClient(
        create_app(tmp_path / "data", client_probe=lambda: {"qoder"}, qoder_home=home)
    ) as client:
        call = terminal_call(model="qmodel_latest")
        client.app.state.agents.ingest([call])
        client.app.state.conversations.ingest([call])
        snapshot = client.get("/api/agents").json()
        assert snapshot["qoder"]["model_labels"] == {"qmodel_latest": "Qwen4-Max-Preview"}
        assert snapshot["sessions"][0]["calls"][0]["model"] == "qmodel_latest"
        assert snapshot["conversations"][0]["models"] == ["qmodel_latest"]
        page = client.get(
            "/api/agents/conversations", params={"agent": "qoder", "session_id": call["session_id"]}
        ).json()
        assert page["conversations"][0]["models"] == ["qmodel_latest"]


def test_qoder_failure_retries_without_exposing_local_contents(tmp_path, monkeypatch):
    class Monitor:
        def __init__(self, **kwargs):
            pass

        def scan(self):
            raise OSError("PRIVATE_QODER_LOG_CANARY")

        def snapshot(self, observing=True):
            return {"status": "waiting", "installed": True, "message": "等待新活动"}

    monkeypatch.setattr("tokenspeed.app.QoderMonitor", Monitor)
    with TestClient(
        create_app(tmp_path, client_probe=lambda: {"qoder"}, qoder_home=tmp_path / "client")
    ) as client:
        for _ in range(100):
            response = client.get("/api/agents/qoder")
            if response.json()["status"] == "unavailable":
                break
            time.sleep(0.01)
        assert response.json()["status"] == "unavailable"
        assert "PRIVATE_QODER_LOG_CANARY" not in response.text


def test_qoder_missing_usage_or_timing_never_inherits_other_platform_speed(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        events = [
            terminal_call(input_tokens=None, output_tokens=None),
            terminal_call(
                id="qoder-no-timing",
                session_id="qoder:local:session-2",
                duration_ms=None,
                duration_scope=None,
                timing_source="unavailable",
            ),
            terminal_call(
                id="workbuddy-call",
                agent="workbuddy",
                source="workbuddy_local",
                session_id="workbuddy:local:session-1",
                timing_source="workbuddy_local",
            ),
        ]
        client.app.state.agents.ingest(events)
        client.app.state.conversations.ingest(events)
        snapshot = client.get("/api/agents").json()
        sessions = {item["id"]: item for item in snapshot["sessions"]}
        assert len(sessions) == 3
        for session_id in ("qoder:local:session-1", "qoder:local:session-2"):
            assert sessions[session_id]["calls"][0]["avg_tps"] is None
        assert sessions["workbuddy:local:session-1"]["calls"][0]["avg_tps"] == 60
        qoder = [item for item in snapshot["conversations"] if item["agent"] == "qoder"]
        assert len(qoder) == 2
        assert all(item["avg_tps"] is None for item in qoder)
        missing = next(item for item in qoder if item["session_id"] == "qoder:local:session-1")
        assert missing["total_tokens"] is None
        assert missing["input_tokens"] is None
        assert missing["output_tokens"] is None
        assert missing["duration_ms"] == 2000
        assert missing["calls"][0]["token_source"] is None


def test_pause_during_scan_defers_both_calls_and_conversations_until_resume(tmp_path, monkeypatch):
    scanning, release = Event(), Event()

    class Monitor:
        def __init__(self, **kwargs):
            self.pending = [terminal_call()]

        def scan(self):
            scanning.set()
            assert release.wait(5)
            events, self.pending = self.pending, []
            return events

        def snapshot(self, observing=True):
            return {"status": "waiting" if observing else "paused"}

    monkeypatch.setattr("tokenspeed.app.QoderMonitor", Monitor)
    with TestClient(
        create_app(tmp_path, client_probe=lambda: {"qoder"}, qoder_home=tmp_path / "client")
    ) as client:
        assert scanning.wait(5)
        try:
            client.post("/api/agents/observation", json={"enabled": False})
        finally:
            release.set()
        snapshot = client.get("/api/agents").json()
        assert snapshot["sessions"] == []
        assert snapshot["conversations"] == []
        client.post("/api/agents/observation", json={"enabled": True})
        for _ in range(150):
            snapshot = client.get("/api/agents").json()
            if snapshot["conversations"]:
                break
            time.sleep(0.02)
        assert len(snapshot["sessions"]) == 1
        assert snapshot["conversations"][0]["call_count"] == 1
