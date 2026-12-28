import json
import plistlib
import sqlite3

from tokenspeed.cursor import CursorMonitor, project_cursor_turns

START = "2026-11-01T04:00:00+00:00"
NEXT = "2026-11-01T04:01:00+00:00"


def human(bubble="human-1", timestamp=START, **extra):
    return {"bubbleId": bubble, "type": 1, "createdAt": timestamp, **extra}


def ai(bubble="ai-1", **extra):
    return {"bubbleId": bubble, "type": 2, "createdAt": START, **extra}


def database(home):
    path = home / "Library/Application Support/Cursor/User/globalStorage/state.vscdb"
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE IF NOT EXISTS cursorDiskKV (key TEXT PRIMARY KEY, value BLOB)")
    return path, connection


def put(connection, key, value):
    connection.execute(
        "INSERT OR REPLACE INTO cursorDiskKV VALUES (?, ?)", (key, json.dumps(value))
    )
    connection.commit()


def composer(connection, headers, *, composer_id="composer-1", status="completed", chunks=False):
    metadata = {
        "composerId": composer_id,
        "status": status,
        "createdAt": 1793505600000,
        "lastUpdatedAt": 1793505601000,
        "fullConversationHeadersOnly": headers,
        "text": "PRIVATE_PROMPT_CANARY",
        "apiKey": "PRIVATE_CREDENTIAL_CANARY",
        "usageData": {"inputTokens": 9999, "outputTokens": 9999},
    }
    if chunks:
        metadata["fullConversationHeadersOnly"] = []
        metadata["headerLog"] = {"chunkCount": 1, "count": len(headers)}
        put(connection, f"composerConvHeaders:{composer_id}:000000", headers)
    put(connection, "composerData:" + composer_id, metadata)


def monitor(home):
    return CursorMonitor(home=home, app_paths=())


def test_each_native_human_turn_remains_independent_without_counting_ai_fragments():
    records = project_cursor_turns(
        {"composerId": "session", "status": "completed"},
        [
            human(),
            ai(),
            ai("tool", completedAtMs=1793505601000),
            human("human-2", NEXT),
            ai("reply-2"),
        ],
        "3.27.22",
    )
    assert len(records) == 2
    assert len({event["turn_id"] for event in records}) == 2
    assert len({event["session_id"] for event in records}) == 1
    assert all(event["kind"] == "conversation_boundary" for event in records)
    assert all(event["event"] is None for event in records)
    assert records[0]["status"] == "incomplete"
    assert records[1]["status"] == "completed"
    other = project_cursor_turns({"composerId": "other"}, [human()])[0]
    assert other["turn_id"] != records[0]["turn_id"]
    assert other["session_id"] != records[0]["session_id"]


def test_fragment_clocks_thinking_and_native_placeholder_counts_never_become_turn_speed():
    records = project_cursor_turns(
        {"composerId": "session", "status": "completed"},
        [
            human(),
            ai(
                startedAtMs=1793505600000,
                completedAtMs=1793505601000,
                thinkingDurationMs=1000,
                turnDurationMs=1000,
                tokenCount={"inputTokens": 0, "outputTokens": 0},
            ),
        ],
    )
    event = records[0]
    assert event["duration_ms"] is None
    assert event["duration_scope"] is None
    assert event["timing_source"] == "unavailable"
    assert event["input_tokens"] is event["output_tokens"] is event["total_tokens"] is None
    assert event["avg_tps"] is None
    assert "end_time" not in event
    assert event["timestamp"] == START


def test_sqlite_projection_discards_prompts_credentials_tool_paths_and_drafts(tmp_path):
    path, db = database(tmp_path)
    headers = [
        human(),
        ai(
            grouping={
                "textPreview": "PRIVATE_OUTPUT_CANARY",
                "toolDisplayPath": "PRIVATE_PATH_CANARY",
                "routedModelLabel": "actual-model",
                "turnDurationMs": 1000,
            }
        ),
    ]
    composer(db, headers, chunks=True)
    put(db, "secret:credential", {"apiKey": "PRIVATE_CREDENTIAL_CANARY"})
    db.close()
    before = path.stat().st_mtime_ns
    reader = monitor(tmp_path)
    records = reader.scan()
    assert len(records) == 1
    assert records[0]["model"] == "actual-model"
    raw = json.dumps(records) + json.dumps(reader.snapshot()) + json.dumps(reader.seen)
    assert "PRIVATE_" not in raw
    assert records[0]["output_tokens"] is None
    assert not reader.snapshot()["usage_available"]
    assert not reader.snapshot()["timing_available"]
    assert path.stat().st_mtime_ns == before
    assert reader.scan() == []


def test_inline_legacy_headers_read_only_human_timestamp_not_message_body(tmp_path):
    _, db = database(tmp_path)
    composer(db, [{"bubbleId": "human-1", "type": 1}, ai()])
    put(
        db,
        "bubbleId:composer-1:human-1",
        {
            "createdAt": START,
            "text": "PRIVATE_PROMPT_CANARY",
            "requestId": "private-native-request",
        },
    )
    db.close()
    records = monitor(tmp_path).scan()
    assert len(records) == 1
    assert records[0]["timestamp"] == START
    assert "PRIVATE_" not in json.dumps(records)
    assert "private-native-request" not in json.dumps(records)


def test_active_turn_updates_keep_identity_and_emit_only_changed_safe_metadata(tmp_path):
    _, db = database(tmp_path)
    composer(db, [human(), ai()], status="generating", chunks=True)
    reader = monitor(tmp_path)
    first = reader.scan()
    assert len(first) == 1
    assert first[0]["status"] == "running"
    assert reader.scan() == []
    composer(
        db, [human(), ai(), ai("second-fragment", createdAt=NEXT)], status="completed", chunks=True
    )
    updated = reader.scan()
    assert len(updated) == 1
    assert updated[0]["id"] == first[0]["id"]
    assert updated[0]["turn_id"] == first[0]["turn_id"]
    assert updated[0]["status"] == "completed"
    assert updated[0]["last_seen"] == NEXT
    assert reader.scan() == []
    db.close()


def test_duplicate_headers_empty_drafts_unattributed_ai_and_simulated_humans_add_no_turns():
    metadata = {"composerId": "session", "status": "aborted"}
    assert project_cursor_turns(metadata, [ai()]) == []
    assert project_cursor_turns(metadata, []) == []
    assert project_cursor_turns(metadata, [human(isSimulatedMsg=True), ai()]) == []
    records = project_cursor_turns(metadata, [human(), ai(), human(), ai()])
    assert len(records) == 1
    assert records[0]["status"] == "cancelled"
    assert project_cursor_turns(metadata, [human(timestamp="invalid")]) == []
    assert project_cursor_turns({"composerId": "bad id"}, [human()]) == []


def test_legacy_simulated_user_body_is_not_counted_as_a_user_turn(tmp_path):
    _, db = database(tmp_path)
    composer(db, [human(), ai()])
    put(db, "bubbleId:composer-1:human-1", {"createdAt": START, "isSimulatedMsg": True})
    db.close()
    assert monitor(tmp_path).scan() == []


def test_header_budget_keeps_recent_tail_and_does_not_assign_orphan_fragments(
    tmp_path, monkeypatch
):
    _, db = database(tmp_path)
    composer(db, [human(), ai(), human("human-2", NEXT), ai("latest")], chunks=True)
    db.close()
    monkeypatch.setattr("tokenspeed.cursor.MAX_TOTAL_HEADERS", 2)
    events = monitor(tmp_path).scan()
    assert len(events) == 1
    assert events[0]["timestamp"] == NEXT
    monkeypatch.setattr("tokenspeed.cursor.MAX_TOTAL_HEADERS", 1)
    assert monitor(tmp_path).scan() == []


def test_malformed_and_oversized_storage_rows_are_bounded(tmp_path, monkeypatch):
    _, db = database(tmp_path)
    composer(db, [human()], chunks=True)
    db.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", ("composerData:malformed", "{invalid"))
    db.commit()
    reader = monitor(tmp_path)
    assert len(reader.scan()) == 1
    monkeypatch.setattr("tokenspeed.cursor.MAX_JSON_BYTES", 10)
    assert monitor(tmp_path).scan() == []
    db.close()


def test_disabled_absent_unreadable_and_paused_statuses_are_explicit(tmp_path):
    reader = CursorMonitor(tmp_path, app_paths=(), enabled=False)
    assert reader.scan() == []
    assert reader.snapshot()["status"] == "unavailable"
    reader = monitor(tmp_path)
    assert reader.scan() == []
    assert reader.snapshot()["status"] == "not_installed"
    path, db = database(tmp_path)
    db.close()
    reader = monitor(tmp_path)
    assert reader.snapshot(observing=False)["status"] == "paused"
    path.write_bytes(b"PRIVATE_INVALID_DATABASE_CANARY")
    assert reader.scan() == []
    assert reader.snapshot()["status"] == "unavailable"
    assert "PRIVATE_" not in json.dumps(reader.snapshot())


def test_symlink_database_is_not_read(tmp_path):
    path, db = database(tmp_path)
    composer(db, [human()])
    db.close()
    other = path.with_name("other.sqlite")
    path.rename(other)
    path.symlink_to(other)
    reader = monitor(tmp_path)
    assert reader.scan() == []
    assert reader.snapshot()["status"] == "unavailable"


def test_detects_official_cursor_bundle_without_requiring_database(tmp_path):
    app = tmp_path / "Cursor.app/Contents"
    app.mkdir(parents=True)
    (app / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": "com.todesktop.230313mzl4w4u92",
                "CFBundleShortVersionString": "3.27.22",
            }
        )
    )
    reader = CursorMonitor(tmp_path, app_paths=(app.parent,))
    assert reader.scan() == []
    assert reader.snapshot()["installed"]
    assert reader.snapshot()["version"] == "3.27.22"
    assert reader.snapshot()["status"] == "waiting"


def test_recent_session_budget_does_not_permanently_hide_older_sessions(tmp_path, monkeypatch):
    _, db = database(tmp_path)
    for index in range(8):
        composer(db, [human()], composer_id=f"composer-{index}")
    db.close()
    monkeypatch.setattr("tokenspeed.cursor.MAX_SESSIONS", 4)
    reader = monitor(tmp_path)
    events = []
    for _ in range(4):
        events.extend(reader.scan())
    assert len({event["session_id"] for event in events}) == 8
    assert len(events) == 8


def test_each_human_input_uses_its_own_saved_model_not_current_session_choice(tmp_path):
    _, db = database(tmp_path)
    composer(db, [human(), ai(), human("human-2", NEXT), ai("ai-2")], chunks=True)
    for bubble, model in [("human-1", "grok-4.7"), ("human-2", "claude-opus-5-5")]:
        put(
            db,
            "bubbleId:composer-1:" + bubble,
            {
                "createdAt": START,
                "modelInfo": {"modelName": model},
                "text": "PRIVATE_PROMPT_CANARY",
            },
        )
    db.close()
    events = monitor(tmp_path).scan()
    assert [event["model"] for event in events] == ["grok-4.7", "claude-opus-5-5"]
    assert all(event["output_tokens"] is None and event["duration_ms"] is None for event in events)
    assert "PRIVATE_" not in json.dumps(events)


def test_routed_model_wins_over_auto_and_auto_does_not_invent_a_model():
    records = project_cursor_turns(
        {"composerId": "c"},
        [human(requestedModelName="default"), ai(routedModelLabel="actual-routed")],
    )
    assert records[0]["model"] == "actual-routed"
    auto = project_cursor_turns({"composerId": "c"}, [human(requestedModelName="default")])[0]
    assert auto["model"] == "Auto（实际模型未提供）"
    missing = project_cursor_turns(
        {"composerId": "c", "modelConfig": {"modelName": "current-choice"}}, [human()]
    )[0]
    assert missing["model"] is None


def test_cursor_build_requires_matching_attempt_and_unique_usage(tmp_path):
    molten = tmp_path / "Library/Application Support/Cursor/molten/logs/molten.log"
    daemon = tmp_path / ".grok/agent-host-daemon/daemon.log"
    molten.parent.mkdir(parents=True)
    daemon.parent.mkdir(parents=True)
    row = dict(
        request_id="private-attempt",
        conversation_id="private-topic",
        model_intent="grok-4.7",
        outcome="success",
        duration_ms="3500",
        ttft_ms="2700",
        served_runtime="agent_host_local_loop",
    )
    molten.write_text(
        "2026-11-01T04:00:04Z [engine] info [composer] agent.turn.outcome " + json.dumps(row) + "\n"
    )
    attempt = '2026-11-01T04:00:01Z INFO RunInference attempt opened meta={attemptRequestId: "private-attempt"}\n'
    usage = (
        '2026-11-01T04:00:03Z DEBUG Setting token details for client token ring meta={loop: "local_loop", '
        'action: "userMessageAction", modelName: "grok-4.7", usedTokens: 19154, inputTokens: 19041, '
        "outputTokens: 113, cacheReadTokens: 7552, cacheWriteTokens: 0}\n"
    )
    for raw in (
        usage,
        attempt + usage * 2,
        attempt + attempt.replace("private-attempt", "other") + usage,
        attempt + usage.replace("grok-4.7", "other"),
        attempt + usage.replace("19154", "999"),
    ):
        daemon.write_text(raw)
        assert monitor(tmp_path).scan() == []
    daemon.write_text(attempt * 2 + usage.rstrip())
    reader = monitor(tmp_path)
    assert reader.scan() == []
    with daemon.open("a") as stream:
        stream.write("\n")
    events = reader.scan()
    assert reader.scan() == [] and reader.snapshot()["usage_available"]
    assert "private-" not in json.dumps(events)
    (request,) = [e for e in events if e["kind"] == "request"]
    assert request["input_tokens"] + request["output_tokens"] == 19154
    assert request["cache_read_tokens"] == 7552 and request["turn_ttft_ms"] == 2700
    assert request["match_method"] == "cursor_attempt_window"
    assert [e.get("event") for e in events[:2]] == ["started", "completed"]
