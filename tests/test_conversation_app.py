import json
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime
from datetime import time as clock

from fastapi.testclient import TestClient

from tokenspeed.app import create_app

ROOT = "01900001-0000-7000-8000-000000000001"
TURN = "01900004-0000-7000-8000-000000000004"


def test_chatgpt_catalog_activity_is_separate_from_usage_and_respects_pause(tmp_path):
    path = tmp_path / ".codex/sqlite/codex.db"
    path.parent.mkdir(parents=True)
    midnight = datetime.combine(date.today(), clock.min).timestamp()
    with TestClient(
        create_app(tmp_path / "data", client_probe=lambda: {"codex"}, codex_home=tmp_path)
    ) as client:
        assert client.get("/api/agents").json()["chatgpt_today"] is None
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE local_thread_catalog_hosts(host_id, host_kind);
                INSERT INTO local_thread_catalog_hosts VALUES ('private', 'chatgpt'), ('l','local');
                CREATE TABLE local_thread_catalog(host_id, thread_id, source_updated_at,
                    conversation_origin, source_kind, missing_candidate, display_title);
            """)
            db.executemany(
                "INSERT INTO local_thread_catalog VALUES (?, ?, ?, ?, 'chatgpt', ?, 'SECRET')",
                [
                    ("private", ROOT, midnight, "tpp", 0),
                    ("private", ROOT, midnight + 1, "tpp", 0),
                    ("private", TURN, midnight - 1, None, 0),
                    ("private", TURN, midnight, None, 1),
                    ("l", TURN, midnight, None, 0),
                ],
            )
            db.commit()
            snapshot = client.get("/api/agents").json()
            chats = snapshot["chatgpt_today"]
            assert chats["count"] == 1 and chats["sessions"][0]["work"]
            assert "private" not in str(chats) and "SECRET" not in str(chats)
            assert snapshot["codex_today"]["total_tokens"] is None
            db.execute("UPDATE local_thread_catalog SET missing_candidate = 0")
            db.commit()
            assert client.get("/api/agents").json()["chatgpt_today"]["count"] == 2
            client.post("/api/agents/observation", json={"enabled": False})
            assert "chatgpt_today" not in client.get("/api/agents").json()


def test_codex_catalog_updates_without_creating_measurements(tmp_path):
    local = tmp_path / ".codex"
    local.mkdir()
    desktop = local / "models_cache.codex_work_desktop.json"
    shared = local / "models_cache.json"
    shared.write_text(json.dumps({"models": [{"slug": "shared-model", "visibility": "list"}]}))
    desktop.write_text("{")
    with TestClient(
        create_app(tmp_path / "data", client_probe=lambda: {"codex"}, codex_home=tmp_path)
    ) as client:
        snapshot = client.get("/api/agents").json()
        assert snapshot["codex_model_catalog"] == [{"id": "shared-model", "label": "shared-model"}]
        desktop.write_text(
            json.dumps(
                {
                    "identity": {"ignored": "private"},
                    "models": [
                        {"slug": "new-model", "display_name": "New Model", "visibility": "list"},
                        {"slug": "new-model", "display_name": "Duplicate", "visibility": "list"},
                        {"slug": "hidden", "visibility": "hide"},
                        {"slug": "invalid name", "visibility": "list"},
                    ],
                }
            )
        )
        snapshot = client.get("/api/agents").json()
        assert snapshot["codex_model_catalog"] == [{"id": "new-model", "label": "New Model"}]
        assert snapshot["codex_models"] == []
        assert snapshot["codex_token_window"]["turn_count"] == 0


def test_native_turn_summary_is_available_without_otlp_and_stays_isolated(tmp_path):
    directory = tmp_path / ".codex/sessions/2026/11/01"
    directory.mkdir(parents=True)
    path = directory / f"rollout-2026-11-01T13-43-26-{ROOT}.jsonl"

    def row(kind, payload, stamp="2026-11-01T05:43:26+00:00"):
        return json.dumps({"type": kind, "timestamp": stamp, "payload": payload}) + "\n"

    common = {"turn_id": TURN, "root_turn_id": TURN}
    path.write_text(
        row(
            "session_meta",
            {
                "id": ROOT,
                "session_id": ROOT,
                "source": "vscode",
                "timestamp": "2026-10-30T01:00:00+00:00",
            },
        )
        + row("event_msg", {"type": "task_started", **common})
        + row("turn_context", {"model": "test-model", "effort": "max", **common})
        + row(
            "token_usage_record",
            {
                "thread_id": ROOT,
                "session_id": ROOT,
                "response_id": "response-1",
                "usage": {
                    "input_tokens": 1000,
                    "cached_input_tokens": 600,
                    "output_tokens": 300,
                    "total_tokens": 1300,
                },
                **common,
            },
            "2026-11-01T05:43:35+00:00",
        )
        + row("event_msg", {"type": "task_complete", **common}, "2026-11-01T05:43:36+00:00")
    )
    with closing(sqlite3.connect(tmp_path / ".codex/logs_2.sqlite")) as db:
        db.execute(
            "CREATE TABLE logs(id INTEGER PRIMARY KEY, thread_id, target, feedback_log_body)"
        )
        db.execute(
            "INSERT INTO logs VALUES(1, ?, 'feedback_tags', ?)",
            (ROOT, f'turn.id="{TURN}" tags_json=' + json.dumps({"service_tier": "priority"})),
        )
        db.commit()
    data = tmp_path / "data"
    with TestClient(
        create_app(data, client_probe=lambda: {"codex"}, codex_home=tmp_path)
    ) as client:
        for _ in range(50):
            snapshot = client.get("/api/agents").json()
            if snapshot.get("conversations"):
                break
            time.sleep(0.01)
        summary = snapshot["conversations"][0]
        assert summary["call_count"] == 1
        assert summary["total_tokens"] == 1300
        assert summary["avg_tps"] == 30
        assert snapshot["codex_last_response_at"] == "2026-11-01T05:43:35+00:00"
        assert snapshot["codex_models"][0]["id"] == "test-model"
        assert snapshot["codex_models"][0]["token_window"]["avg_tps"] == 30
        assert summary["boundary_complete"]
        assert snapshot["sessions"][0]["id"] == ROOT
        assert snapshot["sessions"][0]["source"] == "codex_local"
        assert snapshot["sessions"][0]["calls"] == []
        index = tmp_path / ".codex/session_index.jsonl"
        index.write_text(json.dumps({"id": ROOT, "thread_name": "核对本轮用量"}))
        compact = client.get("/api/agents?compact=true").json()
        assert compact["codex_session_titles"] == {ROOT: "核对本轮用量"}
        page = client.get(
            "/api/agents/conversations", params={"agent": "codex", "session_id": ROOT}
        )
        for turn in (summary, compact["conversations"][0], page.json()["conversations"][0]):
            assert turn["reasoning_effort"] == "max"
            assert turn["service_tier"] == "priority"
        client.post("/api/agents/observation", json={"enabled": False})
        assert "codex_session_titles" not in client.get("/api/agents").json()
        client.post("/api/agents/observation", json={"enabled": True})
        index.unlink()
        assert client.get("/api/agents/diagnostics").json()["codex_conversations"][
            "usage_available"
        ]
    with TestClient(
        create_app(data, client_probe=lambda: {"codex"}, codex_home=tmp_path)
    ) as client:
        snapshot = client.get("/api/agents").json()
        assert snapshot["conversations"][0]["call_count"] == 1
        assert snapshot["codex_session_titles"] == {}
        assert snapshot["codex_last_response_at"] == "2026-11-01T05:43:35+00:00"


def test_cloud_estimates_are_separate_and_reject_duplicate_or_private_data(tmp_path):
    path = tmp_path / "cloud-estimates.json"
    payload = {
        "as_of": "2026-12-13T21:00:00+08:00",
        "tokenizer": "o200k_base",
        "sessions": [
            {
                "day": "2026-12-12",
                "session": "aaaaaaaa",
                "model": "test-model",
                "turns": 1,
                "messages": 2,
                "assistant": 20,
                "commands": 35,
                "failed": 1,
            }
        ],
    }
    path.write_text(json.dumps(payload))
    with TestClient(create_app(tmp_path)) as client:
        snapshot = client.get("/api/agents").json()
        assert snapshot["cloud_estimates"]["sessions"][0]["assistant"] == 20
        assert snapshot["codex_model_sessions"] == []
        assert snapshot["codex_token_window"]["total_tokens"] == 0
        assert snapshot["codex_today"]["total_tokens"] is None
        payload["sessions"] *= 2
        path.write_text(json.dumps(payload))
        assert client.get("/api/agents").json()["cloud_estimates"] is None
        payload["sessions"].pop()
        payload["sessions"][0]["prompt"] = "PRIVATE"
        path.write_text(json.dumps(payload))
        assert client.get("/api/agents").json()["cloud_estimates"] is None
