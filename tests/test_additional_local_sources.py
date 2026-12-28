import json
import sqlite3
from threading import Event

import pytest
import zstandard
from fastapi.testclient import TestClient

from tokenspeed.agents import AgentRegistry
from tokenspeed.app import create_app
from tokenspeed.client_processes import client_for_executable
from tokenspeed.conversations import ConversationRegistry
from tokenspeed.desktop_sources import AntigravityMonitor
from tokenspeed.file_sources import (
    ClaudeMonitor,
    DeepSeekMonitor,
    KimiCodeMonitor,
    LMStudioMonitor,
)
from tokenspeed.storage import Store

TIME = "2026-10-12T08:00:00Z"
MS = 1793505600000
PRIVATE = "DO_NOT_SAVE_THIS_CONTENT"


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, list):
        path.write_text("".join(json.dumps(item) + "\n" for item in data))
    else:
        path.write_text(json.dumps(data))


@pytest.mark.parametrize(
    "exe,agent",
    [
        ("OpenCode 2", "opencode"),
        ("Claude", "claude"),
        ("LM Studio", "lmstudio"),
        ("Antigravity", "antigravity"),
        ("DeepSeek Harness", "deepseek"),
        ("Kimi", "kimi"),
    ],
)
def test_executable_names(exe, agent):
    assert client_for_executable("/test/" + exe) == agent
    assert client_for_executable("/test/" + exe + " Helper") is None


@pytest.mark.parametrize(
    "exe", ["kimi", "kimi-code", "Trae CN", "Trae CN.app/Contents/MacOS/Electron"]
)
def test_unverified_sources_are_not_watched(exe):
    assert client_for_executable("/test/" + exe) is None


def test_slow_start_reports_progress_instead_of_empty_history(tmp_path, monkeypatch):
    started, release = Event(), Event()

    def slow_init(store):
        started.set()
        assert release.wait(10)
        return ConversationRegistry(store)

    monkeypatch.setattr("tokenspeed.app.default_data_dir", lambda: tmp_path)
    monkeypatch.setattr("tokenspeed.app.ConversationRegistry", slow_init)
    with TestClient(create_app(client_probe=set)) as client:
        try:
            assert started.wait(2)
            response = client.get("/api/agents?compact=true&progress=true")
            assert response.status_code == 202
            assert response.json()["loading_history"] is True
            assert client.get("/api/agents/claude").status_code == 200
        finally:
            release.set()
        assert client.get("/api/agents?compact=true").status_code == 200
        assert (
            not client.get("/api/agents?progress=true&compact=true").json().get("loading_history")
        )


def test_retired_source_history_is_not_indexed_or_deleted(tmp_path):
    store = Store(tmp_path)
    row = {"id": "old", "agent": "retired", "source": "retired_local", "session_id": "s"}
    for kind in ("conversation_boundary", "conversation_call"):
        store.put(kind, row)
    registry = ConversationRegistry(store)
    assert not registry.calls and not registry.boundaries
    assert registry.snapshot() == []
    for kind in ("conversation_boundary", "conversation_call"):
        assert store.get(kind, "old") == row
    store.close()


def test_retired_local_sessions_are_hidden_without_affecting_telemetry(tmp_path):
    store = Store(tmp_path)
    registry = AgentRegistry(store)
    local_id = "retired:local:s"
    registry.ingest(
        [
            {
                "id": "a",
                "kind": "session",
                "agent": "retired",
                "source": "retired_local",
                "session_id": local_id,
            },
            {
                "id": "b",
                "kind": "session",
                "agent": "retired",
                "source": "otel",
                "session_id": "remote",
            },
        ]
    )
    restored = AgentRegistry(store)
    for data in (restored.overview(), restored.snapshot()):
        assert [session["id"] for session in data["sessions"]] == ["remote"]
    assert not restored.snapshot(local_id)["sessions"]
    assert store.get("agent", local_id) is not None
    store.close()


def claude_user(uid="u", **extra):
    return {
        "type": "user",
        "sessionId": "abc",
        "uuid": uid,
        "timestamp": TIME,
        "message": {"role": "user", "content": PRIVATE},
        **extra,
    }


def test_explicit_history_import_while_closed_and_pause(tmp_path):
    path = tmp_path / ".claude/projects/work/abc.jsonl"
    write(path, [claude_user(), claude_user("context", isMeta=True)])
    write(path.with_name("abc.checkpoints.jsonl"), [claude_user(sessionId="abc.checkpoints")])
    with TestClient(create_app(tmp_path / "db", claude_home=tmp_path, client_probe=set)) as client:
        endpoint = "/api/agents/claude/history"
        assert not client.get("/api/agents?compact=true").json()["sessions"]
        assert client.post(endpoint).json()["records"] == 1
        assert client.post(endpoint).json()["records"] == 0
        data = client.get("/api/agents?compact=true").json()
        assert len(data["sessions"]) == len(data["conversations"]) == 1
        assert data["claude"]["status"] == "stopped"
        assert data["claude"]["listening"] is False
        assert data["conversations"][0]["call_count"] == 0
        assert PRIVATE not in json.dumps(data)
        client.post("/api/agents/observation", json={"enabled": False})
        assert client.post(endpoint).status_code == 409
        assert client.post("/api/agents/unknown/history").status_code == 422


def test_changed_file_dedup_symlinks_and_retry(tmp_path):
    monitor = ClaudeMonitor(home=tmp_path, app_paths=[])
    path = monitor.database / "work/abc.jsonl"
    write(path, [claude_user()])
    (monitor.database / "link").symlink_to(path.parent, target_is_directory=True)
    path.write_text(path.read_text() + "{")
    assert not monitor.scan()
    assert monitor.snapshot()["status"] == "unavailable"
    write(path, [claude_user()])
    assert len(monitor.scan()) == 1
    assert not monitor.scan()
    write(path, [claude_user(), claude_user("second")])
    assert len(monitor.scan()) == 1
    path.rename(tmp_path / "copy")
    path.symlink_to(tmp_path / "copy")
    assert not ClaudeMonitor(home=tmp_path, app_paths=[]).scan()


def test_claude_chain_usage_is_scoped_and_deduplicated(tmp_path):
    claude = ClaudeMonitor(home=tmp_path, app_paths=[])
    base = {"timestamp": TIME, "sessionId": "s"}
    reply = dict(
        base,
        uuid="a",
        parentUuid="u",
        type="assistant",
        message={
            "id": "m",
            "role": "assistant",
            "model": "claude-test",
            "content": PRIVATE,
            "usage": {
                "input_tokens": 2,
                "cache_read_input_tokens": 6,
                "cache_creation_input_tokens": 4,
                "output_tokens": 9,
            },
        },
    )
    write(
        claude.database / "work/s.jsonl",
        [
            dict(base, uuid="u", type="user", message={"role": "user", "content": PRIVATE}),
            reply,
            dict(reply, uuid="b", parentUuid="a"),
            dict(
                base,
                uuid="t",
                type="user",
                parentUuid="b",
                message={"role": "user", "content": [{"type": "tool_result"}]},
            ),
            dict(reply, uuid="c", isSidechain=True),
            dict(
                reply, uuid="d", parentUuid="missing", message={**reply["message"], "id": "other"}
            ),
        ],
    )
    events = claude.scan()
    assert len(events) == 2 and PRIVATE not in json.dumps(events)
    store = Store(tmp_path / "db")
    registry = ConversationRegistry(store)
    assert registry.ingest(events) == 2
    assert registry.ingest(events) == 0
    (turn,) = registry.snapshot()
    assert turn["agent"] == "claude"
    assert turn["total_tokens"] == 21
    assert turn["avg_tps"] is None
    store.close()


def test_lmstudio_uses_selected_generation_duration_without_claiming_turn_clock(tmp_path):
    m = LMStudioMonitor(home=tmp_path, app_paths=[])
    gen = {
        "genInfo": {
            "identifier": "model",
            "stats": {
                "promptTokensCount": 100,
                "predictedTokensCount": 20,
                "totalTokensCount": 120,
                "totalTimeSec": 2,
                "tokensPerSecond": 500,
            },
        }
    }
    write(
        m.database / "test.conversation.json",
        {
            "userLastMessagedAt": MS,
            "assistantLastMessagedAt": MS + 10000,
            "name": PRIVATE,
            "messages": [
                {"versions": [{"role": "user", "content": PRIVATE}], "currentlySelected": 0},
                {
                    "versions": [
                        {"role": "assistant", "steps": []},
                        {"role": "assistant", "steps": [gen]},
                    ],
                    "currentlySelected": 1,
                },
            ],
        },
    )
    store = Store(tmp_path / "db")
    registry = ConversationRegistry(store)
    registry.ingest(m.scan())
    (turn,) = registry.snapshot()
    assert turn["avg_tps"] == 10
    assert turn["duration_scope"] == "observed_calls"
    assert turn["calls"][0]["started_at"] is None
    assert PRIVATE not in json.dumps(turn)
    store.close()


def test_kimi_code_main_user_prompts_and_deepseek_metadata(tmp_path):
    kimi = KimiCodeMonitor(home=tmp_path, app_paths=[])
    prompt = {"type": "turn.prompt", "time": MS, "origin": {"kind": "user"}, "input": PRIVATE}
    for name in ["main", "subagent"]:
        write(
            kimi.database / f"workspace/s/agents/{name}/wire.jsonl",
            [prompt, prompt, dict(prompt, origin={"kind": "automation"})],
        )
    events = kimi.scan()
    assert len({x["turn_id"] for x in events}) == 2
    deep = DeepSeekMonitor(home=tmp_path, app_paths=[])
    write(
        deep.database / "session-1.json",
        {
            "record": {
                "identity": {"isSeeded": False},
                "rows": {
                    "sessionListMetadata": {"val": {"lastPromptAt": MS, "blank": False}},
                    "turnBoundary": {"val": {"lastTurn": 3}},
                    "tokenUsage": {"val": {"totals": {"outputTokens": 12455}}},
                    "turnOutline": {"val": {"prompt": PRIVATE}},
                },
            }
        },
    )
    (event,) = deep.scan()
    assert event["kind"] == "conversation_boundary" and "output_tokens" not in event
    assert PRIVATE not in json.dumps(events + [event])


def test_antigravity_only_root(tmp_path):
    ag = AntigravityMonitor(home=tmp_path, app_paths=[])
    ag.database.parent.mkdir(parents=True)
    with sqlite3.connect(ag.database) as db:
        db.execute(
            "create table conversation_summaries(conversation_id,last_user_input_step_index,last_user_input_time,nesting_depth,parent_conversation_id,title)"
        )
        db.executemany(
            "insert into conversation_summaries values(?,?,?,?,?,?)",
            [
                ("a", 0, TIME, 0, "", PRIVATE),
                ("b", 2, TIME, 1, "a", PRIVATE),
                ("c", -1, TIME, 0, "", PRIVATE),
            ],
        )
    (event,) = ag.scan()
    assert PRIVATE not in json.dumps(event)


def test_failed_batch_does_not_poison_in_memory_dedup(tmp_path, monkeypatch):
    store = Store(tmp_path / "store")
    registry = ConversationRegistry(store)
    monitor = ClaudeMonitor(home=tmp_path, app_paths=[])
    write(monitor.database / "x/abc.jsonl", [claude_user()])
    events = monitor.scan()
    with monkeypatch.context() as patch:

        def fail(_):
            raise sqlite3.OperationalError()

        patch.setattr(store, "put_many", fail)
        with pytest.raises(sqlite3.OperationalError):
            registry.ingest(events)
    assert registry.snapshot() == []
    assert registry.ingest(events) == 1
    store.close()


def test_antigravity_step_zero_late_transcript_and_duplicate_records(tmp_path):
    m = AntigravityMonitor(home=tmp_path, app_paths=[])
    m.database.parent.mkdir(parents=True)
    with sqlite3.connect(m.database) as db:
        db.execute(
            "CREATE TABLE conversation_summaries(conversation_id,last_user_input_step_index,last_user_input_time,nesting_depth,parent_conversation_id)"
        )
        db.executemany(
            "INSERT INTO conversation_summaries VALUES (?,-1,?,?,?)",
            [("main", TIME, 0, ""), ("child", TIME, 1, "main")],
        )
    assert m.scan() == []
    user = {
        "step_index": 0,
        "type": "USER_INPUT",
        "source": "USER_EXPLICIT",
        "created_at": TIME,
        "content": PRIVATE,
    }
    result = dict(
        step_index=1,
        type="PLANNER_RESPONSE",
        source="MODEL",
        status="DONE",
        created_at=TIME,
        input_tokens=300,
        cache_read_tokens=700,
        output_tokens=10,
        model="gemini-test",
    )
    for session in ("main", "child"):
        write(
            m.database.parent / "brain" / session / ".system_generated/logs/transcript.jsonl",
            [user, result, result, dict(user, step_index=2), dict(result, step_index=3)],
        )
    events = m.scan()
    assert m.scan() == []
    assert len([x for x in events if x["kind"] == "request"]) == 2
    assert len({x["session_id"] for x in events}) == 1
    assert len({x["turn_id"] for x in events}) == 2
    assert all(x.get("input_tokens", 1000) == 1000 for x in events)
    assert PRIVATE not in json.dumps(events)


def test_deepseek_uses_completed_v4_steps_not_session_or_title_totals(tmp_path):
    m = DeepSeekMonitor(home=tmp_path, app_paths=[])
    path = tmp_path / ".dsh/sessions/p/session-a/session.v4.jsonl.zstd"
    path.parent.mkdir(parents=True)
    head = dict(type="session", version=4, id="session-a", isSeeded=False, delegationDepth=0)

    def line(kind, at, **data):
        return dict(type=kind, time=MS + at, data=data)

    def write_stream(records):
        path.write_bytes(
            zstandard.ZstdCompressor().compress(
                b"".join(json.dumps(x).encode() + b"\n" for x in records)
            )
        )

    usage = dict(
        inputTokens=100, outputTokens=2, cacheReadTokens=200, cacheWriteTokens=0, totalTokens=302
    )
    rows = [
        head,
        line("turn/start", 0, turn=1),
        line("step/start", 10, turn=1, step=1),
        line("user/message", 15, source={"kind": "user"}, content=PRIVATE),
        line("request/context", 16, model="deepseek-flash"),
        line("session/title", 20, usage=usage),
        line(
            "assistant/message",
            674,
            turn=1,
            step=1,
            usage=usage,
            stream=[{"type": "text-chunks", "time0": MS + 658, "texts": [PRIVATE]}],
        ),
        line("assistant/message", 675, turn=9, step=1, usage=usage),
    ]
    write_stream(rows)
    assert m.scan() == []
    rows.append(line("turn/end", 724, turn=1, reason={"kind": "completed"}))
    write_stream(rows)
    events = m.scan()
    assert m.scan() == [] and PRIVATE not in json.dumps(events)
    store = Store(tmp_path / "data")
    try:
        registry = ConversationRegistry(store)
        registry.ingest(events)
        (turn,) = registry.snapshot()
        assert turn["total_tokens"] == 302 and turn["duration_ms"] == 724
        (call,) = turn["calls"]
        assert call["ttft_ms"] == 648 and call["duration_ms"] == 664
    finally:
        store.close()
    write_stream([dict(head, delegationDepth=1), *rows[1:]])
    assert DeepSeekMonitor(home=tmp_path, app_paths=[]).scan() == []
