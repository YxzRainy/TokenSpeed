import json
import plistlib
from pathlib import Path

import pytest

from tokenspeed.trae import MAX_LINE_BYTES, TraeMonitor, parse_trae_line


def line(kind="completed", *, session="native-session", user="native-user", second=2, **changes):
    markers = {
        "started": "[StreamDomainService] Stream started ",
        "observed": "[stream-diagnostics][metadata] metadata applied ",
        "completed": "[stream-diagnostics][done] done finalized stream ",
    }
    data = {
        "sessionId": session,
        "userMessageId": user,
        "transformedStatus": "completed",
        "stopType": "complete",
        "contextUserMessageId": user,
        "private": "private prompt and tool output 中文",
    }
    data.update(changes)
    return (
        f"2026-11-01T12:00:{second:02d}.000+08:00 [info] [trae-chat-core] "
        + markers[kind]
        + json.dumps(data, ensure_ascii=False)
    ).encode()


def logfile(home: Path, name="renderer.log"):
    path = home / "Library/Application Support/Trae CN/logs/20261101T120000/window1" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def monitor(home):
    return TraeMonitor(home, app_paths=())


def read(home, *lines):
    logfile(home).write_bytes(b"\n".join(lines) + b"\n")
    reader = monitor(home)
    return reader, reader.scan()


def test_only_confirmed_canonical_turn_publishes_boundaries(tmp_path):
    reader, events = read(
        tmp_path,
        line("started", second=0),
        line("observed", second=1),
        line(),
    )
    assert [event["event"] for event in events] == ["started", None, "completed"]
    assert len({event["turn_id"] for event in events}) == 1
    assert events[-1]["status"] == "completed"
    assert events[0]["timestamp"] == "2026-11-01T04:00:00+00:00"
    assert events[-1]["timestamp"] == "2026-11-01T04:00:02+00:00"
    assert all(event["kind"] == "conversation_boundary" for event in events)
    assert all("output_tokens" not in event and "request_id" not in event for event in events)
    assert reader.snapshot()["capabilities"] == ["native_turns", "turn_timing"]
    assert reader.snapshot()["usage_available"] is False
    assert reader.scan() == []


def test_provisional_start_never_creates_orphan_turn_or_invented_timing(tmp_path):
    reader, events = read(
        tmp_path,
        line("started", user="provisional", second=0),
        line("observed", second=1),
        line(),
    )
    assert [event["event"] for event in events] == [None, "completed"]
    assert len({event["turn_id"] for event in events}) == 1
    assert not reader.snapshot()["timing_available"]
    assert reader.snapshot()["capabilities"] == ["native_turns"]


def test_unconfirmed_stream_start_is_pending_only(tmp_path):
    reader, events = read(tmp_path, line("started", second=0))
    assert events == []
    assert len(reader.pending) == 1
    assert reader.snapshot()["status"] == "waiting"
    assert reader.snapshot()["received"] == 0


def test_missing_start_keeps_canonical_completed_turn_without_timing(tmp_path):
    reader, events = read(tmp_path, line())
    assert len(events) == 1
    assert events[0]["event"] == "completed"
    assert not reader.snapshot()["timing_available"]


def test_sessions_and_user_messages_are_independent(tmp_path):
    _, events = read(
        tmp_path,
        line(session="a", user="same"),
        line(session="b", user="same"),
        line(session="a", user="other"),
    )
    assert len({event["turn_id"] for event in events}) == 3
    assert len({event["session_id"] for event in events}) == 2


def test_identity_hashes_and_allowlist_hide_sensitive_content(tmp_path):
    reader, events = read(tmp_path, line("started", second=0), line())
    serialized = json.dumps(events) + repr(reader.pending) + repr(reader.seen)
    assert all(
        value not in serialized
        for value in ("native-session", "native-user", "private prompt", "tool output", "中文")
    )
    assert "private" not in repr(parse_trae_line(line()))
    event = events[-1]
    assert event["is_root"]
    assert event["thread_id"] == event["session_id"]
    assert event["root_turn_id"] == event["turn_id"]


def test_ambiguous_start_and_reverse_clock_do_not_prove_timing(tmp_path):
    reader, events = read(tmp_path, line("started", second=0), line("started", second=1), line())
    assert [event["event"] for event in events] == ["completed"]
    assert not reader.snapshot()["timing_available"]
    reader, events = read(tmp_path, line("started", second=3), line())
    assert [event["event"] for event in events] == ["completed"]


@pytest.mark.parametrize("status", ["error", "cancelled"])
def test_explicit_terminal_status_survives_without_model_call(tmp_path, status):
    _, events = read(tmp_path, line(transformedStatus=status))
    assert events[0]["status"] == status
    assert events[0]["kind"] == "conversation_boundary"


def test_partial_utf8_rotation_and_deduplication(tmp_path):
    path = logfile(tmp_path)
    complete = line()
    split = complete.index("中文".encode()) + 1
    path.write_bytes(complete[:split])
    reader = monitor(tmp_path)
    assert reader.scan() == []
    with path.open("ab") as stream:
        stream.write(complete[split:] + b"\n")
    assert len(reader.scan()) == 1
    path.rename(path.with_name("renderer.1.log"))
    path.write_bytes(complete + b"\n")
    assert reader.scan() == []


def test_oversized_lines_do_not_block_canonical_turn(tmp_path):
    _, events = read(tmp_path, b"x" * (MAX_LINE_BYTES + 1), line())
    assert len(events) == 1


def test_pending_and_aggregate_read_limits(tmp_path, monkeypatch):
    import tokenspeed.trae as trae

    monkeypatch.setattr(trae, "MAX_PENDING", 2)
    reader, events = read(
        tmp_path,
        line("started", user="one", second=0),
        line("started", user="two", second=0),
        line("started", user="three", second=0),
    )
    assert events == []
    assert len(reader.pending) == 2

    first = line(user="turn-one") + b"\n"
    logfile(tmp_path).write_bytes(first)
    logfile(tmp_path, "renderer.1.log").write_bytes(line(user="turn-two") + b"\n")
    budget = len(first) + 17
    monkeypatch.setattr(trae, "MAX_READ_BYTES", budget)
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
    assert reader.scan() == []


def test_known_log_paths_only_no_symlinks_or_sqlite_reads(tmp_path):
    target = tmp_path / "private.log"
    target.write_bytes(line() + b"\n")
    path = logfile(tmp_path)
    path.symlink_to(target)
    logfile(tmp_path, "database.db").write_bytes(line() + b"\n")
    assert monitor(tmp_path).scan() == []
    path.unlink()
    assert target.read_bytes() == line() + b"\n"


def test_installation_version_pause_and_disabled(tmp_path):
    assert monitor(tmp_path).snapshot()["status"] == "not_installed"
    info = tmp_path / "Trae CN.app/Contents/Info.plist"
    info.parent.mkdir(parents=True)
    info.write_bytes(
        plistlib.dumps(
            {"CFBundleIdentifier": "cn.trae.app", "CFBundleShortVersionString": "3.4.11"}
        )
    )
    reader = TraeMonitor(tmp_path, app_paths=(info.parent.parent,))
    assert reader.snapshot()["installed"]
    assert reader.snapshot()["version"] == "3.4.11"
    assert reader.snapshot(False)["status"] == "paused"
    reader = TraeMonitor(tmp_path, app_paths=(), enabled=False)
    assert reader.scan() == []
    assert reader.snapshot()["status"] == "unavailable"


@pytest.mark.parametrize(
    "payload",
    [
        b"not a log",
        line(user=None),
        line(session="contains prompt"),
        line(contextUserMessageId="different"),
        line(transformedStatus=[]),
        line(transformedStatus="unknown"),
        line(stopType="unknown"),
        line().replace(b"[trae-chat-core]", b"[OtherService]"),
        line().replace(b"+08:00", b""),
    ],
)
def test_malformed_or_unverified_boundaries_are_ignored(payload):
    assert parse_trae_line(payload) is None
