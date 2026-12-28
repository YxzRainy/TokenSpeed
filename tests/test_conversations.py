import json
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from tokenspeed.app import create_app
from tokenspeed.conversations import ConversationRegistry
from tokenspeed.storage import Store


def response(identifier="response-1", **changes):
    return {
        "id": identifier,
        "kind": "response_usage",
        "agent": "codex",
        "source": "codex_local",
        "session_id": "root-thread",
        "thread_id": "root-thread",
        "turn_id": "turn-1",
        "root_turn_id": "turn-1",
        "timestamp": "2026-11-01T01:00:10+00:00",
        "input_tokens": 900,
        "cache_read_tokens": 800,
        "output_tokens": 100,
        "reasoning_tokens": 30,
        "total_tokens": 1000,
        "model": "model-one",
        "prompt": "PRIVATE_PROMPT",
        "raw": "PRIVATE_TOOL_OUTPUT",
        **changes,
    }


def boundary(event="started", **changes):
    return response(
        "boundary-" + event,
        kind="conversation_boundary",
        event=event,
        is_root=True,
        timestamp="2026-11-01T01:00:00+00:00"
        if event == "started"
        else "2026-11-01T01:00:10+00:00",
        **changes,
    )


def codex_turn(session, turn, start, end, total, output, model="model-one"):
    ids = dict(session_id=session, thread_id=session, turn_id=turn, root_turn_id=turn, model=model)
    started = response(
        f"{turn}-start",
        kind="conversation_boundary",
        event="started",
        is_root=True,
        timestamp=start,
        **ids,
    )
    call = response(
        f"{turn}-call",
        timestamp=end or start,
        input_tokens=total - (output or 0),
        output_tokens=output,
        total_tokens=total,
        **ids,
    )
    if end is None:
        return [started, call]
    completed = response(
        f"{turn}-end",
        kind="conversation_boundary",
        event="completed",
        is_root=True,
        timestamp=end,
        **ids,
    )
    return [started, call, completed]


def test_speed_baseline_matches_tier_and_model_before_paging_and_weights_turns_equally(tmp_path):
    def turn(name, minute, rate, tier="fast", *, model="a", seconds=1):
        start = datetime(2026, 11, 1, 1, minute, tzinfo=UTC)
        end = (start + timedelta(seconds=seconds)).isoformat() if seconds else None
        events = codex_turn(name, name, start.isoformat(), end, 10000, rate * seconds, model)
        events[0]["service_tier"] = tier
        return events

    store = Store(tmp_path)
    try:
        registry = ConversationRegistry(store)
        samples = [turn(str(n), n, n, seconds=n) for n in range(1, 12)]
        wrong_tier = turn("mixed", 14, 900)
        wrong_tier[0]["service_tier_mixed"] = True
        cancelled = turn("cancelled", 14, 900)
        cancelled[-1]["status"] = "cancelled"
        incomplete = turn("partial", 15, 900)
        incomplete[1]["output_tokens"] = None
        target = turn("target", 18, 25, "priority", seconds=30)
        registry.ingest(
            [
                *target,
                *turn("unknown", 12, 900, None),
                *turn("standard", 12, 900, "default"),
                *turn("other", 13, 900, model="b"),
                *wrong_tier,
                *cancelled,
                *incomplete,
                *turn("running", 16, 900, seconds=0),
                *turn("overlap", 17, 45, seconds=75),
                *(event for events in reversed(samples) for event in events),
                *(
                    response(
                        f"unrelated-{i}",
                        root_turn_id=f"unrelated-{i}",
                        timestamp="2026-11-01T01:16:00Z",
                    )
                    for i in range(205)
                ),
            ]
        )
        state = registry.dashboard_snapshot(compact=True)
        expected = {"turn_count": 10, "avg_tps": 6.5}  # Rates 2 through 11.
        assert state["conversations"][0]["speed_baseline"] == expected
        assert not any(row["root_turn_id"] == "11" for row in state["conversations"])
        assert registry.snapshot("codex", "target", limit=1)[0]["speed_baseline"] == expected
        assert registry.snapshot("codex", "2")[0]["speed_baseline"] == {
            "turn_count": 1,
            "avg_tps": 1,
        }
        for session in ("1", "unknown", "mixed", "standard", "other"):
            assert registry.snapshot("codex", session)[0]["speed_baseline"] is None
        # Late history updates replace the oldest entry without counting replays.
        new = turn("late", 12, 22)
        registry.ingest(new)
        registry.ingest(new)
        assert registry.snapshot("codex", "target")[0]["speed_baseline"] == {
            "turn_count": 10,
            "avg_tps": 8.5,
        }
    finally:
        store.close()


def test_speed_baseline_uses_root_model_for_approvals_and_handles_zero_and_live(tmp_path):
    store = Store(tmp_path)
    try:
        registry = ConversationRegistry(store)

        def sample(name, minute, output):
            start = f"2026-11-01T00:0{minute}:00Z"
            end = f"2026-11-01T00:0{minute}:10Z" if name != "live" else None
            events = codex_turn("s", name, start, end, 200, output)
            events[0]["service_tier"] = "default"
            return events

        registry.ingest(
            [
                *sample("zero", 0, 0),
                *sample("review", 1, 80),
                response(
                    "reviewer",
                    session_id="s",
                    root_turn_id="review",
                    thread_id="auto",
                    model="codex-auto-review",
                    output_tokens=20,
                    timestamp="2026-11-01T00:01:09Z",
                ),
                *sample("mixed", 2, 500),
                response(
                    "other-model",
                    session_id="s",
                    thread_id="s",
                    root_turn_id="mixed",
                    turn_id="mixed",
                    model="different",
                    timestamp="2026-11-01T00:02:09Z",
                ),
                *sample("live", 3, 40),
            ]
        )
        rows = {r["root_turn_id"]: r for r in registry.snapshot("codex", compact=True)}
        assert rows["review"]["speed_baseline"] == {"turn_count": 1, "avg_tps": 0}
        assert rows["mixed"]["speed_baseline"] is None
        assert rows["live"]["speed_baseline"] == {"turn_count": 2, "avg_tps": 5}
    finally:
        store.close()


def local_sample(agent, name, start, *, rate=10, seconds=1, model="shared", effort=None):
    when = datetime(2026, 12, 1, tzinfo=UTC) + timedelta(seconds=start)
    end = (when + timedelta(seconds=seconds)).isoformat()
    fields = dict(
        agent=agent,
        source=agent + "_local",
        session_id=name,
        thread_id=name,
        turn_id=name,
        model=model,
    )
    request = response(
        name,
        kind="request",
        timestamp=when.isoformat(),
        end_time=end,
        duration_scope="request",
        duration_ms=seconds * 1000,
        output_tokens=rate * seconds,
        request_effort=effort,
        request_effort_at=when.isoformat(),
        **fields,
    )
    if agent in {"workbuddy", "kimi"}:
        return [request]
    if agent == "lmstudio":
        request["timestamp"] = end
        return [
            response(
                name + "-seen",
                kind="conversation_boundary",
                is_root=True,
                timestamp=when.isoformat(),
                **fields,
            ),
            request,
        ]
    events = codex_turn(name, name, when.isoformat(), end, 1000, rate * seconds, model)
    events[1] = request
    return [dict(item, **fields) for item in events]


@pytest.mark.parametrize(
    "agent",
    [
        "qoder",
        "cursor",
        "opencode",
        "zcode",
        "minimax",
        "deepseek",
        "workbuddy",
        "kimi",
        "lmstudio",
    ],
)
def test_local_speed_uses_ten_earlier_samples_across_sessions_only(tmp_path, agent):
    store = Store(tmp_path)
    try:
        registry = ConversationRegistry(store)
        samples = []
        for i in range(1, 13):
            samples.extend(local_sample(agent, str(i), i * 10, rate=i, seconds=i % 3 + 1))
        samples.extend(local_sample(agent, "target", 150, rate=50))
        samples.extend(local_sample(agent, "overlap", 145, seconds=8, rate=60))
        samples.extend(local_sample(agent, "wrong", 140, model="other", rate=30))
        samples.extend(local_sample("zcode" if agent == "kimi" else "kimi", "other", 130, rate=20))
        error = local_sample(agent, "failed", 131, rate=80)
        next(call for call in error if call["kind"] == "request")["status"] = "error"
        registry.ingest(samples + error)
        expected = {"turn_count": 10, "avg_tps": 7.5}
        row = registry.snapshot(agent, "target", compact=True)[0]
        assert row["calls"] == []
        assert row["speed_baseline"] == expected
        latest = registry.dashboard_snapshot(compact=True)["latest_speeds"][agent]
        assert latest["id"] == row["id"] and latest["speed_baseline"] == expected
        assert registry.snapshot(agent, "1")[0]["speed_baseline"] is None
        # A late arrival changes the comparison immediately, even on a pinned page.
        late = local_sample(agent, "late", 148, seconds=2, rate=33)
        registry.ingest(late)
        registry.ingest(late)
        assert registry.snapshot(agent, "target")[0]["speed_baseline"] == {
            "turn_count": 10,
            "avg_tps": 10.5,
        }
        assert ConversationRegistry(store).snapshot(agent, "target")[0]["speed_baseline"] == {
            "turn_count": 10,
            "avg_tps": 10.5,
        }
    finally:
        store.close()


def test_observed_baseline_separates_effort_and_uses_union_without_inventing_a_task_end(tmp_path):
    store = Store(tmp_path)
    try:
        registry = ConversationRegistry(store)
        first = local_sample("workbuddy", "first", 0, seconds=10, rate=12, effort="high")
        second = local_sample("workbuddy", "first", 5, seconds=10, rate=18, effort="high")
        second[0]["id"] = "second"
        registry.ingest(
            first
            + second
            + local_sample("workbuddy", "different", 16, effort="max")
            + local_sample("workbuddy", "missing", 17)
            + local_sample("workbuddy", "target", 18, effort="high")
        )
        row = registry.snapshot("workbuddy", "target")[0]
        assert row["speed_baseline"] == {"turn_count": 1, "avg_tps": 20}
        assert row["status"] == "incomplete"
        assert row["started_at"] is None and row["end_time"] is None
        registry.ingest([dict(second[0], request_effort="max")])
        assert registry.snapshot("workbuddy", "target")[0]["speed_baseline"] is None
    finally:
        store.close()


def test_no_crossing_between_whole_turn_and_call_timing_or_single_stamp_self_match(tmp_path):
    store = Store(tmp_path)
    try:
        registry = ConversationRegistry(store)
        registry.ingest(local_sample("qoder", "call-only", 0)[1:2])
        registry.ingest(local_sample("qoder", "full", 4))
        assert registry.snapshot("qoder", "full")[0]["speed_baseline"] is None
        registry.ingest(local_sample("lmstudio", "a", 0)[1:])
        registry.ingest(local_sample("lmstudio", "b", 0)[1:])
        assert registry.snapshot("lmstudio", "a")[0]["speed_baseline"] is None
        registry.ingest(local_sample("lmstudio", "c", 2))
        assert registry.snapshot("lmstudio", "c")[0]["speed_baseline"]["turn_count"] == 2
    finally:
        store.close()


def test_codex_token_window_uses_recent_completed_turns_across_sessions(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        registry = client.app.state.conversations
        registry.ingest(
            [
                *codex_turn(
                    "older",
                    "older",
                    "2026-11-01T00:00:00Z",
                    "2026-11-01T00:00:30Z",
                    70_000_000,
                    999,
                ),
                *codex_turn(
                    "a", "first", "2026-11-01T01:00:00Z", "2026-11-01T01:01:00Z", 60_000_000, 1800
                ),
                *codex_turn(
                    "b", "second", "2026-11-01T01:00:05Z", "2026-11-01T01:00:25Z", 80_000_000, 1600
                ),
                *codex_turn(
                    "a", "missing", "2026-11-01T01:00:25Z", "2026-11-01T01:00:40Z", 90_000_000, None
                ),
                *codex_turn("a", "running", "2026-11-01T01:01:15Z", None, 90_000_000, 900),
                response(
                    "qoder",
                    kind="request",
                    agent="qoder",
                    source="qoder_local",
                    timestamp="2026-11-01T01:02:00Z",
                    end_time="2026-11-01T01:02:10Z",
                    duration_ms=10_000,
                    duration_scope="request",
                    input_tokens=110_000_000,
                ),
            ]
        )
        summary = client.get("/api/agents").json()["codex_token_window"]
        assert [p["avg_tps"] for p in summary.pop("chart")] == [80, 30]
        assert summary.pop("tier_counts") == {"unknown": 2}
        # The last completed turn counts in full. The preceding eligible turn
        # contributes half its output and time to the remaining 40M tokens.
        assert summary == {
            "target_tokens": 100_000_000,
            "total_tokens": 100_000_000,
            "output_tokens": 2600,
            "duration_ms": 70_000,
            "avg_tps": 37.143,
            "turn_count": 2,
            "session_count": 2,
            "skipped_turns": 1,
            "start_time": "2026-11-01T01:00:00+00:00",
            "end_time": "2026-11-01T01:01:00+00:00",
            "estimated": True,
        }


def test_codex_today_counts_each_response_once_across_midnight_models_and_pages(tmp_path):
    start = datetime(2026, 12, 13)

    def at(seconds):
        return (start + timedelta(seconds=seconds)).astimezone(UTC).isoformat()

    store = Store(tmp_path)
    try:
        registry = ConversationRegistry(store)
        events = [
            response("yesterday", timestamp=at(-1)),
            response("tomorrow", timestamp=at(86400)),
            response("child", timestamp=at(0), thread_id="child", model="model-two"),
            response("unknown", timestamp=at(10), total_tokens=None, input_tokens=None),
            *[response(str(i), timestamp=at(86399), root_turn_id=str(i)) for i in range(201)],
        ]
        registry.ingest(events)
        registry.ingest(events[::-1])
        today = registry.codex_daily_usage(date(2026, 12, 13))
        assert today["response_count"] == 203
        assert today["turn_count"] == 202
        assert today["missing_totals"] == 1
        assert today["total_tokens"] == 202000
        assert today["cache_read_tokens"] == 202 * 800 + 800
        assert [row["total_tokens"] for row in today["models"]] == [201000, 1000]
        assert registry.codex_daily_usage(date(2026, 12, 15))["total_tokens"] is None
    finally:
        store.close()


def test_codex_token_window_can_use_complete_turns_beyond_visible_history(tmp_path):
    store = Store(tmp_path)
    try:
        registry = ConversationRegistry(store)
        registry.ingest(
            [
                *codex_turn(
                    "past", "known", "2026-11-01T00:00:00Z", "2026-11-01T00:00:30Z", 3_000_000, 600
                ),
                *(
                    response(f"new-{i}", turn_id=f"new-{i}", root_turn_id=f"new-{i}")
                    for i in range(200)
                ),
            ]
        )
        snapshot = registry.dashboard_snapshot()
        assert len(snapshot["conversations"]) == 200
        assert all(turn["session_id"] != "past" for turn in snapshot["conversations"])
        usage = snapshot["codex_token_window"]
        assert (usage["total_tokens"], usage["output_tokens"], usage["avg_tps"]) == (
            3_000_000,
            600,
            20,
        )
        assert usage["turn_count"] == 1
        assert not usage["estimated"]
        assert snapshot["codex_models"] == [{"id": "model-one", "token_window": usage}]
    finally:
        store.close()


def test_fast_speed_filters_before_pagination_and_token_budget(tmp_path):
    def turn(name, tier, minute, seconds, tokens, output, model="model-one"):
        start = datetime(2026, 11, 1, 1, minute, tzinfo=UTC)
        end = (start + timedelta(seconds=seconds)).isoformat() if seconds else None
        events = codex_turn(name, name, start.isoformat(), end, tokens, output, model)
        events[0]["service_tier"] = tier
        return events

    store = Store(tmp_path)
    try:
        registry = ConversationRegistry(store)
        registry.ingest(
            [
                *turn("old", "priority", 0, 30, 80_000_000, 1500),
                *turn("fast", "fast", 1, 10, 60_000_000, 200, "model-two"),
                *turn("standard", "default", 2, 1, 100_000_000, 9000),
                *turn("unknown", None, 3, 1, 100_000_000, 8000),
                *turn("ultra", "ultrafast", 4, 1, 100_000_000, 7000),
                *turn("missing", "fast", 5, 1, 60_000_000, None),
                *turn("live", "priority", 6, None, 100_000_000, 3000),
            ]
        )
        state = registry.dashboard_snapshot(compact=True)
        assert state["codex_token_window"]["avg_tps"] == 7000
        assert state["codex_token_window"]["tier_counts"] == {"ultrafast": 1}
        assert state["codex_ultrafast"]["token_window"]["avg_tps"] == 7000
        assert state["codex_standard"]["token_window"]["avg_tps"] == 9000
        assert state["codex_standard"]["token_window"]["tier_counts"] == {"standard": 1}
        fast = state["codex_fast"]
        assert fast["older"] == []
        usage = fast["token_window"]
        assert usage["turn_count"] == usage["session_count"] == 2
        assert usage["estimated"] and usage["skipped_turns"] == 1
        assert usage["total_tokens"] == 100_000_000
        assert usage["output_tokens"] == 950 and usage["duration_ms"] == 25000
        assert usage["avg_tps"] == 38
        assert usage["tier_counts"] == {"fast": 2}
        assert [p["avg_tps"] for p in usage["chart"]] == [50, 20]
        speeds = {row["id"]: row["token_window"]["avg_tps"] for row in fast["models"]}
        assert speeds == {"model-one": 50, "model-two": 20}
        registry.ingest(
            [
                response(f"other-{i}", root_turn_id=str(i), timestamp="2026-11-01T02:00:00Z")
                for i in range(201)
            ]
        )
        older = registry.dashboard_snapshot(compact=True)["codex_fast"]
        assert older["token_window"] == usage
        assert {"old", "fast"} <= {item["root_turn_id"] for item in older["older"]}
        assert all(not item["calls"] for item in older["older"])
        assert registry.dashboard_snapshot()["codex_standard"] == {
            **state["codex_standard"],
            "older": [next(t for t in state["conversations"] if t["root_turn_id"] == "standard")],
        }
    finally:
        store.close()


def test_fast_speed_uses_root_tier_and_keeps_mixed_turns_out_of_model_windows(tmp_path):
    store = Store(tmp_path)
    try:
        registry = ConversationRegistry(store)
        registry.ingest(
            [
                boundary(),
                boundary("completed"),
                response(),
                boundary(
                    "started", thread_id="child", turn_id="child-turn", service_tier="priority"
                )
                | {"id": "child-start"},
                response("child", thread_id="child", turn_id="child-turn", model="model-two"),
            ]
        )
        assert registry.dashboard_snapshot()["codex_fast"]["token_window"]["turn_count"] == 0
        registry.ingest([boundary(service_tier="priority")])
        fast = registry.dashboard_snapshot()["codex_fast"]
        assert fast["token_window"]["avg_tps"] == 20
        assert not fast["models"]
        registry.ingest([boundary(service_tier="default")])
        assert registry.dashboard_snapshot()["codex_fast"]["token_window"]["turn_count"] == 0
        assert registry.dashboard_snapshot()["codex_standard"]["token_window"]["turn_count"] == 0
        assert registry.dashboard_snapshot()["codex_token_window"]["tier_counts"] == {"mixed": 1}
    finally:
        store.close()


def test_all_and_fast_can_match_without_relabeling_older_standard_or_unknown(tmp_path):
    store = Store(tmp_path)
    try:
        registry = ConversationRegistry(store)
        for minute, tier in enumerate(("default", None, "priority", "fast")):
            name = f"turn-{minute}"
            start = datetime(2026, 12, 27, 1, minute, tzinfo=UTC)
            events = codex_turn(
                "one",
                name,
                start.isoformat(),
                (start + timedelta(seconds=10)).isoformat(),
                60_000_000,
                [500, 800, 250, 100][minute],
            )
            events[0].update(service_tier=tier, reasoning_effort="max")
            registry.ingest(events)

        state = registry.dashboard_snapshot(compact=True)
        usage = state["codex_token_window"]
        assert usage == state["codex_fast"]["token_window"]
        assert usage["tier_counts"] == {"fast": 2}
        standard = state["codex_standard"]["models"][0]["token_window"]
        assert standard["turn_count"] == 1 and standard["avg_tps"] == 50
        assert standard["end_time"] < usage["start_time"]
        assert state["codex_ultrafast"]["token_window"]["avg_tps"] is None
    finally:
        store.close()


def test_codex_model_filter_uses_its_own_window_and_pages_across_sessions(tmp_path):
    with TestClient(create_app(tmp_path, codex_home=tmp_path)) as client:
        client.app.state.conversations.ingest(
            [
                *codex_turn(
                    "a", "older", "2026-11-01T00:00:00Z", "2026-11-01T00:00:20Z", 80_000_000, 800
                ),
                *codex_turn(
                    "b", "newer", "2026-11-01T00:01:00Z", "2026-11-01T00:01:10Z", 60_000_000, 600
                ),
                *codex_turn(
                    "a", "mixed", "2026-11-01T00:02:00Z", "2026-11-01T00:02:10Z", 50_000_000, 500
                ),
                response(
                    "child",
                    session_id="a",
                    thread_id="child-thread",
                    turn_id="child-turn",
                    root_turn_id="mixed",
                    timestamp="2026-11-01T00:02:09Z",
                    model="model-child",
                ),
                *codex_turn(
                    "a", "unknown", "2026-11-01T00:03:00Z", "2026-11-01T00:03:10Z", 50_000_000, 500
                ),
                response(
                    "unknown-child",
                    session_id="a",
                    thread_id="unknown-thread",
                    turn_id="unknown-child",
                    root_turn_id="unknown",
                    timestamp="2026-11-01T00:03:09Z",
                    model=None,
                ),
                *codex_turn(
                    "a",
                    "other",
                    "2026-11-01T00:04:00Z",
                    "2026-11-01T00:04:10Z",
                    70_000_000,
                    1400,
                    model="model-two",
                ),
            ]
        )
        snapshot = client.get("/api/agents").json()
        models = {item["id"]: item["token_window"] for item in snapshot["codex_models"]}
        assert list(models) == ["model-two", "model-one", "model-child"]
        assert models["model-child"]["turn_count"] == 0
        assert models["model-two"]["total_tokens"] == 70_000_000
        usage = models["model-one"]
        assert (usage["total_tokens"], usage["output_tokens"], usage["duration_ms"]) == (
            100_000_000,
            1000,
            20_000,
        )
        assert (usage["avg_tps"], usage["session_count"], usage["estimated"]) == (50, 2, True)

        url = "/api/agents/conversations"
        query = {"agent": "codex", "model": "model-one", "limit": 1}
        page = client.get(url, params=query).json()
        assert [item["root_turn_id"] for item in page["conversations"]] == ["newer"]
        older = client.get(url, params={**query, "before": page["next_cursor"]}).json()
        assert [item["root_turn_id"] for item in older["conversations"]] == ["older"]
        assert older["next_cursor"] is None
        pinned = client.get(url, params={**query, "session_id": "a"}).json()
        assert [item["root_turn_id"] for item in pinned["conversations"]] == ["older"]
        unfiltered = client.get(url, params={"agent": "codex", "session_id": "a"}).json()
        assert [item["root_turn_id"] for item in unfiltered["conversations"]] == [
            "other",
            "unknown",
            "mixed",
            "older",
        ]


def test_whole_turn_and_subagents_use_output_over_wall_time_without_cache_double_count(tmp_path):
    store = Store(tmp_path)
    registry = ConversationRegistry(store)
    records = [
        boundary(),
        boundary("completed"),
        response(),
        response(
            "child",
            thread_id="child-thread",
            turn_id="child-turn",
            output_tokens=900,
            total_tokens=1800,
        ),
    ]
    registry.ingest(records + records)
    summary = registry.snapshot()[0]
    assert summary["call_count"] == 2
    assert summary["subagent_count"] == 1
    assert summary["total_tokens"] == 2800
    assert summary["input_tokens"] == 1800
    assert summary["cache_read_tokens"] == 1600
    assert summary["uncached_input_tokens"] == 200
    assert summary["duration_ms"] == 10000
    assert summary["output_tokens"] == 1000
    assert summary["avg_tps"] == 100
    assert summary["boundary_complete"]
    assert summary["status"] == "completed"
    assert "PRIVATE" not in json.dumps(summary)
    assert "PRIVATE" not in json.dumps(store.list("conversation_call"))
    assert ConversationRegistry(store).snapshot() == registry.snapshot()
    store.close()


def test_sessions_turns_and_child_boundaries_are_strictly_separate(tmp_path):
    store = Store(tmp_path)
    registry = ConversationRegistry(store)
    registry.ingest(
        [
            response(),
            response("next", turn_id="turn-2", root_turn_id="turn-2"),
            response("other", session_id="other-thread", thread_id="other-thread"),
        ]
    )
    assert len(registry.snapshot()) == 3
    registry.ingest(
        [
            boundary(thread_id="child", turn_id="child-turn"),
            boundary("completed", thread_id="child", turn_id="child-turn"),
        ]
    )
    first = next(
        c
        for c in registry.snapshot()
        if c["session_id"] == "root-thread" and c["root_turn_id"] == "turn-1"
    )
    assert first["duration_ms"] is None
    assert first["avg_tps"] is None
    store.close()


def test_partial_backfill_requires_explicit_complete_coverage(tmp_path):
    store = Store(tmp_path)
    registry = ConversationRegistry(store)
    registry.ingest([boundary(), boundary("completed"), response(history_partial=True)])
    assert not registry.snapshot()[0]["usage_complete"]
    assert registry.snapshot()[0]["avg_tps"] is None
    registry.ingest([response("coverage", kind="conversation_coverage", history_complete=True)])
    assert registry.snapshot()[0]["usage_complete"]
    assert registry.snapshot()[0]["avg_tps"] == 10
    store.close()


def test_known_child_must_arrive_before_a_turn_is_reported_as_complete_usage(tmp_path):
    store = Store(tmp_path)
    registry = ConversationRegistry(store)
    registry.ingest(
        [
            boundary(),
            boundary("completed"),
            response(),
            response("dependency", kind="conversation_dependency", child_thread_id="missing-child"),
        ]
    )
    summary = registry.snapshot()[0]
    assert summary["total_tokens"] == 1000
    assert not summary["usage_complete"]
    assert summary["avg_tps"] is None
    registry.ingest([response("child", thread_id="missing-child", turn_id="child-turn")])
    assert registry.snapshot()[0]["usage_complete"]
    assert registry.snapshot()[0]["avg_tps"] == 20
    store.close()


@pytest.mark.parametrize("agent", ["workbuddy", "qoder"])
def test_local_parallel_call_intervals_use_union_and_known_turn_id(tmp_path, agent):
    store = Store(tmp_path)
    registry = ConversationRegistry(store)
    base = dict(
        kind="request",
        agent=agent,
        source=agent + "_local",
        duration_scope="request",
        duration_ms=10000,
        root_turn_id=None,
    )
    registry.ingest(
        [
            response(
                "w1",
                timestamp="2026-11-01T01:00:00+00:00",
                end_time="2026-11-01T01:00:10+00:00",
                **base,
            ),
            response(
                "w2",
                timestamp="2026-11-01T01:00:05+00:00",
                end_time="2026-11-01T01:00:15+00:00",
                **base,
            ),
            response("no-turn", turn_id=None, **base),
        ]
    )
    summary = registry.snapshot()[0]
    assert len(registry.snapshot()) == 1
    assert summary["call_count"] == 2
    assert summary["duration_scope"] == "observed_calls"
    assert summary["duration_ms"] == 15000
    assert summary["avg_tps"] == 13.333
    assert not summary["boundary_complete"]
    store.close()


def test_missing_usage_failure_and_invalid_timing_never_get_complete_speed(tmp_path):
    store = Store(tmp_path)
    registry = ConversationRegistry(store)
    registry.ingest(
        [boundary(), boundary("completed"), response(output_tokens=None, total_tokens=None)]
    )
    assert registry.snapshot()[0]["avg_tps"] is None
    assert not registry.snapshot()[0]["usage_complete"]
    registry.ingest([response(status="error")])
    assert registry.snapshot()[0]["status"] == "error"
    assert registry.snapshot()[0]["avg_tps"] is None
    store.close()


def test_child_thread_checkpoint_detects_an_entire_missing_earlier_turn(tmp_path):
    store = Store(tmp_path)
    registry = ConversationRegistry(store)
    registry.ingest(
        [
            boundary(),
            boundary("completed"),
            response(),
            response(
                "child-later",
                thread_id="child",
                turn_id="child-turn-2",
                thread_input_tokens=1800,
                thread_output_tokens=200,
            ),
        ]
    )
    assert not registry.snapshot()[0]["usage_complete"]
    assert registry.snapshot()[0]["avg_tps"] is None
    registry.ingest(
        [
            response(
                "child-earlier",
                thread_id="child",
                turn_id="child-turn-1",
                thread_input_tokens=900,
                thread_output_tokens=100,
            )
        ]
    )
    summary = registry.snapshot()[0]
    assert summary["usage_complete"]
    assert summary["input_tokens"] == 2700
    assert summary["output_tokens"] == 300
    assert summary["avg_tps"] == 30
    store.close()


def test_compact_live_list_is_independent_of_page_and_waits_for_real_usage(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        registry = client.app.state.conversations
        now = datetime.now(UTC)
        start = (now - timedelta(seconds=100)).isoformat()
        first, call, end = codex_turn("a", "one", start, now.isoformat(), 120, 50)
        registry.ingest([first])
        registry.ingest(codex_turn("b", "two", start, None, 100, 30))
        registry.ingest(codex_turn("c", "three", start, None, 100, 40))
        registry.ingest(
            [
                response(
                    f"extra-{i}", session_id="other", root_turn_id=str(i), timestamp=now.isoformat()
                )
                for i in range(201)
            ]
        )

        def overview():
            return client.get("/api/agents?compact=true").json()

        initial = overview()
        assert len(initial["conversations"]) == 200
        assert all(turn["session_id"] == "other" for turn in initial["conversations"])
        live = {turn["session_id"]: turn for turn in initial["codex_live"]}
        assert set(live) == {"a", "b", "c"}
        assert live["a"]["call_count"] == 0 and live["a"]["avg_tps"] is None
        assert live["b"]["call_count"] == 1 and live["b"]["calls"] == []
        assert "_calls" not in str(live) and "_contexts" not in str(live)
        registry.ingest([call, call])
        updated = overview()
        assert (
            updated["codex_today"]["response_count"] == initial["codex_today"]["response_count"] + 1
        )
        assert (
            updated["codex_today"]["total_tokens"] == initial["codex_today"]["total_tokens"] + 120
        )
        assert next(t for t in updated["codex_live"] if t["session_id"] == "a")["call_count"] == 1
        query = {"agent": "codex", "session_id": "a", "turn_id": live["a"]["id"]}
        page = "/api/agents/conversations"
        assert (
            client.get(page, params={**query, "compact": True}).json()["conversations"][0]["calls"]
            == []
        )
        assert (
            client.get(page, params=query).json()["conversations"][0]["calls"][0]["output_tokens"]
            == 50
        )
        assert not client.get(page, params={**query, "session_id": "b"}).json()["conversations"]
        registry.ingest([end])
        completed = overview()
        assert {t["session_id"] for t in completed["codex_live"]} == {"b", "c"}
        assert completed["codex_token_window"]["output_tokens"] == 50


def test_restarted_live_root_requires_both_exact_counters_for_partial_tail(tmp_path):
    store = Store(tmp_path)
    try:
        registry = ConversationRegistry(store)
        now = datetime.now(UTC)
        registry.ingest(
            [
                {**boundary(), "timestamp": (now - timedelta(seconds=30)).isoformat()},
                response(timestamp=(now - timedelta(seconds=15)).isoformat()),
            ]
        )
        registry = ConversationRegistry(store)
        tail = response(
            "tail", timestamp=now.isoformat(), history_partial=True, turn_output_tokens=200
        )
        registry.ingest([tail])
        assert registry.snapshot()[0]["avg_tps"] is None
        registry.ingest([{**tail, "turn_input_tokens": 1900}])
        assert registry.snapshot()[0]["avg_tps"] is None
        registry.ingest([{**tail, "turn_input_tokens": 1800}])
        [live] = registry.snapshot()
        assert live["usage_complete"] and live["avg_tps"] is not None
        assert live["output_tokens"] == 200 and live["call_count"] == 2
        registry.ingest([{**tail, "turn_input_tokens": 1800, "turn_output_tokens": 220}])
        assert registry.snapshot()[0]["avg_tps"] is None
    finally:
        store.close()


def test_root_model_excludes_auto_review_and_children_without_changing_usage(tmp_path):
    store = Store(tmp_path)
    try:
        registry = ConversationRegistry(store)
        registry.ingest(
            [
                boundary(reasoning_effort="max"),
                response("main", model="model-one"),
                response("review", thread_id="review", turn_id="child", model="codex-auto-review"),
                response("child", thread_id="agent", turn_id="other", model="model-other"),
            ]
        )
        [row] = registry.snapshot(compact=True)
        assert row["primary_models"] == ["model-one"]
        assert row["models"] == ["codex-auto-review", "model-one", "model-other"]
        assert row["single_model"] is None and row["auto_review_call_count"] == 1
        assert row["call_count"] == 3 and row["total_tokens"] == 3000
        assert registry.sessions()[0]["model"] == "model-one"
        registry.ingest(
            [
                response(
                    "review-only",
                    thread_id="review",
                    turn_id="c",
                    root_turn_id="t2",
                    model="codex-auto-review",
                )
            ]
        )
        rows = {item["root_turn_id"]: item for item in registry.snapshot()}
        assert rows["t2"]["primary_models"] == []
        assert rows["t2"]["request_effort"] is None
        assert rows["t2"]["service_tier"] is None
    finally:
        store.close()
