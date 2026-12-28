import json
import sqlite3

import pytest

from tokenspeed.agents import AgentRegistry
from tokenspeed.conversations import ConversationRegistry
from tokenspeed.desktop_sources import OpenCodeMonitor, ZCodeMonitor
from tokenspeed.kimi import KimiMonitor
from tokenspeed.storage import Store

T = 1793505600000
PRIVATE = "PRIVATE_BODY_OR_SECRET"


def connection(monitor):
    monitor.database.parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(monitor.database)


def opencode_db(home):
    monitor = OpenCodeMonitor(home=home, app_paths=[])
    with connection(monitor) as db:
        for table in ["session", "session_v2"]:
            db.execute(f"CREATE TABLE {table} (id TEXT, time_updated INTEGER)")
        db.execute("CREATE TABLE message (id TEXT,session_id TEXT,time_created INTEGER,data TEXT)")
        db.execute(
            "CREATE TABLE session_message (id TEXT,session_id TEXT,type TEXT,seq INTEGER,time_created INTEGER,data TEXT)"
        )
    return monitor


def add_oc(db, sid, mid, role, seq, **data):
    data.setdefault("time", {"created": T + seq * 1000})
    data["text"] = PRIVATE
    db.execute(
        "INSERT INTO session_message VALUES (?,?,?,?,?,?)",
        (mid, sid, role, seq, data["time"]["created"], json.dumps(data)),
    )


def usage():
    return {"input": 20, "output": 7, "reasoning": 3, "cache": {"read": 100, "write": 5}}


def registry(tmp_path, events):
    result = ConversationRegistry(Store(tmp_path / "store"))
    result.ingest(events)
    return result


def test_opencode_sessions_turns_calls_and_tool_clock_are_separate(tmp_path):
    monitor = opencode_db(tmp_path)
    with connection(monitor) as db:
        for sid in ["one", "two"]:
            db.execute("INSERT INTO session_v2 VALUES (?,?)", (sid, T))
            add_oc(db, sid, "user", "user", 0)
            add_oc(
                db,
                sid,
                "response",
                "assistant",
                1,
                time={"created": T + 1000, "streamed": T + 2000, "completed": T + 8000},
                tokens=usage(),
                error=None,
            )
            add_oc(db, sid, "idle", "idle", 9, outcome="succeeded")
        add_oc(db, "one", "user2", "user", 10)
        add_oc(
            db,
            "one",
            "response2",
            "assistant",
            11,
            time={"created": T + 11000, "completed": T + 12000},
            tokens=usage(),
        )
        add_oc(db, "one", "idle2", "idle", 13, outcome="succeeded")
    events = monitor.scan()
    assert monitor.scan() == []
    assert PRIVATE not in json.dumps(events)
    result = registry(tmp_path, events)
    summaries = result.snapshot()
    assert len(summaries) == 3
    assert len(result.sessions()) == 2
    assert sorted(s["call_count"] for s in summaries) == [1, 1, 1]
    assert all(s["input_tokens"] == 125 and s["output_tokens"] == 10 for s in summaries)
    calls = [c for s in summaries for c in s["calls"]]
    assert sorted(c["duration_ms"] for c in calls if c["duration_ms"] is not None) == [1000, 1000]
    assert sum(c["duration_ms"] is None for c in calls) == 1
    assert sum(s["duration_ms"] == 9000 for s in summaries) == 2
    assert result.ingest(events) == 0


def test_opencode_migrated_v1_does_not_count_twice_and_updates_in_place(tmp_path):
    monitor = opencode_db(tmp_path)
    with connection(monitor) as db:
        for table in ["session", "session_v2"]:
            db.execute(f"INSERT INTO {table} VALUES (?,?)", ("same", T))
        db.execute(
            "INSERT INTO message VALUES (?,?,?,?)",
            ("old-user", "same", T, json.dumps({"role": "user", "time": {"created": T}})),
        )
        add_oc(db, "same", "user", "user", 0)
        add_oc(db, "same", "response", "assistant", 1)
    initial = monitor.scan()
    result = registry(tmp_path, initial)
    agents = AgentRegistry(result.store)
    agents.ingest(initial)
    assert len(result.snapshot()) == 1
    assert result.snapshot()[0]["status"] == "running"
    with connection(monitor) as db:
        db.execute(
            "UPDATE session_message SET data=? WHERE id=?",
            (
                json.dumps(
                    {
                        "time": {"created": T + 1000, "streamed": T + 2000, "completed": T + 3000},
                        "tokens": usage(),
                    }
                ),
                "response",
            ),
        )
        add_oc(db, "same", "idle", "idle", 4, outcome="succeeded")
    updated = monitor.scan()
    result.ingest(updated)
    agents.ingest(updated)
    observed = agents.snapshot()["sessions"][0]["calls"]
    assert len(observed) == 1
    assert observed[0]["status"] == "success"
    assert observed[0]["output_tokens"] == 10
    summary = result.snapshot()[0]
    assert summary["status"] == "completed"
    assert summary["call_count"] == 1
    assert summary["avg_tps"] == 2.5
    assert monitor.scan() == []


def test_opencode_orphan_synthetic_and_unknown_gap_are_not_user_turns(tmp_path, monkeypatch):
    monitor = opencode_db(tmp_path)
    with connection(monitor) as db:
        db.execute("INSERT INTO session_v2 VALUES (?,?)", ("one", T))
        add_oc(db, "one", "orphan", "assistant", 0, tokens=usage())
        add_oc(db, "one", "synthetic", "synthetic", 1)
        add_oc(db, "one", "response", "assistant", 2, tokens=usage())
    assert monitor.scan() == []
    with connection(monitor) as db:
        add_oc(db, "one", "user", "user", 3)
        add_oc(db, "one", "large-user", "user", 4, content="x" * 1000)
        add_oc(db, "one", "response2", "assistant", 5, tokens=usage())
    monkeypatch.setattr("tokenspeed.desktop_sources.MAX_JSON", 500)
    events = monitor.scan()
    result = registry(tmp_path, events).snapshot()
    assert len(result) == 2
    assert sorted(s["call_count"] for s in result) == [0, 1]


def test_opencode_v1_uses_parent_id_not_adjacent_user(tmp_path):
    monitor = opencode_db(tmp_path)
    with connection(monitor) as db:
        db.execute("INSERT INTO session VALUES (?,?)", ("one", T))
        for mid, role, parent in [
            ("u1", "user", None),
            ("u2", "user", None),
            ("a1", "assistant", "u1"),
            ("orphan", "assistant", "missing"),
        ]:
            db.execute(
                "INSERT INTO message VALUES (?,?,?,?)",
                (
                    mid,
                    "one",
                    T,
                    json.dumps(
                        {
                            "role": role,
                            "parentID": parent,
                            "tokens": usage(),
                            "time": {"created": T, "completed": T + 2000},
                        }
                    ),
                ),
            )
    result = registry(tmp_path, monitor.scan()).snapshot()
    assert len(result) == 2
    assert sorted(s["call_count"] for s in result) == [0, 1]
    assert all(s["duration_ms"] is None for s in result)


def zcode_db(home):
    monitor = ZCodeMonitor(home=home, app_paths=[])
    with connection(monitor) as db:
        db.execute("CREATE TABLE session(id TEXT,time_updated INTEGER)")
        db.execute(
            "CREATE TABLE turn_usage(session_id TEXT,turn_id TEXT,status TEXT,started_at INTEGER,completed_at INTEGER,model_request_count INTEGER)"
        )
        db.execute(
            "CREATE TABLE model_usage(id TEXT,session_id TEXT,turn_id TEXT,status TEXT,model_id TEXT,started_at INTEGER,completed_at INTEGER,duration_ms INTEGER,input_tokens INTEGER,output_tokens INTEGER,reasoning_tokens INTEGER,cache_read_input_tokens INTEGER,cache_creation_input_tokens INTEGER,raw_usage_json TEXT,provider_total_tokens INTEGER)"
        )
    return monitor


def test_zcode_error_defaults_are_unknown_and_retries_count_once(tmp_path):
    monitor = zcode_db(tmp_path)
    with connection(monitor) as db:
        db.execute("INSERT INTO session VALUES (?,?)", ("s", T))
        for tid in ["t1", "t2"]:
            db.execute(
                "INSERT INTO turn_usage VALUES (?,?,?,?,?,?)",
                (
                    "s",
                    tid,
                    "error" if tid == "t1" else "completed",
                    T,
                    T + 5000,
                    2 if tid == "t1" else 1,
                ),
            )
        for mid, tid, known in [("a1", "t1", False), ("a2", "t1", True), ("a3", "t2", True)]:
            db.execute(
                "INSERT INTO model_usage VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    mid,
                    "s",
                    tid,
                    "completed" if known else "error",
                    "glm",
                    T,
                    T + 2000,
                    2000,
                    100 if known else 0,
                    10 if known else 0,
                    3 if known else 0,
                    50 if known else 0,
                    0,
                    '{"inputTokens":100,"outputTokens":10}' if known else None,
                    110 if known else None,
                ),
            )
    events = monitor.scan()
    assert monitor.scan() == []
    result = registry(tmp_path, events).snapshot()
    assert len(result) == 2
    error = next(s for s in result if s["status"] == "error")
    assert error["call_count"] == 2 and not error["usage_complete"]
    assert error["avg_tps"] is None
    failed = next(c for c in error["calls"] if c["status"] == "error")
    assert failed["input_tokens"] is None and failed["output_tokens"] is None
    good = next(s for s in result if s["status"] == "completed")
    assert good["duration_ms"] == 5000 and good["avg_tps"] == 2


def kimi_db(home):
    monitor = KimiMonitor(home=home, app_paths=[])
    with connection(monitor) as db:
        db.execute(
            "CREATE TABLE conversations(agent_id TEXT,conversation_key TEXT,kernel_records_path TEXT,updated_at_ms INTEGER)"
        )
    return monitor


def wire(monitor, key, records):
    path = monitor.home / "Library/Application Support/kimi-desktop/records" / key / "wire.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(
            json.dumps(r) + "\n"
            for r in [{"type": "metadata", "protocol_version": "1.4"}, *records]
        )
    )
    with connection(monitor) as db:
        db.execute("INSERT INTO conversations VALUES (?,?,?,?)", ("main", key, str(path), T))
    return path


def prompt(**changes):
    return {
        "type": "turn.prompt",
        "time": T,
        "origin": {"kind": "user"},
        "input": PRIVATE,
        **changes,
    }


def test_kimi_distinguishes_inputs_and_sessions_without_inventing_usage(tmp_path):
    monitor = kimi_db(tmp_path)
    p = wire(
        monitor,
        "one",
        [
            prompt(),
            prompt(type="turn.steer"),
            prompt(origin={"kind": "cron_job"}),
            {"type": "usage.record", "time": T, "usage": {"input": 100}},
            prompt(origin={"kind": "skill_activation", "trigger": "user-slash"}),
        ],
    )
    wire(monitor, "two", [prompt()])
    events = monitor.scan()
    assert len(events) == 4
    assert monitor.scan() == []
    assert PRIVATE not in json.dumps(events)
    result = registry(tmp_path, events)
    assert len(result.sessions()) == 2
    assert len(result.snapshot()) == 4
    assert all(
        s["duration_ms"] is None and s["total_tokens"] is None and s["call_count"] == 0
        for s in result.snapshot()
    )
    with p.open("a") as stream:
        stream.write(json.dumps(prompt(time=T + 1000))[:-1])
    assert monitor.scan() == []
    with p.open("a") as stream:
        stream.write("}\n")
    assert len(monitor.scan()) == 1
    # A process restart replays the same identities, including same-ms inputs.
    restarted = KimiMonitor(home=tmp_path, app_paths=[])
    result.ingest(restarted.scan())
    assert len(result.snapshot()) == 5


def test_kimi_cloud_only_waits_and_external_paths_are_not_read(tmp_path):
    monitor = kimi_db(tmp_path)
    assert monitor.scan() == []
    assert monitor.snapshot()["status"] == "waiting"
    assert "云端" in monitor.snapshot()["message"]
    outside = tmp_path / "other/wire.jsonl"
    outside.parent.mkdir()
    outside.write_text(json.dumps(prompt()) + "\n")
    with connection(monitor) as db:
        db.execute("INSERT INTO conversations VALUES (?,?,?,?)", ("main", "one", str(outside), T))
    assert monitor.scan() == []
    assert monitor.snapshot()["status"] == "unavailable"


@pytest.mark.parametrize("factory", [opencode_db, zcode_db, kimi_db])
def test_databases_are_readonly_and_symlinks_are_rejected(tmp_path, factory):
    monitor = factory(tmp_path)
    original = monitor.database.read_bytes()
    monitor.scan()
    assert monitor.database.read_bytes() == original
    moved = monitor.database.with_suffix(".backup")
    monitor.database.rename(moved)
    monitor.database.symlink_to(moved)
    monitor.settled = False
    assert monitor.scan() == []
    assert monitor.snapshot()["status"] == "unavailable"


@pytest.mark.parametrize("cls", [OpenCodeMonitor, ZCodeMonitor, KimiMonitor])
def test_disabled_adapters_never_read_personal_files(tmp_path, cls):
    monitor = cls(home=tmp_path, app_paths=[], enabled=False)
    assert monitor.scan() == []
    assert monitor.snapshot()["status"] == "unavailable"


def test_opencode_latest_turns_are_not_starved_by_bounded_history(tmp_path, monkeypatch):
    monitor = opencode_db(tmp_path)
    with connection(monitor) as db:
        db.execute("INSERT INTO session_v2 VALUES (?,?)", ("one", T))
        for n in range(6):
            add_oc(db, "one", f"u{n}", "user", n * 3)
            add_oc(
                db,
                "one",
                f"a{n}",
                "assistant",
                n * 3 + 1,
                tokens=usage(),
                time={
                    "created": T + (n * 3 + 1) * 1000,
                    "streamed": T + (n * 3 + 2) * 1000,
                    "completed": T + (n * 3 + 2) * 1000,
                },
            )
            add_oc(db, "one", f"i{n}", "idle", n * 3 + 2, outcome="succeeded")
    monkeypatch.setattr("tokenspeed.desktop_sources.MAX_ROWS", 4)
    result = registry(tmp_path, monitor.scan()).snapshot()
    assert len(result) == 1
    assert result[0]["root_turn_id"] == monitor.base("one", "u5")["turn_id"]
    assert result[0]["call_count"] == 1
    assert result[0]["usage_complete"]


def test_native_history_is_saved_once_per_session_and_keeps_newest_calls(tmp_path, monkeypatch):
    monitor = OpenCodeMonitor(home=tmp_path, app_paths=[])
    store = Store(tmp_path / "store")
    agents = AgentRegistry(store)
    writes = []
    original = store.put

    def put(kind, record):
        if kind == "agent":
            writes.append(record["id"])
        return original(kind, record)

    monkeypatch.setattr(store, "put", put)
    events = [
        dict(
            monitor.base("s", "turn"),
            id=f"call-{i:04}",
            kind="request",
            timestamp="2026-11-01T00:00:00+00:00",
            end_time=f"2026-11-01T00:{i // 60:02}:{i % 60:02}+00:00",
            status="success",
            output_tokens=i,
        )
        for i in range(1010)
    ]
    agents.ingest(events)
    assert len(writes) == 1
    calls = agents.snapshot()["sessions"][0]["calls"]
    assert len(calls) == 1000
    assert {c["id"] for c in calls} == {e["id"] for e in events[10:]}
    agents.ingest(list(reversed(events)))
    assert len(writes) == 2
    calls = agents.snapshot()["sessions"][0]["calls"]
    assert {c["id"] for c in calls} == {e["id"] for e in events[10:]}


def test_kimi_joins_steps_across_polls_without_counting_usage_copies(tmp_path):
    m = kimi_db(tmp_path)
    path = wire(
        m,
        "one",
        [
            prompt(),
            {
                "type": "context.append_loop_event",
                "time": T + 1,
                "event": {"type": "step.begin", "turnId": "0", "step": 1},
            },
            {
                "type": "llm.request",
                "kind": "loop",
                "turnStep": "0.1",
                "time": T + 10,
                "model": "test-m",
            },
        ],
    )
    events = m.scan()
    usage = {"inputOther": 8267, "inputCacheRead": 12800, "inputCacheCreation": 0, "output": 66}
    end = {
        "type": "context.append_loop_event",
        "time": T + 1010,
        "event": {
            "type": "step.end",
            "turnId": "0",
            "step": 1,
            "finishReason": "end_turn",
            "llmFirstTokenLatencyMs": 500,
            "usage": usage,
        },
    }
    with path.open("a") as stream:
        stream.write(json.dumps(dict(end, event=dict(end["event"], turnId="wrong"))) + "\n")
        stream.write(json.dumps(end)[:-1])
    assert m.scan() == []
    with path.open("a") as stream:
        stream.write("}\n" + json.dumps(end) + "\n")
        stream.write(json.dumps({"type": "usage.record", "usage": usage}) + "\n")
        stream.write(json.dumps(prompt(time=T + 4000)) + "\n" + json.dumps(end) + "\n")
    events.extend(m.scan())
    assert m.scan() == []
    assert PRIVATE not in json.dumps(events)
    result = registry(tmp_path, events)
    result.ingest(KimiMonitor(home=tmp_path, app_paths=[]).scan())
    empty, measured = result.snapshot()
    assert empty["total_tokens"] is None
    assert measured["total_tokens"] == 21133 and measured["call_count"] == 1
    assert measured["cache_read_tokens"] == 12800 and measured["output_tokens"] == 66
    assert measured["avg_tps"] == 66 and measured["duration_scope"] == "observed_calls"
    assert measured["calls"][0]["ttft_ms"] == 500


def test_zcode_replay_reclassifies_title_in_both_registries(tmp_path):
    m = zcode_db(tmp_path)
    with connection(m) as db:
        db.execute("INSERT INTO session VALUES ('s',?)", (T,))
        db.execute("INSERT INTO turn_usage VALUES ('s','t','completed',?,?,1)", (T, T + 5000))
        for name, inp, out in (("main", 20502, 38), ("title", 236, 11)):
            db.execute(
                "INSERT INTO model_usage VALUES (?,'s','t','completed','glm',?,?,2000,?,?,0,0,0,?,?)",
                (
                    name,
                    T,
                    T + 2000,
                    inp,
                    out,
                    json.dumps(dict(inputTokens=inp, outputTokens=out)),
                    inp + out,
                ),
            )
    store = Store(tmp_path / "data")
    try:
        reg = ConversationRegistry(store)
        agents = AgentRegistry(store)
        old = m.scan()
        reg.ingest(old)
        agents.ingest(old)
        assert reg.snapshot()[0]["call_count"] == 2
        with connection(m) as db:
            db.execute("ALTER TABLE model_usage ADD COLUMN query_source TEXT")
            db.execute("UPDATE model_usage SET query_source='session_title' WHERE id='title'")
        updated = m.scan()
        agents.ingest(updated)
        reg.ingest(updated)
        for view in (reg, ConversationRegistry(store)):
            (turn,) = view.snapshot()
            assert turn["call_count"] == 1 and turn["usage_complete"]
            assert turn["total_tokens"] == 20540 and turn["avg_tps"] == 7.6
        assert agents.snapshot()["sessions"][0]["request_count"] == 1
        assert len(store.list("conversation_call")) == 2
    finally:
        store.close()
