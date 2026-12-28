import json
import plistlib
from pathlib import Path

import pytest

from tokenspeed.workbuddy import MAX_LINE_BYTES, WorkBuddyMonitor, parse_workbuddy_line


def event_line(**changes):
    event = {
        "event_name": "agent.model_call.completed",
        "service": "agent-cli",
        "event_id": "event-1",
        "conversation_id": "session-1",
        "conversation_request_id": "same-turn",
        "conversation_message_id": "same-message",
        "result": "success",
        "duration_ms": 2000,
        "output_tokens": 120,
        "input_tokens": 400,
        "total_tokens": 520,
        "model": "model-example",
        "time_to_first_token_ms": 500,
        "cached_read_tokens": 40,
        "cached_write_tokens": 10,
        "attempt_no": 1,
        "raw": "private prompt and tool output",
        "msg": "private message",
        "error": "private error",
    }
    event.update(changes)
    return (
        "[11/1/2026, 1:10:15 PM.123] [Info] [pid=100] [ModelProvider] "
        + json.dumps(event, ensure_ascii=False)
    ).encode()


def logfile(home: Path, name="session.log"):
    path = home / ".workbuddy/logs/2026-11-01" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def monitor(home: Path):
    return WorkBuddyMonitor(home, app_paths=())


def test_whole_attempt_speed_uses_final_usage_and_duration():
    record = parse_workbuddy_line(event_line(), "5.9.3")
    assert record["output_tokens"] == 120
    assert record["duration_ms"] == 2000
    assert record["avg_tps"] == 60
    assert record["ttft_ms"] == 500
    assert record["duration_scope"] == "request"
    assert record["clock_source"] == "client_reported"
    assert record["client_version"] == "5.9.3"
    assert record["timestamp"] != record["end_time"]


def test_reader_projects_metadata_only_and_hashes_identity():
    record = parse_workbuddy_line(event_line())
    encoded = json.dumps(record)
    assert "private" not in encoded
    assert "session-1" not in encoded
    assert "same-message" not in encoded
    assert "same-turn" not in encoded
    assert "event-1" not in encoded
    assert record["cache_read_tokens"] == 40
    assert record["cache_creation_tokens"] == 10


def test_normalized_input_and_total_already_include_cache():
    record = parse_workbuddy_line(event_line())
    assert record["input_tokens"] == 400
    assert record["input_tokens_includes_cache"] is True
    assert record["total_tokens"] == 520
    assert record["total_tokens"] != sum(
        record[key]
        for key in (
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_creation_tokens",
        )
    )
    assert parse_workbuddy_line(event_line(total_tokens=600))["total_tokens"] == 600


def test_total_fallback_requires_known_input_and_output():
    assert parse_workbuddy_line(event_line(total_tokens=None))["total_tokens"] == 520
    assert (
        parse_workbuddy_line(event_line(total_tokens=None, input_tokens=0, output_tokens=0))[
            "total_tokens"
        ]
        == 0
    )
    assert (
        parse_workbuddy_line(event_line(total_tokens=None, input_tokens=None))["total_tokens"]
        is None
    )
    assert (
        parse_workbuddy_line(event_line(total_tokens=None, output_tokens=None))["total_tokens"]
        is None
    )
    assert (
        parse_workbuddy_line(event_line(total_tokens=None, input_tokens=2**53, output_tokens=1))[
            "total_tokens"
        ]
        is None
    )


def test_missing_usage_zero_usage_and_failure_are_distinct():
    missing = parse_workbuddy_line(event_line(output_tokens=None))
    assert missing["output_tokens"] is None
    assert missing["avg_tps"] is None
    zero = parse_workbuddy_line(event_line(output_tokens=0))
    assert zero["output_tokens"] == 0
    assert zero["avg_tps"] == 0
    failed = parse_workbuddy_line(event_line(result="failed"))
    assert failed["status"] == "error"
    assert failed["avg_tps"] is None
    assert parse_workbuddy_line(event_line(result="cancelled"))["status"] == "cancelled"


@pytest.mark.parametrize("value", [-1, True, "2000", float("inf"), float("nan"), 86400001])
def test_bad_timing_does_not_fabricate_speed(value):
    record = parse_workbuddy_line(event_line(duration_ms=value))
    assert record["duration_ms"] is None
    assert record["avg_tps"] is None
    assert record["output_tokens"] == 120
    assert record["ttft_ms"] is None


def test_short_span_and_chunk_counts_do_not_become_usage():
    assert parse_workbuddy_line(event_line(event_name="codebuddy_code.model_request")) is None
    record = parse_workbuddy_line(
        event_line(output_tokens=None, text_total_tokens=500, total_chunks=600)
    )
    assert record["output_tokens"] is None
    assert record["avg_tps"] is None
    record = parse_workbuddy_line(event_line(time_to_first_token_ms=3000))
    assert record["ttft_ms"] is None
    assert record["avg_tps"] == 60


def test_retries_and_sessions_have_independent_request_ids():
    first = parse_workbuddy_line(event_line())
    retry = parse_workbuddy_line(event_line(event_id="event-2", attempt_no=2))
    other = parse_workbuddy_line(event_line(conversation_id="session-2"))
    assert len({first["request_id"], retry["request_id"], other["request_id"]}) == 3
    assert first["session_id"] == retry["session_id"]
    assert first["session_id"] != other["session_id"]
    assert "request_aliases" not in first


def test_turn_id_joins_calls_in_the_same_conversation_request():
    first = parse_workbuddy_line(event_line())
    retry = parse_workbuddy_line(event_line(event_id="event-2", attempt_no=2))
    next_step = parse_workbuddy_line(
        event_line(event_id="event-3", conversation_message_id="next-message", step=2)
    )
    assert first["turn_id"].startswith("workbuddy:turn:")
    assert first["turn_id"] == retry["turn_id"] == next_step["turn_id"]
    assert (
        first["turn_id"]
        != parse_workbuddy_line(event_line(conversation_request_id="next-turn"))["turn_id"]
    )
    assert (
        first["turn_id"] != parse_workbuddy_line(event_line(conversation_id="session-2"))["turn_id"]
    )
    assert first["duration_scope"] == "request"


@pytest.mark.parametrize("turn_request_id", [None, "", "contains private text", [], True])
def test_missing_or_invalid_turn_identity_remains_unknown(turn_request_id):
    record = parse_workbuddy_line(event_line(conversation_request_id=turn_request_id))
    assert record["turn_id"] is None
    assert record["request_id"] == parse_workbuddy_line(event_line())["request_id"]


def test_turn_identity_encoding_avoids_identifier_delimiter_collisions():
    first = parse_workbuddy_line(
        event_line(conversation_id="session:a", conversation_request_id="b")
    )
    other = parse_workbuddy_line(
        event_line(conversation_id="session", conversation_request_id="a:b")
    )
    assert first["turn_id"] != other["turn_id"]


def test_unproven_turn_terminal_event_does_not_create_a_boundary():
    assert parse_workbuddy_line(event_line(event_name="agent.turn.completed")) is None
    assert parse_workbuddy_line(event_line(event_name="agent.run.completed")) is None


def test_malformed_or_unproven_events_are_ignored():
    assert parse_workbuddy_line(b"not json") is None
    assert parse_workbuddy_line(event_line(service="other")) is None
    assert parse_workbuddy_line(event_line(event_id=None)) is None
    assert parse_workbuddy_line(event_line(result=[])) is None
    assert parse_workbuddy_line(event_line().replace(b"[ModelProvider]", b"[OtherService]")) is None
    assert parse_workbuddy_line(b"x" * (MAX_LINE_BYTES + 1)) is None


def test_partial_utf8_and_duplicate_rotation(tmp_path):
    path = logfile(tmp_path)
    line = event_line(raw="中文隐私")
    split = line.index("中文".encode()) + 1
    path.write_bytes(line[:split])
    reader = monitor(tmp_path)
    assert reader.scan() == []
    with path.open("ab") as stream:
        stream.write(line[split:] + b"\n")
    records = reader.scan()
    assert len(records) == 1
    assert records[0]["avg_tps"] == 60
    assert reader.scan() == []
    path.rename(path.with_name("session.old.log"))
    path.write_bytes(line + b"\n" + event_line(event_id="event-2") + b"\n")
    assert len(reader.scan()) == 1
    assert reader.scan() == []
    assert "中文" not in repr(reader.__dict__)


def test_truncation_and_large_lines_do_not_block_valid_events(tmp_path):
    path = logfile(tmp_path)
    path.write_bytes(event_line() + b"\n")
    reader = monitor(tmp_path)
    assert len(reader.scan()) == 1
    path.write_bytes(event_line(event_id="e2") + b"\n")
    assert len(reader.scan()) == 1
    with path.open("ab") as stream:
        stream.write(b"x" * (MAX_LINE_BYTES + 100) + b"\n" + event_line(event_id="e3") + b"\n")
    assert len(reader.scan()) == 1


def test_installation_disabled_pause_and_resume_do_not_run_agent(tmp_path):
    reader = monitor(tmp_path)
    assert reader.snapshot()["status"] == "not_installed"
    path = logfile(tmp_path)
    path.write_bytes(event_line() + b"\n")
    reader = monitor(tmp_path)
    assert reader.snapshot()["status"] == "waiting"
    assert reader.snapshot(observing=False)["status"] == "paused"
    assert len(reader.scan()) == 1
    assert reader.snapshot()["status"] == "watching"
    assert reader.scan() == []
    disabled = WorkBuddyMonitor(tmp_path, enabled=False)
    assert disabled.scan() == []
    assert disabled.snapshot()["status"] == "unavailable"
    assert not disabled.installed


def test_only_known_dated_log_files_are_read(tmp_path):
    target = tmp_path / "credential.json"
    target.write_bytes(event_line() + b"\n")
    path = logfile(tmp_path)
    path.symlink_to(target)
    root_log = path.parents[1] / "daemon.log"
    root_log.write_bytes(event_line() + b"\n")
    assert monitor(tmp_path).scan() == []


def test_app_version_is_read_from_bundle_metadata(tmp_path):
    app = tmp_path / "WorkBuddy.app"
    info = app / "Contents/Info.plist"
    info.parent.mkdir(parents=True)
    info.write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": "com.tencent.workbuddy.mac",
                "CFBundleShortVersionString": "5.9.3",
            }
        )
    )
    reader = WorkBuddyMonitor(tmp_path, app_paths=(app,))
    assert reader.snapshot()["version"] == "5.9.3"
    assert reader.snapshot()["installed"]


def test_sdk_activity_is_independent_of_usage_and_has_no_prompt_fields(tmp_path):
    from datetime import UTC, datetime

    from tokenspeed.workbuddy import parse_workbuddy_activity

    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    line = (
        now
        + " state-machine:transition "
        + json.dumps(
            {
                "conversationId": "live-session",
                "from": "idle",
                "to": "planning",
                "input": "PRIVATE_PROMPT",
                "instanceId": "instance",
            }
        )
    ).encode()
    event = parse_workbuddy_activity(line)
    assert event["state"] == "planning"
    assert "PRIVATE" not in json.dumps(event)
    assert "live-session" not in json.dumps(event)
    path = tmp_path / ".workbuddy/logs/2026-11-04/sdk/conversations/live.log"
    path.parent.mkdir(parents=True)
    path.write_bytes(line + b"\n")
    reader = monitor(tmp_path)
    assert reader.scan() == []
    state = reader.snapshot()
    assert state["status"] == "watching"
    assert len(state["active_sessions"]) == 1
    assert not state["usage_available"]
    assert reader.snapshot(observing=False)["active_sessions"] == []
    with path.open("ab") as stream:
        stream.write(line.replace(b'"to": "planning"', b'"to": "idle"') + b"\n")
    assert reader.scan() == []
    assert reader.snapshot()["active_sessions"] == []


def test_sdk_old_or_unrecognized_states_do_not_report_current_work(tmp_path):
    from tokenspeed.workbuddy import parse_workbuddy_activity

    line = b'2026-01-01T00:00:00Z state-machine:transition {"conversationId":"one","to":"working"}'
    assert parse_workbuddy_activity(line.replace(b"working", b"unknown")) is None
    assert (
        parse_workbuddy_activity(line.replace(b"2026-01-01T00:00:00Z", b"2026-01-01T00:00:00"))
        is None
    )
    path = tmp_path / ".workbuddy/logs/2026-11-04/sdk/conversations/live.log"
    path.parent.mkdir(parents=True)
    path.write_bytes(line + b"\n")
    reader = monitor(tmp_path)
    reader.scan()
    assert reader.snapshot()["active_sessions"] == []


def test_workbuddy_513_direct_pid_event_is_verified_before_ingestion():
    raw = event_line().replace(b"[ModelProvider] ", b"")
    assert parse_workbuddy_line(raw)["avg_tps"] == 60
    assert parse_workbuddy_line(raw.replace(b"[pid=100] ", b"")) is None
    assert parse_workbuddy_line(raw.replace(b"agent-cli", b"other")) is None
    assert parse_workbuddy_line(raw.replace(b"[pid=100] ", b"[pid=100] [Other] ")) is None


def send_line(message="same-message", effort="high", agent="cli", model="model-example"):
    return (
        "[11/1/2026, 1:10:13 PM.500] [Info] [pid=100] [cbc-kw=MODEL_REQUEST] "
        f"[ModelProvider] Sending request: agent={agent}, model={model}, requestId={message}, "
        f"stream=true, reasoning_effort={effort}, url=https://private.invalid"
    ).encode()


def stream_start(**changes):
    data = {
        "conversation_id": "session-1",
        "conversation_request_id": "same-turn",
        "message_id": "same-message",
        "model": "model-example",
        "agent_name": "cli",
        "request_type": "chat",
        "prompt": "private prompt",
        **changes,
    }
    return (
        b"[11/1/2026, 1:10:14 PM.000] [Info] [pid=100] [SseMonitor#1234abcd] qua.start: "
        + json.dumps(data).encode()
    )


def test_request_effort_does_not_mix_concurrent_calls_or_helpers(tmp_path):
    path = logfile(tmp_path)
    path.write_bytes(
        b"\n".join(
            [
                send_line(),
                send_line("another-message", "max"),
                send_line(effort="none", agent="unknown"),
                stream_start(),
                stream_start(message_id="another-message", conversation_id="other-session"),
                event_line(
                    conversation_id="other-session", conversation_message_id="another-message"
                ),
                event_line(),
                b"",
            ]
        )
    )
    reader = monitor(tmp_path)
    events = reader.scan()
    assert [e["request_effort"] for e in events] == ["max", "high"]
    assert all(e["avg_tps"] == 60 for e in events)
    assert all(e["request_effort_at"] < e["end_time"] for e in events)
    for sensitive in ["same-message", "session-1", "private", "other-session"]:
        assert sensitive not in repr(events) + repr(reader.requests)


@pytest.mark.parametrize(
    "line",
    [
        send_line("unrelated"),
        send_line(model="other"),
        send_line(effort="unknown"),
        send_line(agent="unknown"),
        send_line().replace(b"pid=100", b"pid=200"),
        send_line().replace(b"1:10:13", b"1:10:19"),
        send_line().replace(b"[ModelProvider]", b"[Other]"),
        send_line() + b"\n" + stream_start(conversation_id="unrelated"),
    ],
)
def test_unverified_request_effort_stays_unknown(tmp_path, line):
    logfile(tmp_path).write_bytes(line + b"\n" + event_line() + b"\n")
    [event] = monitor(tmp_path).scan()
    assert event.get("request_effort") is None
    assert event["avg_tps"] == 60


def test_backfill_recovers_early_event_and_enriches_both_registries_once(tmp_path):
    from tokenspeed.agents import AgentRegistry
    from tokenspeed.conversations import ConversationRegistry
    from tokenspeed.storage import Store

    path = logfile(tmp_path)
    path.write_bytes(event_line() + b"\n" + b"x" * (300 * 1024) + b"\n")
    reader = monitor(tmp_path)
    store = Store(tmp_path / "data")
    sessions = AgentRegistry(store)
    registry = ConversationRegistry(store)
    [first] = reader.scan()
    sessions.ingest([first])
    registry.ingest([first])
    assert registry.snapshot()[0]["request_effort"] is None
    logfile(tmp_path, "older.log").write_bytes(send_line() + b"\n")
    [richer] = reader.scan()
    assert richer["id"] == first["id"]
    assert reader.received == 1 and reader.scan() == []
    sessions.ingest([richer, richer])
    registry.ingest([richer, richer])
    [turn] = registry.snapshot()
    [session] = sessions.snapshot()["sessions"]
    assert turn["request_effort"] == "high"
    assert turn["request_effort_at"] == richer["request_effort_at"]
    assert turn["last_seen"] == first["end_time"]
    for obj in (turn, session):
        [call] = obj["calls"]
        assert call["request_effort"] == "high"
        assert call["ttft_ms"] == 500
        assert call["avg_tps"] == 60 and call["output_tokens"] == 120
    later = event_line(event_id="later", conversation_message_id="other").replace(
        b"1:10:15", b"1:10:19"
    )
    registry.ingest([parse_workbuddy_line(later)])
    assert registry.snapshot()[0]["request_effort"] is None
    store.close()


def test_matching_live_request_reports_effort_without_inventing_speed(tmp_path):
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    local = now.astimezone().strftime("[%m/%d/%Y, %I:%M:%S %p.000]").encode()
    activity = (
        (now - timedelta(minutes=12)).isoformat().encode()
        + b' state-machine:transition {"conversationId":"session-1","conversationRequestId":"same-turn","to":"working"}'
    )
    path = logfile(tmp_path)
    path.write_bytes(
        b"\n".join([activity, local + send_line().split(b"]", 1)[1], stream_start(), b""])
    )
    reader = monitor(tmp_path)
    assert reader.scan() == []
    [active] = reader.snapshot()["active_sessions"]
    assert active["request_effort"] == "high" and active["model"] == "model-example"
    assert not reader.snapshot()["usage_available"] and "avg_tps" not in active
    with path.open("ab") as stream:
        stream.write(local + event_line().split(b"]", 1)[1] + b"\n")
    [finished] = reader.scan()
    assert finished["request_effort"] == "high" and finished["avg_tps"] == 60
    assert "request_effort" not in reader.snapshot()["active_sessions"][0]
    with path.open("ab") as stream:
        stream.write(activity.replace(b'"working"', b'"idle"') + b"\n")
    assert reader.scan() == []
    assert reader.snapshot()["active_sessions"] == []
