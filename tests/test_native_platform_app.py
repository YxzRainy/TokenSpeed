import time

import pytest
from fastapi.testclient import TestClient

from tokenspeed.app import create_app
from tokenspeed.conversations import ConversationRegistry
from tokenspeed.storage import Store


def native_boundary(agent, session="session-1", turn="turn-1", event=None, **changes):
    return {
        "id": f"{agent}:{session}:{turn}:{event or 'observed'}",
        "kind": "conversation_boundary",
        "agent": agent,
        "source": agent + "_local",
        "session_id": f"{agent}:local:{session}",
        "thread_id": f"{agent}:local:{session}",
        "turn_id": f"{agent}:{turn}",
        "root_turn_id": f"{agent}:{turn}",
        "event": event,
        "is_root": True,
        "timestamp": "2026-11-01T04:00:00+00:00",
        "status": "running" if event == "started" else "completed",
        "prompt": "PRIVATE_DIALOGUE_CANARY",
        **changes,
    }


@pytest.mark.parametrize("agent", ["deepseek", "cursor", "opencode", "zcode", "kimi"])
def test_native_user_turns_do_not_become_fake_model_requests(tmp_path, monkeypatch, agent):
    class Monitor:
        def __init__(self, **kwargs):
            self.pending = [
                native_boundary(agent, event="started"),
                native_boundary(agent, event="completed", timestamp="2026-11-01T04:00:02+00:00"),
                native_boundary(agent, turn="turn-2"),
                native_boundary(agent, session="session-2"),
            ]

        def scan(self):
            events, self.pending = self.pending, []
            return events

        def snapshot(self, observing=True):
            return {"status": "watching" if observing else "paused", "usage_available": False}

    factory = {
        "deepseek": "DeepSeek",
        "cursor": "Cursor",
        "opencode": "OpenCode",
        "zcode": "ZCode",
        "kimi": "Kimi",
    }[agent]
    monkeypatch.setattr(f"tokenspeed.app.{factory}Monitor", Monitor)
    with TestClient(
        create_app(tmp_path, client_probe=lambda: {agent}, **{agent + "_home": tmp_path / "client"})
    ) as client:
        for _ in range(100):
            snapshot = client.get("/api/agents").json()
            if len(snapshot["conversations"]) == 3:
                break
            time.sleep(0.01)
        assert len(snapshot["conversations"]) == 3
        assert len(snapshot["sessions"]) == 2
        assert {s["turn_count"] for s in snapshot["sessions"]} == {1, 2}
        for summary in snapshot["conversations"]:
            assert summary["call_count"] == 0
            assert summary["calls"] == []
            assert summary["total_tokens"] is None
            assert summary["avg_tps"] is None
        measured = next(c for c in snapshot["conversations"] if c["boundary_complete"])
        assert measured["duration_ms"] == 2000
        assert measured["duration_scope"] == "conversation"
        assert measured["status"] == "completed"
        unmeasured = [c for c in snapshot["conversations"] if not c["boundary_complete"]]
        assert all(c["duration_ms"] is None for c in unmeasured)
        assert all(c["status"] == "completed" for c in unmeasured)
        assert "PRIVATE_DIALOGUE_CANARY" not in client.get("/api/agents").text
        client.post("/api/agents/observation", json={"enabled": False})
        assert client.get(f"/api/agents/{agent}").json()["status"] == "paused"


def test_every_observed_session_and_older_turn_can_be_loaded_after_global_limit(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        registry = client.app.state.conversations
        events = [native_boundary("cursor", turn=f"turn-{index:03}") for index in range(205)] + [
            native_boundary("deepseek", timestamp="2026-10-01T04:00:00+00:00")
        ]
        registry.ingest(events + events)
        snapshot = client.get("/api/agents").json()
        assert len(snapshot["conversations"]) == 200
        assert {s["agent"] for s in snapshot["sessions"]} == {"cursor", "deepseek"}
        params = {"agent": "cursor", "session_id": "cursor:local:session-1", "limit": 50}
        found = []
        while True:
            page = client.get("/api/agents/conversations", params=params).json()
            found.extend(c["id"] for c in page["conversations"])
            if page["next_cursor"] is None:
                break
            params["before"] = page["next_cursor"]
        assert len(found) == len(set(found)) == 205
        old = client.get(
            "/api/agents/conversations",
            params={
                "agent": "deepseek",
                "session_id": "deepseek:local:session-1",
            },
        ).json()
        assert len(old["conversations"]) == 1
        crossed = client.get(
            "/api/agents/conversations",
            params={
                "agent": "cursor",
                "session_id": "deepseek:local:session-1",
            },
        ).json()
        assert crossed["conversations"] == []
        assert (
            client.get("/api/agents/conversations", params={**params, "limit": 0}).status_code
            == 422
        )
        assert not client.app.state.deepseek.enabled
        assert not client.app.state.cursor.enabled


def test_native_turn_metadata_updates_same_row_without_guessing_timing_or_crossing_platforms(
    tmp_path,
):
    store = Store(tmp_path)
    try:
        registry = ConversationRegistry(store)
        for agent in ("deepseek", "cursor"):
            registry.ingest([native_boundary(agent, status="running")])
        assert len(registry.snapshot()) == 2
        assert all(c["status"] == "running" for c in registry.snapshot())
        registry.ingest([native_boundary("cursor", status="completed")])
        summaries = {c["agent"]: c for c in registry.snapshot()}
        assert summaries["cursor"]["status"] == "completed"
        assert summaries["deepseek"]["status"] == "running"
        assert all(c["duration_ms"] is None for c in summaries.values())
        assert len(ConversationRegistry(store).snapshot()) == 2
    finally:
        store.close()


@pytest.mark.parametrize("agent", ["deepseek", "cursor", "opencode", "zcode", "kimi"])
def test_ambiguous_completion_never_keeps_a_finished_turn_clock_running(tmp_path, agent):
    store = Store(tmp_path)
    try:
        registry = ConversationRegistry(store)
        registry.ingest(
            [
                native_boundary(agent, event="started"),
                native_boundary(agent, event="completed", timestamp="2026-11-01T04:00:02+00:00"),
                native_boundary(
                    agent,
                    event="completed",
                    id=f"{agent}:other-end",
                    timestamp="2026-11-01T04:00:03+00:00",
                ),
            ]
        )
        summary = registry.snapshot()[0]
        assert summary["status"] == "completed"
        assert summary["duration_ms"] is None
        assert summary["duration_scope"] == "unknown"
        assert not summary["boundary_complete"]
    finally:
        store.close()
