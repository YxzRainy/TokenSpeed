import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tokenspeed import codex_conversations as module
from tokenspeed.codex_conversations import CodexConversationMonitor
from tokenspeed.conversations import ConversationRegistry
from tokenspeed.storage import Store

ROOT = "01900001-0000-7000-8000-000000000001"
CHILD = "01900002-0000-7000-8000-000000000002"
OTHER = "01900003-0000-7000-8000-000000000003"
TURN = "01900004-0000-7000-8000-000000000004"
CHILD_TURN = "01900005-0000-7000-8000-000000000005"
NEXT_TURN = "01900006-0000-7000-8000-000000000006"
START = "2026-11-01T05:43:26.486Z"
END = "2026-11-01T05:54:07.750Z"
PRIVATE = "PRIVATE_PROMPT_BODY_API_KEY_CONFIG"


def test_session_titles_use_only_matching_index_names(tmp_path, monkeypatch):
    monitor = CodexConversationMonitor(tmp_path)
    path = tmp_path / ".codex/session_index.jsonl"
    path.parent.mkdir()
    assert monitor.session_titles({ROOT}) == {}
    rows = [
        {"id": ROOT, "thread_name": "旧名称"},
        {"id": OTHER, "thread_name": PRIVATE},
        {"id": ROOT, "thread_name": " 更新\n界面 ", "prompt": PRIVATE},
        {"id": [], "thread_name": PRIVATE},
        {"id": CHILD, "thread_name": "\ud800"},
    ]
    path.write_text("\n".join(map(json.dumps, rows)) + '\n{"id":')
    assert monitor.session_titles({ROOT, CHILD}) == {ROOT: "更新 界面"}
    assert CodexConversationMonitor(tmp_path, enabled=False).session_titles({ROOT}) == {}
    monkeypatch.setattr(module, "MAX_CATALOG_BYTES", 180)
    assert monitor.session_titles({ROOT}) == {}
    with path.open("a") as stream:
        stream.write("\n" + json.dumps({"id": ROOT, "thread_name": "新名称"}))
    assert monitor.session_titles({ROOT}) == {ROOT: "新名称"}
    path.rename(path.with_suffix(".bak"))
    path.symlink_to(path.with_suffix(".bak"))
    assert monitor.session_titles({ROOT}) == {}


def line(kind, payload, timestamp=START):
    return json.dumps({"type": kind, "timestamp": timestamp, "payload": payload}).encode() + b"\n"


def metadata(thread=ROOT, session=ROOT, parent=None, **changes):
    payload = {
        "id": thread,
        "session_id": session,
        "timestamp": "2026-10-29T17:47:27.029Z",
        "cli_version": "0.114.0",
        "source": "vscode",
        "base_instructions": PRIVATE,
        "cwd": PRIVATE,
    }
    if parent:
        payload.update(
            parent_thread_id=parent,
            forked_from_id=parent,
            source={"subagent": {"thread_spawn": {"parent_thread_id": parent}}},
        )
    payload.update(changes)
    return line("session_meta", payload)


def context(turn=TURN, root_turn=TURN, effort=None):
    return line(
        "turn_context",
        {
            "turn_id": turn,
            "root_turn_id": root_turn,
            "model": "gpt-6.1-sol",
            "effort": effort,
            "cwd": PRIVATE,
            "summary": PRIVATE,
            "config": PRIVATE,
        },
    )


def boundary(event="task_started", turn=TURN, root_turn=TURN, timestamp=START):
    return line(
        "event_msg",
        {"type": event, "turn_id": turn, "root_turn_id": root_turn, "last_agent_message": PRIVATE},
        timestamp,
    )


def usage(
    response="resp_1",
    thread=ROOT,
    session=ROOT,
    turn=TURN,
    root_turn=TURN,
    counts=None,
    timestamp=END,
    **changes,
):
    payload = {
        "thread_id": thread,
        "session_id": session,
        "turn_id": turn,
        "root_turn_id": root_turn,
        "response_id": response,
        "usage": counts
        if counts is not None
        else {
            "input_tokens": 400,
            "cached_input_tokens": 300,
            "output_tokens": 120,
            "reasoning_output_tokens": 20,
            "total_tokens": 520,
            "body": PRIVATE,
        },
        "turn_token_usage": {"input_tokens": 40000, "output_tokens": 12000},
        "thread_token_usage": {"input_tokens": 400000, "output_tokens": 120000},
        "body": PRIVATE,
    }
    payload.update(changes)
    return line("token_usage_record", payload, timestamp)


def logfile(home: Path, thread=ROOT, date="2026/11/01"):
    path = home / ".codex/sessions" / date / f"rollout-2026-11-01T13-43-42-{thread}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def append(path, *records):
    with path.open("ab") as stream:
        stream.write(b"".join(records))


def test_native_boundaries_and_each_response_have_separate_evidence(tmp_path):
    path = logfile(tmp_path)
    path.write_bytes(
        metadata() + boundary() + context() + usage() + boundary("task_complete", timestamp=END)
    )
    monitor = CodexConversationMonitor(tmp_path)
    events = monitor.scan()
    assert [e["kind"] for e in events] == [
        "conversation_boundary",
        "response_usage",
        "conversation_boundary",
        "conversation_coverage",
    ]
    started, response, completed, coverage = events
    assert coverage["history_complete"] is True
    assert started["event"] == "started"
    assert completed["event"] == "completed"
    assert started["timestamp"] == "2026-11-01T05:43:26.486000+00:00"
    assert completed["timestamp"] == "2026-11-01T05:54:07.750000+00:00"
    assert started["is_root"] and not started["is_subagent"]
    assert response["input_tokens"] == 400
    assert response["output_tokens"] == 120
    assert response["cache_read_tokens"] == 300
    assert response["reasoning_tokens"] == 20
    assert response["total_tokens"] == 520
    assert response["token_source"] == "usage"
    assert response["timestamp"] == completed["timestamp"]
    assert response["duration_ms"] is None and response["avg_tps"] is None
    assert len({e["conversation_id"] for e in events}) == 1
    assert all(e["agent"] == "codex" and e["source"] == "codex_local" for e in events)
    assert monitor.scan() == []


def test_allowlist_excludes_private_text_and_cumulative_snapshots(tmp_path):
    path = logfile(tmp_path)
    path.write_bytes(
        metadata()
        + context()
        + boundary()
        + usage()
        + line(
            "event_msg",
            {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 999999999}}},
        )
        + line("response_item", {"type": "message", "text": PRIVATE})
    )
    monitor = CodexConversationMonitor(tmp_path)
    events = monitor.scan()
    assert PRIVATE not in json.dumps(events)
    assert PRIVATE not in repr(monitor.__dict__)
    assert len(events) == 2
    assert events[-1]["total_tokens"] == 520
    assert "turn_token_usage" not in json.dumps(events)


def test_response_ids_deduplicate_per_thread_and_survive_rotation(tmp_path):
    path = logfile(tmp_path)
    path.write_bytes(metadata() + usage() + usage())
    monitor = CodexConversationMonitor(tmp_path)
    assert len(monitor.scan()) == 1
    replacement = path.with_suffix(".old")
    path.rename(replacement)
    path.write_bytes(metadata() + usage() + usage(response="resp_2"))
    events = monitor.scan()
    assert len(events) == 1 and events[0]["response_id"] == "resp_2"
    assert monitor.scan() == []


def test_multiple_turns_and_sessions_keep_distinct_conversations(tmp_path):
    first = logfile(tmp_path)
    first.write_bytes(
        metadata() + usage() + usage(response="resp_2", turn=NEXT_TURN, root_turn=NEXT_TURN)
    )
    other = logfile(tmp_path, OTHER)
    other.write_bytes(metadata(OTHER, OTHER) + usage(thread=OTHER, session=OTHER))
    events = CodexConversationMonitor(tmp_path).scan()
    assert len(events) == 3
    assert len({e["conversation_id"] for e in events}) == 3
    assert len({e["id"] for e in events}) == 3
    assert {e["session_id"] for e in events} == {ROOT, OTHER}


def test_subagent_usage_joins_root_turn_without_inherited_parent_boundaries(tmp_path):
    root = logfile(tmp_path)
    root.write_bytes(
        metadata() + boundary() + context() + usage() + boundary("task_complete", timestamp=END)
    )
    child = logfile(tmp_path, CHILD)
    child.write_bytes(
        metadata(CHILD, ROOT, ROOT)
        + metadata()  # Fork history includes a second, inherited parent header.
        + boundary()
        + context()
        + usage()
        + boundary("task_complete", timestamp=END)
        + boundary(turn=CHILD_TURN)
        + context(CHILD_TURN)
        + usage(thread=CHILD, turn=CHILD_TURN)
        + boundary("task_complete", CHILD_TURN, timestamp=END)
    )
    events = CodexConversationMonitor(tmp_path).scan()
    responses = [e for e in events if e["kind"] == "response_usage"]
    roots = [e for e in events if e["kind"] == "conversation_boundary" and e["is_root"]]
    assert len(responses) == 2 and len(roots) == 2
    assert len({e["conversation_id"] for e in events}) == 1
    assert {e["session_id"] for e in responses} == {ROOT}
    assert {e["thread_id"] for e in responses} == {ROOT, CHILD}
    assert len({e["id"] for e in responses}) == 2  # Same response name, different threads.
    assert next(e for e in responses if e["thread_id"] == CHILD)["is_subagent"]


def test_missing_boundaries_or_usage_never_invents_complete_request_timing(tmp_path):
    path = logfile(tmp_path)
    path.write_bytes(metadata() + usage())
    monitor = CodexConversationMonitor(tmp_path)
    events = monitor.scan()
    assert len(events) == 1 and events[0]["kind"] == "response_usage"
    assert events[0]["duration_ms"] is None and events[0]["avg_tps"] is None
    append(
        path,
        boundary(turn=NEXT_TURN, root_turn=NEXT_TURN),
        context(NEXT_TURN, NEXT_TURN),
        boundary("task_complete", NEXT_TURN, NEXT_TURN, END),
    )
    events = monitor.scan()
    assert [e["kind"] for e in events] == ["conversation_boundary"] * 2 + ["conversation_coverage"]
    assert all("output_tokens" not in e for e in events)


def test_out_of_order_context_and_boundaries_across_scans(tmp_path):
    path = logfile(tmp_path)
    path.write_bytes(metadata() + boundary("task_complete", timestamp=END) + boundary())
    monitor = CodexConversationMonitor(tmp_path)
    assert monitor.scan() == []
    append(path, context())
    events = monitor.scan()
    assert {e["event"] for e in events if e["kind"] == "conversation_boundary"} == {
        "started",
        "completed",
    }
    append(path, usage())
    response = monitor.scan()
    assert len(response) == 1 and response[0]["kind"] == "response_usage"


def test_missing_context_can_only_be_proven_by_matching_native_usage(tmp_path):
    path = logfile(tmp_path)
    path.write_bytes(metadata() + boundary() + usage(thread=CHILD))
    monitor = CodexConversationMonitor(tmp_path)
    assert monitor.scan() == []
    append(path, usage())
    events = monitor.scan()
    assert {e["kind"] for e in events} == {"response_usage", "conversation_boundary"}


def test_usage_model_before_context_is_visible_while_running_and_on_replay(tmp_path):
    path = logfile(tmp_path)
    path.write_bytes(metadata() + boundary() + usage(model="gpt-6.3-astra"))
    monitor = CodexConversationMonitor(tmp_path)
    first = monitor.scan()
    response = next(e for e in first if e["kind"] == "response_usage")
    assert response["model"] == "gpt-6.3-astra"
    append(
        path,
        line("turn_context", {"turn_id": TURN, "root_turn_id": TURN, "model": "gpt-6.3-astra"}),
        usage(response="resp_2"),
    )
    later = monitor.scan()
    assert [e["model"] for e in later if e["kind"] == "response_usage"] == ["gpt-6.3-astra"]
    assert monitor.scan() == []
    replay = CodexConversationMonitor(tmp_path).scan()
    assert [e["model"] for e in replay if e["kind"] == "response_usage"] == ["gpt-6.3-astra"] * 2


def test_usage_model_precedes_context_but_does_not_leak_to_other_responses(tmp_path):
    path = logfile(tmp_path)
    path.write_bytes(
        metadata()
        + boundary()
        + context()
        + usage(model="other-model")
        + usage(response="resp_2", model="invalid model")
        + usage(response="resp_3")
    )
    events = CodexConversationMonitor(tmp_path).scan()
    assert [e["model"] for e in events if e["kind"] == "response_usage"] == [
        "other-model",
        "gpt-6.1-sol",
        "gpt-6.1-sol",
    ]


@pytest.mark.parametrize("reported", ["gpt-6.3-astra", None])
def test_live_model_filter_recovers_early_usage_without_double_counting(tmp_path, reported):
    path = logfile(tmp_path)
    model = "gpt-6.3-astra"
    path.write_bytes(metadata() + boundary() + usage(model=reported, turn_token_usage=None))
    store = Store(tmp_path / "data")
    try:
        monitor = CodexConversationMonitor(tmp_path)
        registry = ConversationRegistry(store)
        first = monitor.scan()
        # Replay an existing database with the model missing on the first call.
        registry.ingest([{**event, "model": None} for event in first])
        assert not registry.snapshot(model=model)
        registry.ingest(first)
        assert bool(registry.snapshot(model=model)) == bool(reported)
        append(path, line("turn_context", {"turn_id": TURN, "root_turn_id": TURN, "model": model}))
        registry.ingest(monitor.scan())
        [turn] = registry.snapshot(model=model)
        assert turn["status"] == "running" and turn["calls"][0]["model"] == model
        assert registry.sessions()[0]["model"] == model
        assert registry.dashboard_snapshot()["codex_models"][0]["token_window"]["turn_count"] == 0
        append(path, usage("next", turn_token_usage=None), boundary("task_complete", timestamp=END))
        registry.ingest(monitor.scan())
        registry.ingest(CodexConversationMonitor(tmp_path).scan())
        [completed] = registry.snapshot(model=model)
        assert completed["status"] == "completed"
        assert completed["call_count"] == 2 and completed["output_tokens"] == 240
        assert registry.dashboard_snapshot()["codex_models"][0]["token_window"]["turn_count"] == 1
    finally:
        store.close()


def test_foreign_thread_session_and_bad_first_metadata_are_ignored(tmp_path):
    path = logfile(tmp_path)
    path.write_bytes(metadata() + usage(thread=CHILD) + usage(session=OTHER))
    assert CodexConversationMonitor(tmp_path).scan() == []
    path.write_bytes(metadata(CHILD, ROOT, ROOT) + metadata() + usage())
    assert CodexConversationMonitor(tmp_path).scan() == []


@pytest.mark.parametrize("bad", [True, -1, 2**53 + 1, "123", float("inf"), None])
def test_invalid_counts_are_missing_not_zero(tmp_path, bad):
    path = logfile(tmp_path)
    path.write_bytes(metadata() + usage(counts={"input_tokens": 1, "output_tokens": bad}))
    events = CodexConversationMonitor(tmp_path).scan()
    assert len(events) == 1
    assert events[0]["output_tokens"] is None
    assert events[0]["total_tokens"] is None
    assert events[0]["avg_tps"] is None


def test_zero_usage_is_preserved_and_all_missing_usage_is_rejected(tmp_path):
    path = logfile(tmp_path)
    path.write_bytes(
        metadata()
        + usage(counts={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0})
        + usage(response="resp_empty", counts={})
    )
    events = CodexConversationMonitor(tmp_path).scan()
    assert len(events) == 1 and events[0]["output_tokens"] == 0


def test_partial_utf8_is_reread_without_retaining_raw_fragment(tmp_path):
    path = logfile(tmp_path)
    record = usage(body="中文" + PRIVATE)
    # json.dumps escapes Unicode, so split within JSON rather than a character.
    split = len(record) // 2
    path.write_bytes(metadata() + record[:split])
    monitor = CodexConversationMonitor(tmp_path)
    assert monitor.scan() == []
    assert PRIVATE not in repr(monitor.__dict__)
    append(path, record[split:])
    assert len(monitor.scan()) == 1
    assert monitor.scan() == []


def test_initial_tail_skips_old_content_and_missing_start_remains_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "INITIAL_TAIL_BYTES", 2048)
    monkeypatch.setattr(module, "MAX_HISTORY_BYTES", 2048)
    path = logfile(tmp_path)
    path.write_bytes(
        metadata()
        + boundary()
        + context()
        + b"x" * 4000
        + b"\n"
        + usage()
        + boundary("task_complete", timestamp=END)
    )
    events = CodexConversationMonitor(tmp_path).scan()
    assert not any(e.get("event") == "started" for e in events)
    assert [e["kind"] for e in events] == ["response_usage", "conversation_boundary"]


def test_large_lines_truncation_and_unrelated_files_cannot_block_valid_usage(tmp_path):
    path = logfile(tmp_path)
    path.write_bytes(metadata() + usage())
    monitor = CodexConversationMonitor(tmp_path)
    assert len(monitor.scan()) == 1
    path.write_bytes(metadata() + usage(response="resp_2"))
    assert len(monitor.scan()) == 1
    append(path, b"x" * (module.MAX_LINE_BYTES + 100) + b"\n", usage(response="resp_3"))
    assert len(monitor.scan()) == 1
    secret = tmp_path / "credentials.json"
    secret.write_bytes(metadata(CHILD, ROOT, ROOT) + usage(thread=CHILD, turn=CHILD_TURN))
    logfile(tmp_path, CHILD).symlink_to(secret)
    assert monitor.scan() == []


def test_read_budget_is_bounded_and_other_files_are_not_starved(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "MAX_READ_BYTES", 2500)
    monkeypatch.setattr(module, "INITIAL_TAIL_BYTES", 1800)
    first = logfile(tmp_path)
    first.write_bytes(metadata() + usage() + usage(response="resp_2"))
    other = logfile(tmp_path, OTHER)
    other.write_bytes(metadata(OTHER, OTHER) + usage(thread=OTHER, session=OTHER))
    monitor = CodexConversationMonitor(tmp_path)
    consumed_per_scan = []
    original = monitor._lines

    def bounded(path, budget):
        records, consumed, cursor = original(path, budget)
        assert consumed <= budget
        consumed_per_scan[-1] += consumed
        return records, consumed, cursor

    monkeypatch.setattr(monitor, "_lines", bounded)
    events = []
    for _ in range(5):
        consumed_per_scan.append(0)
        events.extend(monitor.scan())
    assert all(n <= 2500 for n in consumed_per_scan)
    assert {e["session_id"] for e in events} == {ROOT, OTHER}


def test_disabled_missing_pause_and_snapshot_are_metadata_only(tmp_path):
    monitor = CodexConversationMonitor(tmp_path)
    assert monitor.snapshot()["status"] == "not_installed"
    path = logfile(tmp_path)
    path.write_bytes(metadata() + usage())
    assert monitor.scan()
    assert monitor.snapshot()["status"] == "watching"
    assert monitor.snapshot(False)["status"] == "paused"
    assert PRIVATE not in json.dumps(monitor.snapshot())
    disabled = CodexConversationMonitor(tmp_path, enabled=False)
    assert disabled.scan() == []
    assert disabled.snapshot()["status"] == "unavailable"


def test_child_dependencies_are_observed_but_parent_backlinks_are_not_children(tmp_path):
    root = logfile(tmp_path)
    root.write_bytes(
        metadata()
        + boundary()
        + context()
        + line(
            "event_msg",
            {
                "type": "item_completed",
                "thread_id": ROOT,
                "turn_id": TURN,
                "item": {
                    "type": "SubAgentActivity",
                    "agent_thread_id": CHILD,
                    "kind": "started",
                    "prompt": PRIVATE,
                },
            },
        )
    )
    child = logfile(tmp_path, CHILD)
    child.write_bytes(
        metadata(CHILD, ROOT, parent=ROOT)
        + context(CHILD_TURN, TURN)
        + line(
            "event_msg",
            {
                "type": "item_completed",
                "thread_id": CHILD,
                "turn_id": CHILD_TURN,
                "item": {"type": "SubAgentActivity", "agent_thread_id": ROOT, "kind": "interacted"},
            },
        )
    )
    events = CodexConversationMonitor(tmp_path).scan()
    dependencies = [e for e in events if e["kind"] == "conversation_dependency"]
    assert len(dependencies) == 1
    assert dependencies[0]["child_thread_id"] == CHILD
    assert PRIVATE not in json.dumps(events)


def test_backfill_past_16m_and_rotated_rollout_is_idempotent(tmp_path):
    path = logfile(tmp_path)
    rotated = logfile(tmp_path, ROOT + "_" + NEXT_TURN)
    opening = metadata() + boundary() + context() + usage("first")
    path.write_bytes(opening + (b"x" * 1023 + b"\n") * 18000)
    rotated.write_bytes(metadata() + usage("second", model="gpt-6.1-sol") + usage("first"))
    monitor = CodexConversationMonitor(tmp_path)
    store = Store(tmp_path / "data")
    try:
        registry = ConversationRegistry(store)
        for _ in range(25):
            registry.ingest(monitor.scan())
        snapshot = registry.dashboard_snapshot()
        rows = snapshot["codex_model_sessions"]
        assert len(rows) == 1 and rows[0]["total_tokens"] == 1040
        assert rows[0]["response_count"] == 2
        assert snapshot["codex_token_window"]["turn_count"] == 0
        assert monitor.cursors[path]["history_end"] == len(metadata())
    finally:
        store.close()


def test_three_concurrent_starts_visible_in_first_scan_of_large_rollouts(tmp_path):
    monitor = CodexConversationMonitor(tmp_path)
    for thread in (ROOT, OTHER, CHILD):
        path = logfile(tmp_path, thread)
        path.write_bytes(
            metadata(thread, thread) + b"x" * (3 * 1024 * 1024) + b"\n" + boundary() + context()
        )
    starts = [e for e in monitor.scan() if e.get("event") == "started"]
    assert {e["session_id"] for e in starts} == {ROOT, OTHER, CHILD}
    append(logfile(tmp_path, OTHER), boundary("task_complete", timestamp=END))
    ends = [e for e in monitor.scan() if e.get("event") == "completed"]
    assert [e["session_id"] for e in ends] == [OTHER]


def test_desktop_composer_start_precedes_context_and_abort_stops_timer(tmp_path):
    path = logfile(tmp_path)
    attribution = {"turn_id": TURN, "root_turn_id": TURN, "turn_trigger": "composer"}
    start = line(
        "event_msg",
        {
            "type": "task_started",
            "turn_id": TURN,
            "root_turn_id": TURN,
            "turn_attribution": attribution,
        },
    )
    path.write_bytes(metadata() + start)
    monitor = CodexConversationMonitor(tmp_path)
    store = Store(tmp_path / "data")
    try:
        registry = ConversationRegistry(store)
        registry.ingest(monitor.scan())
        [turn] = registry.snapshot()
        assert turn["status"] == "running" and turn["call_count"] == 0
        assert not turn["models"] and turn["avg_tps"] is None
        append(path, context())
        registry.ingest(monitor.scan())
        assert registry.snapshot()[0]["single_model"] == "gpt-6.1-sol"
        append(path, usage(turn_token_usage=None), boundary("turn_aborted", timestamp=END))
        registry.ingest(monitor.scan())
        [turn] = registry.snapshot()
        assert turn["status"] == "cancelled" and turn["avg_tps"] is None
        assert registry.dashboard_snapshot()["codex_token_window"]["turn_count"] == 0
        path.write_bytes(metadata(forked_from_id=OTHER) + start)
        assert not CodexConversationMonitor(tmp_path).scan()
    finally:
        store.close()


def test_effort_follows_root_turn_across_late_context_and_replay(tmp_path):
    path = logfile(tmp_path)
    path.write_bytes(metadata() + boundary() + context() + usage())
    monitor = CodexConversationMonitor(tmp_path)
    store = Store(tmp_path / "data")
    try:
        registry = ConversationRegistry(store)
        registry.ingest(monitor.scan())
        assert registry.snapshot()[0]["reasoning_effort"] is None
        append(path, context(effort="high"))
        registry.ingest(monitor.scan())
        [active] = registry.snapshot(compact=True)
        assert active["reasoning_effort"] == "high"
        assert active["status"] == "running"
        append(
            path,
            boundary("task_complete", timestamp=END),
            boundary(turn=NEXT_TURN, root_turn=NEXT_TURN, timestamp=END),
            context(NEXT_TURN, NEXT_TURN, "xhigh"),
        )
        logfile(tmp_path, CHILD).write_bytes(
            metadata(CHILD, ROOT, ROOT)
            + boundary(turn=CHILD_TURN)
            + context(CHILD_TURN, TURN, "low")
        )
        registry.ingest(monitor.scan())
        registry.ingest(CodexConversationMonitor(tmp_path).scan())
        newest, previous = ConversationRegistry(store).snapshot()
        assert newest["reasoning_effort"] == "xhigh"
        assert previous["reasoning_effort"] == "high"
        assert previous["status"] == "completed" and previous["call_count"] == 1
    finally:
        store.close()


@pytest.mark.parametrize("effort", [PRIVATE, {"setting": PRIVATE}, 42])
def test_unknown_effort_does_not_expose_arbitrary_context(tmp_path, effort):
    logfile(tmp_path).write_bytes(metadata() + boundary() + context(effort=effort))
    [event] = CodexConversationMonitor(tmp_path).scan()
    assert event["reasoning_effort"] is None
    assert PRIVATE not in str(event)


def feedback(home, *rows):
    with closing(sqlite3.connect(home / ".codex/logs_2.sqlite")) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS logs (id INTEGER PRIMARY KEY, "
            "thread_id TEXT, target TEXT, feedback_log_body TEXT)"
        )
        db.executemany("INSERT INTO logs VALUES (NULL, ?, ?, ?)", rows)
        db.commit()


def tags(turn=TURN, tier="priority", effort="max"):
    data = {"feature.fast_mode": "true", "feature.ultrafast_mode": "true", "unrelated": PRIVATE}
    if tier is not None:
        data["service_tier"] = tier
    return (
        f'turn.id="{turn}" turn_id={turn} codex.turn.reasoning_effort={effort}}} '
        f"tags_json={json.dumps(data)}"
    )


@pytest.mark.parametrize("effort", ["max", "ultra", "persistent"])
def test_new_codex_efforts_do_not_require_diagnostic_logs(tmp_path, effort):
    logfile(tmp_path).write_bytes(metadata() + boundary() + context(effort=effort))
    [event] = CodexConversationMonitor(tmp_path).scan()
    assert event["reasoning_effort"] == effort
    assert event["service_tier"] is None


def test_feedback_is_per_root_turn_and_never_counts_as_a_response(tmp_path):
    path = logfile(tmp_path)
    path.write_bytes(metadata() + boundary() + context(effort="max") + usage())
    feedback(
        tmp_path,
        (ROOT, "feedback_tags", tags(NEXT_TURN, "default", "high")),
        (CHILD, "feedback_tags", tags(TURN, "default", "low")),
        (OTHER, "feedback_tags", tags(TURN, "default", "low")),
        (ROOT, "unrelated", tags()),
        (ROOT, "feedback_tags", tags(tier=PRIVATE)),
        (ROOT, "feedback_tags", tags()[:-1]),
        (ROOT, "feedback_tags", f"turn_id={NEXT_TURN} " + tags()),
    )
    monitor = CodexConversationMonitor(tmp_path)
    with closing(Store(tmp_path / "data")) as store:
        registry = ConversationRegistry(store)
        registry.ingest(monitor.scan())
        [active] = registry.snapshot()
        assert active["reasoning_effort"] == "max" and active["service_tier"] is None
        assert active["call_count"] == 1
        assert monitor.scan() == []

        # The first service tag can land after the rollout has stopped changing.
        feedback(tmp_path, (ROOT, "feedback_tags", tags(effort="low")))
        [update] = monitor.scan()
        assert update["kind"] == "conversation_boundary" and update["event"] == "started"
        assert update["reasoning_effort"] == "max" and update["service_tier"] == "priority"
        assert PRIVATE not in str(update) and PRIVATE not in repr(vars(monitor.settings))
        registry.ingest([update])
        [active] = registry.snapshot(compact=True)
        assert active["service_tier"] == "priority" and active["call_count"] == 1
        assert monitor.scan() == []

        append(
            path,
            boundary("task_complete", timestamp=END),
            boundary(turn=NEXT_TURN, root_turn=NEXT_TURN, timestamp=END),
            context(NEXT_TURN, NEXT_TURN),
        )
        registry.ingest(monitor.scan())
        registry.ingest(CodexConversationMonitor(tmp_path).scan())
        (tmp_path / ".codex/logs_2.sqlite").unlink()
        newest, previous = ConversationRegistry(store).snapshot()
        assert newest["reasoning_effort"] == "high" and newest["service_tier"] == "default"
        assert previous["reasoning_effort"] == "max" and previous["service_tier"] == "priority"
        assert previous["status"] == "completed" and previous["call_count"] == 1
        assert PRIVATE not in str(store.list("conversation_boundary"))


@pytest.mark.parametrize(
    ("tiers", "expected"),
    [
        ([None], "unknown"),
        (["default", None], "standard"),
        (["priority", "fast"], "fast"),
        (["default", "priority"], "mixed"),
        (["priority", "default"], "mixed"),
        (["ultrafast", "fast"], "mixed"),
    ],
)
def test_tier_checks_all_explicit_tags_in_one_scan(tmp_path, tiers, expected):
    path = logfile(tmp_path)
    path.write_bytes(
        metadata()
        + boundary()
        + context(effort="max")
        + usage(turn_token_usage={"input_tokens": 400, "output_tokens": 120})
        + boundary("task_complete", timestamp=END)
    )
    feedback(tmp_path, *((ROOT, "feedback_tags", tags(tier=tier)) for tier in tiers))
    with closing(Store(tmp_path / "data")) as store:
        registry = ConversationRegistry(store)
        registry.ingest(CodexConversationMonitor(tmp_path).scan())
        state = ConversationRegistry(store).dashboard_snapshot()
        assert state["codex_token_window"]["tier_counts"] == {expected: 1}
        for tier in ("standard", "fast", "ultrafast"):
            assert state[f"codex_{tier}"]["token_window"]["turn_count"] == int(tier == expected)


def test_turn_tier_can_arrive_in_context_and_has_priority_over_logs(tmp_path):
    path = logfile(tmp_path)
    path.write_bytes(metadata() + boundary() + context(effort="max"))
    monitor = CodexConversationMonitor(tmp_path)
    [start] = monitor.scan()
    assert start["service_tier"] is None
    append(
        path,
        line(
            "turn_context",
            {
                "turn_id": TURN,
                "root_turn_id": TURN,
                "model": "gpt-6.1-sol",
                "effort": "max",
                "service_tier": "default",
            },
        ),
    )
    feedback(tmp_path, (ROOT, "feedback_tags", tags()))
    [update] = monitor.scan()
    assert update["id"] == start["id"] and update["service_tier"] == "default"
    assert update["service_tier_mixed"]
    assert monitor.scan() == []


def test_feedback_does_not_create_turns_or_follow_symlinks(tmp_path):
    path = logfile(tmp_path)
    path.write_bytes(metadata())
    feedback(tmp_path, (ROOT, "feedback_tags", tags()))
    monitor = CodexConversationMonitor(tmp_path)
    assert not monitor.scan()
    db = tmp_path / ".codex/logs_2.sqlite"
    db.rename(db.with_suffix(".bak"))
    db.symlink_to(db.with_suffix(".bak"))
    append(path, boundary(), context(effort="ultra"))
    [event] = monitor.scan()
    assert event["service_tier"] is None
    db.unlink()
    db.write_bytes(b"unreadable sqlite file")
    append(path, boundary("turn_aborted", timestamp=END))
    [stop, _] = monitor.scan()
    assert stop["status"] == "cancelled" and stop["service_tier"] is None
    db.unlink()
    feedback(tmp_path, (ROOT, "feedback_tags", tags()))
    [late] = monitor.scan()
    assert late["status"] == "cancelled" and late["service_tier"] == "priority"
    assert late["id"] == stop["id"] and late["reasoning_effort"] == "ultra"


def test_saved_turn_can_recover_settings_before_large_rollout_is_backfilled(tmp_path):
    path = logfile(tmp_path)
    path.write_bytes(metadata() + boundary() + context() + usage())
    with closing(Store(tmp_path / "data")) as store:
        registry = ConversationRegistry(store)
        registry.ingest(CodexConversationMonitor(tmp_path).scan())
        assert registry.snapshot()[0]["reasoning_effort"] is None
        feedback(tmp_path, (ROOT, "feedback_tags", tags()))
        path.write_bytes(metadata() + b"x" * (6 * 1024 * 1024) + b"\n")
        restart = CodexConversationMonitor(tmp_path)
        restart.settings.restore(registry.boundaries.values())
        [update] = restart.scan()
        assert restart.backfilling
        registry.ingest([update])
        [turn] = registry.snapshot()
        assert turn["reasoning_effort"] == "max" and turn["service_tier"] == "priority"
        assert turn["call_count"] == 1 and turn["status"] == "running"
        assert restart.scan() == []


def test_stream_effort_is_independent_of_settings_and_tracks_later_requests(tmp_path):
    path = logfile(tmp_path)
    path.write_bytes(metadata() + boundary() + context(effort="high") + usage())
    monitor = CodexConversationMonitor(tmp_path)
    stream = "codex_core::stream_events_utils"
    base = 1793511807

    def trace(effort, thread=ROOT, turn=TURN):
        return (
            f'thread_id={thread} turn.id="{turn}" turn_id={turn} '
            f"codex.turn.reasoning_effort=high model=gpt-6.1-sol}}:receiving_stream:"
            f"handle_responses{{codex.request.reasoning_effort={effort} "
            f"codex.response.receive_wait_ms=14}} {PRIVATE}"
        )

    with (
        closing(sqlite3.connect(tmp_path / ".codex/logs_2.sqlite")) as db,
        closing(Store(tmp_path / "data")) as store,
    ):
        db.execute(
            "CREATE TABLE logs(id INTEGER PRIMARY KEY, thread_id, target, feedback_log_body, ts, ts_nanos)"
        )

        def add(seconds, *rows):
            db.executemany(
                "INSERT INTO logs VALUES(NULL, ?, ?, ?, ?, 250000000)",
                [(*row, base + seconds) for row in rows],
            )
            db.commit()

        add(
            0,
            (ROOT, "feedback_tags", tags(effort="low")),
            (CHILD, stream, trace("low", CHILD)),
            (ROOT, stream, trace("low", turn=NEXT_TURN)),
            (ROOT, stream, trace("low", thread=CHILD)),
            (ROOT, "codex_core::tools::parallel", trace("low")),
            (ROOT, stream, trace(PRIVATE)),
            (ROOT, stream, trace("low").replace("receiving_stream", "other")),
        )
        registry = ConversationRegistry(store)
        registry.ingest(monitor.scan())
        [first] = registry.snapshot()
        assert first["request_effort"] is None and first["reasoning_effort"] == "high"
        assert (
            first["service_tier"] == "priority" and first["service_tier_source"] == "feedback_tags"
        )
        assert first["service_tier_at"].endswith(".250000+00:00")

        add(1, (ROOT, stream, trace("max")))
        [update] = monitor.scan()
        assert update["request_effort"] == "max"
        assert PRIVATE not in repr(update) and PRIVATE not in repr(vars(monitor.settings))
        registry.ingest([update])
        [live] = registry.snapshot(compact=True)
        assert live["request_effort"] == "max" and live["reasoning_effort"] == "high"
        assert live["request_effort_at"] > live["service_tier_at"]
        assert live["last_seen"] == first["last_seen"]
        assert monitor.scan() == []

        add(2, (ROOT, "feedback_tags", tags(tier="default")))
        registry.ingest(monitor.scan())
        [next_mode] = registry.snapshot()
        assert next_mode["service_tier"] == "default"
        assert next_mode["service_tier_mixed"]
        assert next_mode["request_effort_at"] == live["request_effort_at"]
        add(3, (ROOT, stream, trace("medium")))
        registry.ingest(monitor.scan())
        append(path, boundary("task_complete", timestamp=END))
        registry.ingest(monitor.scan())
        registry.ingest(CodexConversationMonitor(tmp_path).scan())
        [last] = ConversationRegistry(store).snapshot(compact=True)
        assert last["request_effort"] == "medium" and last["service_tier"] == "default"
        assert last["service_tier_mixed"]
        assert last["request_effort_at"] > last["service_tier_at"]
        assert last["status"] == "completed" and last["call_count"] == 1
        assert PRIVATE not in repr(store.list("conversation_boundary"))
