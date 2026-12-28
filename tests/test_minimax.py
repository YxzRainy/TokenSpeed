"""MiniMax Code's local v2 projection and the public listener contract."""

import json
import sqlite3
import time
from datetime import timedelta

from fastapi.testclient import TestClient

from tokenspeed.app import create_app
from tokenspeed.conversations import ConversationRegistry
from tokenspeed.local_sources import ScanHealth
from tokenspeed.minimax import MiniMaxMonitor
from tokenspeed.storage import Store

START = 1_800_000_000_000


def fixture(home):
    monitor = MiniMaxMonitor(home, app_paths=[])
    monitor.database.parent.mkdir(parents=True)
    with sqlite3.connect(monitor.database) as db:
        db.executescript("""
            CREATE TABLE local_runtime_sessions (session_id TEXT, session_kind TEXT,
              visibility TEXT, parent_session_id TEXT, updated_at_ms INT, title TEXT);
            CREATE TABLE local_runtime_turn_ingress (session_id TEXT, turn_id TEXT, status TEXT,
              accepted_at_ms INT, completed_at_ms INT, source TEXT, input_json TEXT);
            CREATE TABLE local_runtime_token_usage (id INTEGER PRIMARY KEY, session_id TEXT,
              turn_id TEXT,model TEXT,ts INT,input_tokens INT,output_tokens INT,
              reasoning_tokens INT,cache_read_tokens INT,cache_write_tokens INT,raw TEXT);
            INSERT INTO local_runtime_sessions VALUES
              ('private-session','conversation','visible',NULL,10,'private-title'),
              ('private-task','task','visible','private-session',20,'private-child'),
              ('hidden','conversation','hidden',NULL,30,'private-hidden');
        """)
        for sid in ["private-session", "private-task", "hidden"]:
            db.execute(
                "INSERT INTO local_runtime_turn_ingress VALUES (?,?,?,?,?,?,?)",
                (sid, "private-turn", "completed", START, START + 2000, "turn", "private-input"),
            )
            db.execute(
                "INSERT INTO local_runtime_token_usage VALUES (NULL,?,?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    "private-turn",
                    "minimax/MiniMax-M4",
                    START + 800,
                    10,
                    50,
                    0,
                    20,
                    5,
                    json.dumps({"totalTokens": 85, "secret": "private-key"}),
                ),
            )
    return monitor


def test_user_turn_exact_cache_accounting_and_replay(tmp_path):
    m = fixture(tmp_path / "home")
    registry = ConversationRegistry(Store(tmp_path / "store"))
    events = m.scan()
    assert len(events) == 3
    assert "private-" not in json.dumps(events)
    assert registry.ingest(events + events) == 3
    assert m.scan() == []
    (turn,) = registry.snapshot()
    assert (turn["input_tokens"], turn["output_tokens"], turn["cache_read_tokens"]) == (35, 50, 20)
    assert turn["total_tokens"] == 85
    assert turn["avg_tps"] == 25
    assert turn["calls"][0]["duration_ms"] is None
    assert turn["calls"][0]["avg_tps"] is None
    assert turn["calls"][0]["started_at"] is None
    assert turn["status"] == "completed"
    assert m.snapshot()["usage_available"]


def test_changed_counters_failed_turn_and_orphan_usage(tmp_path):
    m = fixture(tmp_path)
    with sqlite3.connect(m.database) as db:
        db.execute("UPDATE local_runtime_token_usage SET raw=?", ('{"totalTokens":111}',))
        db.execute(
            "INSERT INTO local_runtime_turn_ingress VALUES (?,?,?,?,?,?,?)",
            ("private-session", "aborted", "aborted", START + 3000, START + 4000, "turn", ""),
        )
        db.execute(
            "INSERT INTO local_runtime_token_usage VALUES (NULL,?,?,?,?,?,?,?,?,?,?)",
            ("private-session", "orphan", "secret-model", START + 1500, 0, 0, 0, 0, 0, "{}"),
        )
    registry = ConversationRegistry(Store(tmp_path / "data"))
    registry.ingest(m.scan())
    cancelled, mismatch = registry.snapshot()
    assert cancelled["status"] == "cancelled" and cancelled["total_tokens"] is None
    assert mismatch["call_count"] == 1
    assert mismatch["total_tokens"] is None and mismatch["avg_tps"] is None
    with sqlite3.connect(m.database) as db:
        db.execute("UPDATE local_runtime_token_usage SET raw=?", ('{"totalTokens":85}',))
    registry.ingest(m.scan())
    assert registry.snapshot()[1]["avg_tps"] == 25


def test_running_minimax_updates_after_commit(tmp_path):
    m = fixture(tmp_path / "client")
    with TestClient(
        create_app(tmp_path / "store", client_probe=lambda: {"minimax"}, minimax_home=m.home)
    ) as client:
        for _ in range(100):
            status = client.get("/api/agents/minimax").json()
            if status["listening"]:
                break
            time.sleep(0.02)
        assert status["read_mode"] == "history" and status["listening"]
        assert status["last_record_at"] and status["last_scan_at"]
        snapshot = client.get("/api/agents").json()
        assert "private-" not in json.dumps(snapshot)
        assert snapshot["minimax"]["listening"] and not snapshot["kimi"]["listening"]
        (session,) = snapshot["sessions"]
        assert session["agent"] == "minimax"
        all_turns = client.get("/api/agents/conversations", params={"agent": "minimax"}).json()
        assert len(all_turns["conversations"]) == 1
        assert all_turns["conversations"][0]["session_id"] == session["id"]
        params = {"agent": "minimax", "session_id": session["id"]}
        with sqlite3.connect(m.database) as db:
            db.execute(
                "INSERT INTO local_runtime_token_usage VALUES (NULL,?,?,?,?,?,?,?,?,?,?)",
                (
                    "private-session",
                    "private-turn",
                    "minimax/MiniMax-M4",
                    START + 1800,
                    10,
                    20,
                    0,
                    0,
                    0,
                    '{"totalTokens":30}',
                ),
            )
        for _ in range(150):
            page = client.get("/api/agents/conversations", params=params).json()
            if page["conversations"][0]["call_count"] == 2:
                break
            time.sleep(0.025)
        assert page["conversations"][0]["avg_tps"] == 35
        client.post("/api/agents/observation", json={"enabled": False})
        assert not client.get("/api/agents/minimax").json()["listening"]


def test_source_evidence_is_independent_of_cached_sessions():
    monitor = ScanHealth()

    def listening():
        return monitor.annotate("qoder", {"status": "watching"}, True)["listening"]

    monitor.completed([])
    assert not listening()
    monitor.completed([{"timestamp": "2026-10-10T00:00:00Z"}])
    assert listening()
    monitor.completed([])
    assert listening()
    assert not monitor.annotate("qoder", {"status": "unavailable"}, True)["listening"]
    monitor.checked -= timedelta(minutes=1)
    assert not listening()
    monitor.completed([], available=False)
    assert not listening()


def test_minimax_read_failure_and_symlinks_do_not_expose_data(tmp_path):
    m = fixture(tmp_path)
    real = m.database.rename(tmp_path / "external")
    m.database.symlink_to(real)
    assert not m.scan() and m.snapshot()["status"] == "unavailable"
    assert "external" not in repr(m.snapshot())


def test_accepted_turn_can_finish_without_counting_failed_speed(tmp_path):
    m = fixture(tmp_path / "client")
    registry = ConversationRegistry(Store(tmp_path / "store"))
    with sqlite3.connect(m.database) as db:
        db.execute("UPDATE local_runtime_turn_ingress SET status='accepted',completed_at_ms=NULL")
    registry.ingest(m.scan())
    assert registry.snapshot()[0]["status"] == "running"
    with sqlite3.connect(m.database) as db:
        db.execute(
            "UPDATE local_runtime_turn_ingress SET status='failed',completed_at_ms=?",
            (START + 2000,),
        )
    registry.ingest(m.scan())
    (turn,) = registry.snapshot()
    assert turn["status"] == "error" and turn["call_count"] == 1
    assert turn["avg_tps"] is None
