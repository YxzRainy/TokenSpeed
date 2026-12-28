import json
import plistlib
from pathlib import Path

import pytest

from tokenspeed.qoder import MAX_LINE_BYTES, MAX_MODEL_LABEL_BYTES, QoderMonitor, parse_qoder_line


def line(kind="model.response.completed", *, at="2026-11-01T12:00:02+08:00", **changes):
    event = {
        "ts": at,
        "seq": 2,
        "level": "info",
        "type": kind,
        "turn_id": "turn-private",
        "loop_id": "turn-private:1",
        "request_id": "request-private",
        "data": {
            "request_index": 1,
            "provider": "qoder",
            "model": "dfmodel",
            "stop_reason": "end_turn",
            "content_block_count": 2,
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "private": "prompt content and tool output",
        },
    }
    event.update(changes)
    return json.dumps(event, ensure_ascii=False).encode()


def start(**changes):
    return line("model.request.started", **{"at": "2026-11-01T12:00:00+08:00", **changes})


def logfile(home: Path, session="session-private", name="run.jsonl"):
    path = home / ".qoder-cn/logs/sessions/project-private" / session / "segments" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def monitor(home):
    return QoderMonitor(home, app_paths=())


def read(home, *lines):
    logfile(home).write_bytes(b"\n".join(lines) + b"\n")
    reader = monitor(home)
    return reader, reader.scan()


def positive(**changes):
    data = {
        "request_index": 1,
        "provider": "qoder",
        "model": "dfmodel",
        "input_tokens": 100,
        "output_tokens": 120,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    data.update(changes)
    return line(data=data)


def test_qoder_placeholder_zero_usage_does_not_become_zero_speed(tmp_path):
    reader, events = read(tmp_path, start(), line())
    event = events[0]
    assert event["duration_ms"] == 2000
    assert event["duration_scope"] == "request"
    assert event["clock_source"] == "client_reported"
    assert event["timing_source"] == "qoder_local"
    assert event["status"] == "success"
    assert all(
        event[key] is None
        for key in (
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "avg_tps",
            "token_source",
            "cache_read_tokens",
            "cache_creation_tokens",
        )
    )
    state = reader.snapshot()
    assert state["timing_available"]
    assert not state["usage_available"]
    assert state["capabilities"] == ["request_timing"]
    assert "tok/s 暂不可用" in state["message"]


def test_positive_usage_uses_complete_same_request_time(tmp_path):
    _, events = read(tmp_path, start(), positive())
    assert events[0]["avg_tps"] == 60
    assert events[0]["input_tokens"] == 100
    assert events[0]["total_tokens"] == 220
    assert events[0]["token_source"] == "usage"
    assert events[0]["ttft_ms"] is None


def test_unverified_cache_semantics_do_not_fabricate_input_total(tmp_path):
    _, events = read(tmp_path, start(), positive(cache_read_input_tokens=80))
    event = events[0]
    assert event["input_tokens"] is None
    assert event["total_tokens"] is None
    assert event["cache_read_tokens"] == 80
    assert event["output_tokens"] == 120
    assert event["avg_tps"] == 60


def test_metadata_allowlist_and_hashing_hide_prompt_and_identifiers(tmp_path):
    reader, events = read(tmp_path, start(), line())
    payload = json.dumps(events)
    for private in (
        "prompt content",
        "tool output",
        "request-private",
        "session-private",
        "turn-private",
    ):
        assert private not in payload
        assert private not in repr(reader.pending)
    parsed = parse_qoder_line(line(), "session-private")
    assert "private" not in repr(parsed)
    assert events[0]["agent"] == "qoder"
    assert events[0]["source"] == "qoder_local"


def test_model_labels_use_qoder_cache_without_changing_recorded_model(tmp_path):
    cache = tmp_path / ".qoder-cn/.auth/dynamic-texts.json"
    cache.parent.mkdir(parents=True)
    data = {
        "locales": {
            "en": {
                "modelSelector.item.qmodel_latest": "Qwen4-Max-Preview",
                "modelSelector.item.english_only": "English model",
            },
            "zh-CN": {
                "modelSelector.item.qmodel_latest": "Qwen4-Max-Preview",
                "modelSelector.item.auto": "自动",
                "modelSelector.item.qmodel_latest.description": "PRIVATE DESCRIPTION",
                "modelSelector.item.qmodel_latest.markdownDescription": "PRIVATE CONTENT",
                "modelSelector.item.bad alias": "Invalid alias",
                "modelSelector.item.invalid": "bad\nname",
                "other.key": "PRIVATE DATA",
            },
        },
        "secret": "PRIVATE TOKEN",
    }
    cache.write_text(json.dumps(data, ensure_ascii=False))
    reader, events = read(tmp_path, start(), line())
    assert events[0]["model"] == "dfmodel"
    labels = reader.snapshot()["model_labels"]
    assert labels == {
        "qmodel_latest": "Qwen4-Max-Preview",
        "english_only": "English model",
        "auto": "自动",
    }
    assert "PRIVATE" not in json.dumps(labels)

    data["locales"]["zh-CN"]["modelSelector.item.qmodel_latest"] = "Updated Model"
    cache.write_text(json.dumps(data, ensure_ascii=False))
    assert reader.snapshot()["model_labels"]["qmodel_latest"] == "Updated Model"
    assert QoderMonitor(tmp_path, app_paths=(), enabled=False).snapshot()["model_labels"] == {}


def test_model_label_cache_rejects_malformed_oversized_and_symlinked_files(tmp_path):
    cache = tmp_path / ".qoder-cn/.auth/dynamic-texts.json"
    cache.parent.mkdir(parents=True)
    reader = monitor(tmp_path)
    for raw in (b"not json", b"[]", b"x" * (MAX_MODEL_LABEL_BYTES + 1)):
        cache.write_bytes(raw)
        assert reader.snapshot()["model_labels"] == {}
    cache.unlink()
    outside = tmp_path / "elsewhere.json"
    outside.write_text('{"locales":{"en":{"modelSelector.item.x":"Name"}}}')
    cache.symlink_to(outside)
    assert reader.snapshot()["model_labels"] == {}


@pytest.mark.parametrize(
    "changes",
    [
        {"request_id": "different"},
        {"turn_id": "different"},
        {"loop_id": "different"},
        {"turn_id": None},
        {"loop_id": None},
        {"data": {"request_index": 2, "model": "dfmodel", "output_tokens": 120}},
        {"data": {"request_index": 1, "model": "different", "output_tokens": 120}},
        {"at": "2026-11-01T11:59:59+08:00"},
    ],
)
def test_mismatched_start_or_invalid_clock_cannot_prove_duration(tmp_path, changes):
    _, events = read(tmp_path, start(), line(**changes))
    assert events[0]["duration_ms"] is None
    assert events[0]["avg_tps"] is None


def test_missing_start_preserves_known_usage_without_timing(tmp_path):
    _, events = read(tmp_path, positive())
    assert events[0]["output_tokens"] == 120
    assert events[0]["duration_ms"] is None
    assert events[0]["avg_tps"] is None


def test_duplicate_conflicting_starts_do_not_prove_timing(tmp_path):
    _, events = read(tmp_path, start(), start(at="2026-11-01T12:00:01+08:00"), positive())
    assert events[0]["duration_ms"] is None
    _, events = read(tmp_path, start(), start(), positive())
    assert events[0]["duration_ms"] == 2000


def test_failures_wait_for_final_attempt_and_preserve_cancellation(tmp_path):
    failure = {"request_index": 1, "will_retry": True, "aborted": False, "error_message": "private"}
    reader, events = read(tmp_path, start(), line("model.request.attempt_failed", data=failure))
    assert events == []
    path = logfile(tmp_path)
    with path.open("ab") as stream:
        stream.write(
            line("model.request.attempt_failed", data={**failure, "will_retry": False}) + b"\n"
        )
    events = reader.scan()
    assert events[0]["status"] == "error"
    assert events[0]["duration_ms"] == 2000
    assert events[0]["output_tokens"] is None
    assert "error_message" not in events[0]
    _, events = read(
        tmp_path,
        start(),
        line(
            "model.request.attempt_failed",
            data={
                **failure,
                "will_retry": False,
                "aborted": True,
            },
        ),
    )
    assert events[0]["status"] == "cancelled"


def test_partial_utf8_and_rotated_duplicates_are_safe(tmp_path):
    path = logfile(tmp_path)
    complete = line(data={"request_index": 1, "model": "dfmodel", "private": "中文"})
    split = complete.index("中文".encode()) + 1
    path.write_bytes(start() + b"\n" + complete[:split])
    reader = monitor(tmp_path)
    assert reader.scan() == []
    with path.open("ab") as stream:
        stream.write(complete[split:] + b"\n")
    assert len(reader.scan()) == 1
    path.rename(path.with_name("rotated.jsonl"))
    path.write_bytes(start() + b"\n" + complete + b"\n")
    assert reader.scan() == []
    assert "中文" not in repr(reader.__dict__)


def test_sessions_never_join_same_request_ids(tmp_path):
    logfile(tmp_path, "session-a").write_bytes(start() + b"\n")
    logfile(tmp_path, "session-b").write_bytes(positive() + b"\n")
    events = monitor(tmp_path).scan()
    assert len(events) == 1
    assert events[0]["duration_ms"] is None
    logfile(tmp_path, "session-a").write_bytes(start() + b"\n" + positive() + b"\n")
    events = monitor(tmp_path).scan()
    assert len({event["session_id"] for event in events}) == 2
    assert len({event["request_id"] for event in events}) == 2


def test_large_lines_do_not_block_subsequent_records(tmp_path):
    _, events = read(tmp_path, b"x" * (MAX_LINE_BYTES + 1), start(), positive())
    assert len(events) == 1


def test_truncation_and_inode_replacement_preserve_deduplication(tmp_path):
    reader, events = read(tmp_path, start(), positive())
    assert len(events) == 1
    path = logfile(tmp_path)
    replacement = (start() + b"\n" + positive() + b"\n").replace(b'"request-private"', b'"r2"')
    assert len(replacement) < path.stat().st_size
    path.write_bytes(replacement)
    events = reader.scan()
    assert len(events) == 1
    assert events[0]["duration_ms"] == 2000
    temporary = path.with_suffix(".replacement")
    temporary.write_bytes(replacement.replace(b'"r2"', b'"r3"'))
    temporary.replace(path)
    assert len(reader.scan()) == 1
    assert reader.scan() == []
    path.write_bytes(start() + b"\n" + positive() + b"\n")
    assert reader.scan() == []


def test_aggregate_read_budget_is_shared_across_files(tmp_path, monkeypatch):
    import tokenspeed.qoder as qoder

    payload = start() + b"\n" + positive() + b"\n"
    for session in ("session-a", "session-b", "session-c"):
        logfile(tmp_path, session).write_bytes(payload)
    budget = len(payload) + 17
    monkeypatch.setattr(qoder, "MAX_READ_BYTES", budget)
    reader = monitor(tmp_path)
    consumed = []
    original = reader._lines

    def tracked(path, remaining):
        lines, size = original(path, remaining)
        consumed.append(size)
        return lines, size

    monkeypatch.setattr(reader, "_lines", tracked)
    assert len(reader.scan()) == 1
    assert sum(consumed) <= budget
    consumed.clear()
    assert len(reader.scan()) == 1
    assert sum(consumed) <= budget
    consumed.clear()
    assert len(reader.scan()) == 1
    assert sum(consumed) <= budget
    assert reader.scan() == []


def test_only_known_session_segment_paths_are_read(tmp_path):
    target = tmp_path / "credentials.jsonl"
    target.write_bytes(start() + b"\n" + positive() + b"\n")
    path = logfile(tmp_path)
    path.symlink_to(target)
    assert monitor(tmp_path).scan() == []
    path.unlink()
    path.parent.rmdir()
    path.parent.symlink_to(target.parent, target_is_directory=True)
    assert monitor(tmp_path).scan() == []


def test_disabled_installation_pause_and_version_detection(tmp_path):
    reader = monitor(tmp_path)
    assert reader.snapshot()["status"] == "not_installed"
    disabled = QoderMonitor(tmp_path, app_paths=(), enabled=False)
    assert disabled.scan() == []
    assert disabled.snapshot()["status"] == "unavailable"
    app = tmp_path / "Qoder CN.app/Contents/Info.plist"
    app.parent.mkdir(parents=True)
    app.write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": "com.qodercn.app",
                "CFBundleShortVersionString": "0.4.11",
            }
        )
    )
    reader = QoderMonitor(tmp_path, app_paths=(app.parent.parent,))
    assert reader.snapshot()["version"] == "0.4.11"
    assert reader.snapshot()["status"] == "waiting"
    assert reader.snapshot(False)["status"] == "paused"


@pytest.mark.parametrize(
    "payload",
    [
        b"not json",
        b"[]",
        b"null",
        b"x" * (MAX_LINE_BYTES + 1),
        line(type="turn.finished"),
        line(request_id=None),
        line(ts="2026-11-01T12:00:00"),
        line(data=[]),
        line(type=[]),
    ],
)
def test_unproven_or_malformed_records_are_ignored(payload):
    assert parse_qoder_line(payload, "session") is None


def test_qoder_06_boundaries_are_user_turns_not_fake_calls(tmp_path):
    from tokenspeed.conversations import ConversationRegistry
    from tokenspeed.storage import Store

    begin = line(
        "turn.started",
        at="2026-11-01T12:00:00+08:00",
        request_id=None,
        data={"is_subagent": False, "model": "auto", "prompt": "private"},
    )
    child = line("turn.started", at="2026-11-01T12:00:00+08:00", data={"is_subagent": True})
    end = line(
        "turn.finished", data={"reason": "end_turn", "output_tokens": 0, "duration_ms": 1777}
    )
    logfile(tmp_path, name="other.jsonl").write_bytes(child + b"\n" + end + b"\n")
    reader, events = read(tmp_path, begin, *([b'{"type":"hook.finished"}'] * 12000), end)
    assert len(events) == 2 and "private" not in repr(events)
    assert not reader.scan()
    registry = ConversationRegistry(Store(tmp_path / "store"))
    registry.ingest(events)
    (turn,) = registry.snapshot()
    assert turn["duration_ms"] == 2000 and not turn["call_count"]
    assert turn["avg_tps"] is None and turn["output_tokens"] is None
    assert turn["models"] == ["auto"] and turn["status"] == "completed"
    assert reader.snapshot()["capabilities"] == ["turn_timing"]


def test_qoder_project_usage_enriches_placeholder_through_attachment_chain(tmp_path):
    from tokenspeed.agents import AgentRegistry
    from tokenspeed.conversations import ConversationRegistry
    from tokenspeed.storage import Store

    reader, first = read(tmp_path, start(), line())
    assert first[0]["input_tokens"] is None
    path = tmp_path / ".qoder-cn/projects/project/session-private.jsonl"
    path.parent.mkdir(parents=True)

    def entry(kind, uid, parent, **extra):
        return dict(
            type=kind,
            uuid=uid,
            parentUuid=parent,
            sessionId=path.stem,
            isSidechain=False,
            timestamp="2026-11-01T04:00:02Z",
            **extra,
        )

    usage = dict(
        input_tokens=29236,
        output_tokens=3,
        cache_read_input_tokens=0,
        cache_creation_input_tokens=0,
        request_id="request-private",
    )
    message = dict(
        role="assistant",
        model="step-5-preview",
        stop_reason="end_turn",
        usage=usage,
        content="PRIVATE_BODY",
    )
    answer = entry("assistant", "a", "att", message=message)
    rows = [
        entry("user", "u", None, promptId="turn-private"),
        entry("attachment", "att", "u"),
        dict(answer, isSidechain=True),
        dict(answer, parentUuid="orphan"),
        answer,
        answer,
    ]
    path.write_text("".join(json.dumps(item) + "\n" for item in rows))
    extra = reader.scan()
    assert len(extra) == 1 and reader.scan() == []
    assert extra[0]["id"] == first[0]["id"] and extra[0]["turn_id"] == first[0]["turn_id"]
    assert "PRIVATE_BODY" not in json.dumps(extra)
    store = Store(tmp_path / "db")
    try:
        agents = AgentRegistry(store)
        history = ConversationRegistry(store)
        for batch in [first, extra, first]:
            agents.ingest(batch)
            history.ingest(batch)
        (summary,) = history.snapshot()
        assert summary["call_count"] == 1 and summary["total_tokens"] == 29239
        assert summary["duration_ms"] == 2000
        (session,) = agents.snapshot()["sessions"]
        assert session["request_count"] == 1 and session["output_tokens"] == 3
    finally:
        store.close()
