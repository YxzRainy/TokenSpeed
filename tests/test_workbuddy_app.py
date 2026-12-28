import time

from fastapi.testclient import TestClient

from tokenspeed.agents import AgentRegistry
from tokenspeed.app import create_app


def terminal_call(**changes):
    return {
        "id": "workbuddy-call-1",
        "kind": "request",
        "agent": "workbuddy",
        "source": "workbuddy_local",
        "session_id": "workbuddy:local:session-1",
        "request_id": "workbuddy-local:attempt-1",
        "timestamp": "2026-11-01T04:00:00+00:00",
        "end_time": "2026-11-01T04:00:02+00:00",
        "duration_ms": 2000,
        "duration_scope": "request",
        "timing_source": "workbuddy_local",
        "model": "test-model",
        "client_version": "5.9.3",
        "output_tokens": 120,
        "input_tokens": 50,
        "status": "success",
        **changes,
    }


def test_local_collector_ingests_real_measurements_and_exposes_status(tmp_path, monkeypatch):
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
                "version": "5.9.3",
                "message": "正在观察本机 WorkBuddy",
                "capabilities": ["用量", "本机观测计时"],
            }

    monkeypatch.setattr("tokenspeed.app.WorkBuddyMonitor", Monitor)
    with TestClient(
        create_app(tmp_path, client_probe=lambda: {"workbuddy"}, workbuddy_home=tmp_path / "client")
    ) as client:
        for _ in range(50):
            snapshot = client.get("/api/agents").json()
            if snapshot["sessions"]:
                break
            time.sleep(0.01)
        session = snapshot["sessions"][0]
        assert session["agent"] == "workbuddy"
        assert session["source"] == "workbuddy_local"
        assert session["request_count"] == 1
        assert session["output_tokens"] == 120
        call = session["calls"][0]
        assert call["avg_tps"] == 60
        assert call["duration_ms"] == 2000
        assert call["timing_source"] == "workbuddy_local"
        assert call["duration_scope"] == "request"
        assert call["end_time"] == "2026-11-01T04:00:02+00:00"
        assert snapshot["workbuddy"]["version"] == "5.9.3"
        assert client.get("/api/agents/workbuddy").json()["status"] == "watching"
        client.post("/api/agents/observation", json={"enabled": False})
        assert client.get("/api/agents/workbuddy").json()["status"] == "paused"
        assert client.get("/api/agents/diagnostics").json()["workbuddy"]["status"] == "paused"


def test_custom_data_directory_does_not_read_personal_client_files(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        assert not client.app.state.workbuddy.enabled
        assert client.get("/api/agents").json()["sessions"] == []


def test_collector_failure_is_sanitized_and_shutdown_remains_clean(tmp_path, monkeypatch):
    class UnreadableMonitor:
        def __init__(self, **kwargs):
            pass

        def scan(self):
            raise OSError("private-log-body-or-file-canary")

        def snapshot(self, observing=True):
            return {"status": "waiting", "installed": True, "message": "等待新活动"}

    monkeypatch.setattr("tokenspeed.app.WorkBuddyMonitor", UnreadableMonitor)
    with TestClient(
        create_app(tmp_path, client_probe=lambda: {"workbuddy"}, workbuddy_home=tmp_path / "client")
    ) as client:
        for _ in range(50):
            response = client.get("/api/agents/workbuddy")
            if response.json()["status"] == "unavailable":
                break
            time.sleep(0.01)
        assert response.json()["status"] == "unavailable"
        assert "private-log" not in response.text
        assert client.get("/api/agents").json()["sessions"] == []


def test_missing_usage_never_becomes_speed_and_sessions_remain_independent(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        registry = client.app.state.agents
        registry.ingest(
            [
                terminal_call(output_tokens=None),
                terminal_call(
                    id="workbuddy-call-2",
                    session_id="workbuddy:local:session-2",
                    output_tokens=80,
                ),
            ]
        )
        sessions = {s["id"]: s for s in client.get("/api/agents").json()["sessions"]}
        assert len(sessions) == 2
        first = sessions["workbuddy:local:session-1"]["calls"][0]
        assert first["avg_tps"] is None
        assert first["output_tokens"] is None
        assert first["duration_ms"] == 2000
        assert first["speed_unavailable_reason"] == "缺少输出 token 用量"
        assert sessions["workbuddy:local:session-2"]["calls"][0]["avg_tps"] == 40


def test_ingest_failure_retries_the_safe_batch_before_scanning_again(tmp_path, monkeypatch):
    class Monitor:
        def __init__(self, **kwargs):
            self.scans = 0

        def scan(self):
            self.scans += 1
            return [terminal_call()] if self.scans == 1 else []

        def snapshot(self, observing=True):
            return {"status": "watching", "installed": True, "message": "正在观察"}

    original_ingest = AgentRegistry.ingest
    attempts = []

    def temporarily_unavailable(self, events):
        attempts.append([event["id"] for event in events])
        if len(attempts) == 1:
            raise OSError("temporary-store-failure")
        return original_ingest(self, events)

    monkeypatch.setattr("tokenspeed.app.WorkBuddyMonitor", Monitor)
    monkeypatch.setattr(AgentRegistry, "ingest", temporarily_unavailable)
    with TestClient(
        create_app(tmp_path, client_probe=lambda: {"workbuddy"}, workbuddy_home=tmp_path / "client")
    ) as client:
        for _ in range(150):
            sessions = client.get("/api/agents").json()["sessions"]
            if sessions:
                break
            time.sleep(0.02)
        assert sessions[0]["calls"][0]["avg_tps"] == 60
        assert attempts[:2] == [["workbuddy-call-1"], ["workbuddy-call-1"]]
        assert client.app.state.workbuddy.scans == 1
        assert client.get("/api/agents/workbuddy").json()["status"] == "watching"


def test_sdk_activity_can_show_running_session_before_any_model_completes(tmp_path):
    import time
    from datetime import UTC, datetime

    now = datetime.now(UTC).isoformat()
    path = tmp_path / "client/.workbuddy/logs/2026-11-04/sdk/conversations/live.log"
    path.parent.mkdir(parents=True)
    path.write_text(
        now + ' state-machine:transition {"conversationId":"new-live","to":"working"}\n'
    )
    with TestClient(
        create_app(
            tmp_path / "store",
            client_probe=lambda: {"workbuddy"},
            workbuddy_home=tmp_path / "client",
        )
    ) as client:
        for _ in range(100):
            data = client.get("/api/agents").json()
            if data["workbuddy"]["active_sessions"]:
                break
            time.sleep(0.01)
        assert len(data["workbuddy"]["active_sessions"]) == 1
        assert len(data["sessions"]) == 1
        assert data["sessions"][0]["request_count"] == 0
        assert data["conversations"] == []


def test_final_model_usage_does_not_mark_whole_workbuddy_task_completed(tmp_path):
    from tokenspeed.conversations import ConversationRegistry
    from tokenspeed.storage import Store

    registry = ConversationRegistry(Store(tmp_path))
    registry.ingest([terminal_call(turn_id="user-turn")])
    summary = registry.snapshot()[0]
    assert summary["usage_complete"]
    assert summary["status"] == "incomplete"
    assert summary["duration_scope"] == "observed_calls"
    assert summary["avg_tps"] == 60
