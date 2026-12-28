from datetime import UTC, datetime, timedelta

from tokenspeed.agents import AgentRegistry
from tokenspeed.stats import percentile, summarize
from tokenspeed.storage import EventBus, Store
from tokenspeed.telemetry import normalize_otlp


def test_stats_exclude_failed_and_unknown_token_samples():
    summary = summarize(
        [
            {
                "status": "success",
                "output_tokens": 100,
                "avg_tps": 50,
                "ttft_ms": 100,
                "duration_ms": 2000,
            },
            {
                "status": "success",
                "output_tokens": None,
                "avg_tps": None,
                "ttft_ms": 300,
                "duration_ms": 1000,
            },
            {"status": "error", "output_tokens": 9999, "avg_tps": 9999, "ttft_ms": 1},
        ]
    )
    assert summary["avg_tps"] == 50
    assert summary["output_tokens"] == 100
    assert summary["success_rate"] == 66.67
    assert summary["p50_ttft_ms"] == 200
    assert summary["p95_ttft_ms"] == 290
    assert percentile([], 0.5) is None


def event(**kwargs):
    return {
        "id": "e1",
        "kind": "request",
        "session_id": "session-1",
        "agent": "claude",
        "source": "otel",
        "timestamp": "2026-10-30T01:00:00+00:00",
        "status": "success",
        "request_id": "req1",
        **kwargs,
    }


def test_dedup_and_reliable_timing(tmp_path):
    store = Store(tmp_path)
    agents = AgentRegistry(store)
    e = event(output_tokens=100, duration_ms=2, duration_scope="event")
    agents.ingest([e, e])
    session = agents.snapshot()["sessions"][0]
    assert session["request_count"] == 1
    assert session["output_tokens"] == 100
    assert session["avg_tps"] is None
    agents.ingest(
        [
            event(
                id="span2",
                output_tokens=100,
                duration_ms=2000,
                duration_scope="request",
                ttft_ms=100,
            )
        ]
    )
    session = agents.snapshot()["sessions"][0]
    assert session["request_count"] == 1
    assert session["output_tokens"] == 100
    assert session["avg_tps"] == 50
    agents.ingest(
        [event(id="different", session_id="session-2", request_id="req2", output_tokens=50)]
    )
    assert len(agents.snapshot()["sessions"]) == 2
    store.close()


def test_proxy_promotes_into_native_session_and_no_double_count(tmp_path):
    store = Store(tmp_path)
    agents = AgentRegistry(store)
    agents.ingest(
        [
            event(
                id="proxy1",
                session_id="proxy-unattributed:conn",
                source="proxy",
                output_tokens=100,
                duration_ms=2000,
            )
        ]
    )
    agents.ingest(
        [event(id="otel1", output_tokens=100, duration_ms=2200, duration_scope="request")]
    )
    sessions = agents.snapshot()["sessions"]
    assert len(sessions) == 1
    assert sessions[0]["id"] == "session-1"
    assert sessions[0]["request_count"] == 1
    assert sessions[0]["output_tokens"] == 100
    assert sessions[0]["avg_tps"] == 50
    # Opposite arrival ordering also coalesces into the attributed native session.
    agents.ingest(
        [
            event(
                id="proxy2",
                session_id="proxy-unattributed:conn",
                source="proxy",
                output_tokens=100,
                duration_ms=2000,
            )
        ]
    )
    assert len(agents.snapshot()["sessions"]) == 1
    store.close()


async def test_slow_subscriber_does_not_block():
    import asyncio

    bus = EventBus()
    queue = asyncio.Queue(maxsize=1)
    bus.subscribers.add(queue)
    bus.publish({"type": "one"})
    bus.publish({"type": "two"})
    assert queue.get_nowait()["type"] == "events.resync"


def test_bridge_aliases_coalesces_previously_separate_observations(tmp_path):
    store = Store(tmp_path)
    agents = AgentRegistry(store)
    agents.ingest(
        [
            event(
                id="client-log", request_id=None, client_request_id="client-a", output_tokens=100
            ),
            event(id="server-log", request_id="server-a", output_tokens=100),
        ]
    )
    assert agents.snapshot()["sessions"][0]["request_count"] == 2
    agents.ingest(
        [
            event(
                id="bridge-span",
                request_id="server-a",
                client_request_id="client-a",
                duration_ms=2000,
                duration_scope="request",
                output_tokens=100,
            )
        ]
    )
    session = agents.snapshot()["sessions"][0]
    assert session["request_count"] == 1
    assert session["output_tokens"] == 100
    assert session["avg_tps"] == 50
    assert session["calls"][0]["request_aliases"] == ["client-a", "server-a"]
    store.close()


def test_partial_proxy_promotion_refreshes_remaining_session_summary(tmp_path):
    store = Store(tmp_path)
    agents = AgentRegistry(store)
    agents.ingest(
        [
            event(
                id="proxy-a",
                session_id="proxy-unattributed:channel",
                source="proxy",
                request_id="req-a",
                output_tokens=100,
                duration_ms=2000,
            ),
            event(
                id="proxy-b",
                session_id="proxy-unattributed:channel",
                source="proxy",
                request_id="req-b",
                output_tokens=50,
                duration_ms=1000,
            ),
        ]
    )
    agents.ingest(
        [
            event(
                id="native-a",
                request_id="req-a",
                output_tokens=100,
                duration_ms=2200,
                duration_scope="request",
            )
        ]
    )
    sessions = {session["id"]: session for session in agents.snapshot()["sessions"]}
    assert len(sessions) == 2
    assert sessions["session-1"]["output_tokens"] == 100
    assert sessions["session-1"]["avg_tps"] == 50
    assert sessions["session-1"]["source"] == "merged"
    assert sessions["proxy-unattributed:channel"]["output_tokens"] == 50
    assert sessions["proxy-unattributed:channel"]["request_count"] == 1
    store.close()


def test_attributed_sessions_never_join_even_with_reused_gateway_id(tmp_path):
    store = Store(tmp_path)
    agents = AgentRegistry(store)
    agents.ingest(
        [
            event(id="a", session_id="chat-a", request_id="gateway-reused", output_tokens=80),
            event(id="b", session_id="chat-b", request_id="gateway-reused", output_tokens=90),
        ]
    )
    sessions = agents.snapshot()["sessions"]
    assert len(sessions) == 2
    assert sorted(session["output_tokens"] for session in sessions) == [80, 90]
    store.close()


def test_proxy_timing_and_final_status_survive_lower_fidelity_updates(tmp_path):
    store = Store(tmp_path)
    agents = AgentRegistry(store)
    agents.ingest(
        [
            event(
                id="proxy",
                source="proxy",
                output_tokens=100,
                duration_ms=2000,
                ttft_ms=100,
                first_text_ms=200,
            ),
            event(
                id="headers",
                duration_ms=20,
                duration_scope="api_request",
                output_tokens=100,
                status="unknown",
            ),
            event(
                id="trace",
                duration_ms=2300,
                duration_scope="request",
                output_tokens=100,
                ttft_ms=150,
                status="running",
            ),
        ]
    )
    call = agents.snapshot()["sessions"][0]["calls"][0]
    assert call["source"] == "proxy"
    assert call["duration_ms"] == 2000
    assert call["ttft_ms"] == 100
    assert call["first_text_ms"] == 200
    assert call["status"] == "success"
    assert call["avg_tps"] == 50
    agents.ingest(
        [
            event(
                id="cancel", source="proxy", status="cancelled", duration_ms=2100, output_tokens=100
            )
        ]
    )
    assert agents.snapshot()["sessions"][0]["calls"][0]["avg_tps"] is None
    store.close()


def test_tool_subspans_are_grouped_under_one_invocation_even_out_of_order(tmp_path):
    store = Store(tmp_path)
    agents = AgentRegistry(store)
    agents.ingest(
        [
            event(
                id="execution",
                kind="tool",
                phase="tool.execution",
                tool_id="tool-a",
                span_id="exec-span",
                parent_span_id="tool-span",
                duration_ms=200,
                timestamp="2026-10-30T01:00:00.100000Z",
                end_time="2026-10-30T01:00:00.300000Z",
            ),
            event(
                id="waiting",
                kind="tool",
                phase="tool.blocked_on_user",
                tool_id="tool-a",
                span_id="wait-span",
                parent_span_id="tool-span",
                duration_ms=100,
                end_time="2026-10-30T01:00:00.100000Z",
            ),
            event(
                id="parent",
                kind="tool",
                phase="tool",
                tool_id="tool-a",
                span_id="tool-span",
                parent_span_id="turn-span",
                name="Read",
                duration_ms=300,
                end_time="2026-10-30T01:00:00.300000Z",
            ),
            event(
                id="tool-log",
                kind="tool",
                phase="tool_result",
                tool_id="tool-a",
                name="Read",
                duration_ms=200,
                timestamp="2026-10-30T01:00:00.100000Z",
                end_time="2026-10-30T01:00:00.300000Z",
            ),
        ]
    )
    tools = agents.snapshot()["sessions"][0]["tools"]
    assert len(tools) == 1
    assert tools[0]["duration_ms"] == 300
    assert tools[0]["parent_span_id"] == "turn-span"
    assert tools[0]["name"] == "Read"
    assert len(tools[0]["phases"]) == 2
    assert {phase["phase"] for phase in tools[0]["phases"]} == {
        "tool.execution",
        "tool.blocked_on_user",
    }
    assert tools[0]["has_complete_span"]
    store.close()


def test_turn_prompt_and_final_trace_merge_by_turn_id_in_either_order(tmp_path):
    store = Store(tmp_path)
    agents = AgentRegistry(store)
    prompt = event(id="prompt", kind="turn", turn_id="turn-a", status="running")
    complete = event(
        id="complete",
        kind="turn",
        turn_id="turn-a",
        span_id="interaction-span",
        duration_ms=3000,
        end_time="2026-10-30T01:00:03Z",
    )
    agents.ingest([prompt])
    assert "回合边界" not in agents.snapshot()["sessions"][0]["capabilities"]
    agents.ingest([complete, {**prompt, "id": "late-prompt"}])
    session = agents.snapshot()["sessions"][0]
    assert len(session["turns"]) == 1
    assert session["turns"][0]["duration_ms"] == 3000
    assert session["turns"][0]["status"] == "success"
    assert "回合边界" in session["capabilities"]
    store.close()


def test_stopping_observation_does_not_erase_history(tmp_path):
    store = Store(tmp_path)
    agents = AgentRegistry(store)
    agents.ingest([event(output_tokens=100)])
    agents.observing = False
    agents.ingest([event(id="ignored", request_id="new", output_tokens=200)])
    snapshot = agents.snapshot()
    assert not snapshot["observing"]
    assert snapshot["sessions"][0]["output_tokens"] == 100
    store.close()


def test_normalized_log_trace_updates_enrich_request_without_duplication(tmp_path):
    store = Store(tmp_path)
    agents = AgentRegistry(store)

    def attrs(values):
        return [{"key": key, "value": {"stringValue": str(value)}} for key, value in values.items()]

    resource = {"attributes": attrs({"service.name": "claude-code", "session.id": "chat-a"})}
    record = {
        "timeUnixNano": "1793322002000000000",
        "attributes": attrs(
            {
                "event.name": "claude_code.api_request",
                "request_id": "req-a",
                "output_tokens": 100,
                "duration_ms": 2000,
            }
        ),
    }
    span = {
        "name": "claude_code.llm_request",
        "spanId": "0123456789abcdef",
        "startTimeUnixNano": "1793322000000000000",
        "endTimeUnixNano": "1793322002000000000",
        "attributes": attrs({"request_id": "req-a", "output_tokens": 100, "ttft_ms": 100}),
    }
    agents.ingest(
        normalize_otlp(
            {"resourceLogs": [{"resource": resource, "scopeLogs": [{"logRecords": [record]}]}]},
            "logs",
        )
    )
    agents.ingest(
        normalize_otlp(
            {"resourceSpans": [{"resource": resource, "scopeSpans": [{"spans": [span]}]}]}, "traces"
        )
    )
    session = agents.snapshot()["sessions"][0]
    assert session["request_count"] == 1
    assert session["output_tokens"] == 100
    assert session["calls"][0]["ttft_ms"] == 100
    assert session["avg_tps"] == 50
    store.close()


def test_snapshot_corrects_old_buffered_cli_timing_without_rewriting_history(tmp_path):
    store = Store(tmp_path)
    agents = AgentRegistry(store)
    store.put("connection", {"id": "subscription-codex", "source_kind": "codex_cli"})
    agents.ingest(
        [
            event(
                id="old-cli",
                source="proxy",
                connection_id="subscription-codex",
                transport="sse",
                output_tokens=10,
                duration_ms=10000,
                ttft_ms=9998,
                first_text_ms=9998,
            ),
            event(
                id="native-proxy",
                request_id="native",
                session_id="native-session",
                source="proxy",
                connection_id="native-api",
                transport="sse",
                output_tokens=100,
                duration_ms=2000,
                ttft_ms=100,
                first_text_ms=200,
            ),
        ]
    )
    snapshot = {session["id"]: session for session in agents.snapshot()["sessions"]}
    cli = snapshot["session-1"]
    call = cli["calls"][0]
    assert call["transport"] == call["timing_source"] == "cli_buffered"
    assert call["ttft_ms"] is call["first_text_ms"] is call["streaming_tps"] is None
    assert call["avg_tps"] == cli["avg_tps"] == 1
    assert call["duration_ms"] == 10000 and call["output_tokens"] == 10
    assert "首响应" not in cli["capabilities"]
    assert "流式采集" not in cli["capabilities"]
    native = snapshot["native-session"]
    assert native["calls"][0]["ttft_ms"] == 100
    assert native["calls"][0]["first_text_ms"] == 200
    assert "流式采集" in native["capabilities"]
    assert store.get("agent", "session-1")["calls"][0]["ttft_ms"] == 9998
    store.close()


def test_snapshot_sorts_by_source_activity_and_explains_unknown_speed(tmp_path):
    store = Store(tmp_path)
    agents = AgentRegistry(store)
    agents.ingest(
        [
            event(
                id="newer",
                session_id="newer",
                request_id="newer",
                timestamp="2026-10-30T02:00:00Z",
                output_tokens=80,
                ttft_ms=100,
            ),
            event(
                id="older",
                session_id="older",
                request_id="older",
                timestamp="2026-10-30T01:00:00Z",
                output_tokens=80,
                duration_ms=2000,
                duration_scope="request",
            ),
        ]
    )
    sessions = agents.snapshot()["sessions"]
    assert [session["id"] for session in sessions] == ["newer", "older"]
    assert sessions[0]["avg_tps"] is None
    assert sessions[0]["speed_unavailable_reason"] == "缺少请求计时"
    assert sessions[0]["calls"][0]["speed_unavailable_reason"] == "缺少请求计时"
    assert sessions[1]["avg_tps"] == 40
    assert sessions[1]["speed_unavailable_reason"] is None
    assert sessions[1]["calls"][0]["speed_unavailable_reason"] is None
    store.close()


THROUGHPUT_START = datetime(2026, 10, 31, 8, tzinfo=UTC)


def throughput_registry(tmp_path, monkeypatch):
    clock = {"wall": THROUGHPUT_START, "monotonic": 100.0}
    monkeypatch.setattr("tokenspeed.agents.utc_now", lambda: clock["wall"].isoformat())
    monkeypatch.setattr("tokenspeed.agents.monotonic", lambda: clock["monotonic"])
    store = Store(tmp_path)
    return AgentRegistry(store), store, clock


def completed_at(seconds, **values):
    identifier = values.pop("id", f"at-{seconds}")
    return event(
        id=identifier,
        request_id=values.pop("request_id", identifier),
        agent="codex",
        timestamp=(THROUGHPUT_START + timedelta(seconds=seconds)).isoformat(),
        duration_scope=values.pop("duration_scope", "event"),
        output_tokens=values.pop("output_tokens", 100),
        **values,
    )


def test_agent_throughput_uses_observation_window_not_ttft_or_token_events(tmp_path, monkeypatch):
    agents, store, clock = throughput_registry(tmp_path, monkeypatch)
    agents.ingest([completed_at(0.2, output_tokens=100, ttft_ms=20)])
    clock["monotonic"] = 100.5
    session = agents.snapshot()["sessions"][0]
    assert session["throughput_tps"] is None
    assert session["throughput_window_ms"] == 500
    assert session["throughput_output_tokens"] == 100
    clock["monotonic"] = 110
    agents.ingest([completed_at(9, output_tokens=None)])
    session = agents.snapshot()["sessions"][0]
    assert session["throughput_tps"] == 10
    assert session["throughput_window_ms"] == 10000
    assert session["throughput_output_tokens"] == 100
    assert session["throughput_known_samples"] == 1
    assert session["avg_tps"] is None
    assert session["calls"][0]["duration_ms"] is None
    assert session["calls"][0]["completion_time_source"] == "otel_terminal_event"
    store.close()


def test_parallel_agent_requests_share_one_throughput_window(tmp_path, monkeypatch):
    agents, store, clock = throughput_registry(tmp_path, monkeypatch)
    agents.ingest(
        [
            completed_at(
                1, id="parallel-a", output_tokens=40, duration_scope="request", duration_ms=4000
            ),
            completed_at(
                1, id="parallel-b", output_tokens=60, duration_scope="request", duration_ms=7000
            ),
        ]
    )
    clock["monotonic"] = 110
    session = agents.snapshot()["sessions"][0]
    assert session["throughput_tps"] == 10
    assert session["throughput_output_tokens"] == 100
    assert session["throughput_known_samples"] == 2
    assert session["avg_tps"] != session["throughput_tps"]
    store.close()


def test_throughput_excludes_history_future_unknown_failure_cli_and_demo(tmp_path, monkeypatch):
    agents, store, clock = throughput_registry(tmp_path, monkeypatch)
    store.put("connection", {"id": "subscription-codex", "source_kind": "codex_cli"})
    store.put("connection", {"id": "custom-demo", "is_demo": True})
    agents.ingest(
        [
            completed_at(-1, id="before-observation", output_tokens=9000),
            completed_at(10, id="before-window", output_tokens=9000),
            completed_at(50, id="known", output_tokens=200),
            completed_at(60, id="known-zero", output_tokens=0),
            completed_at(70, id="error", output_tokens=9000, status="error"),
            completed_at(75, id="cancel", output_tokens=9000, status="cancelled"),
            completed_at(80, id="unknown", output_tokens=None),
            completed_at(85, id="cli", output_tokens=9000, connection_id="subscription-codex"),
            completed_at(86, id="demo", output_tokens=9000, connection_id="custom-demo"),
            completed_at(87, id="buffered", output_tokens=9000, transport="cli_buffered"),
            completed_at(110, id="future", output_tokens=9000),
            completed_at(
                90, id="test-session", session_id="subscription-test:ignore", output_tokens=9000
            ),
        ]
    )
    clock["monotonic"] = 200
    sessions = {session["id"]: session for session in agents.snapshot()["sessions"]}
    session = sessions["session-1"]
    assert session["throughput_window_ms"] == 60000
    assert session["throughput_output_tokens"] == 200
    assert session["throughput_known_samples"] == 2
    assert session["throughput_tps"] == 3.333
    assert sessions["subscription-test:ignore"]["throughput_tps"] is None
    assert sessions["subscription-test:ignore"]["throughput_output_tokens"] == 0
    clock["monotonic"] = 300
    session = next(
        session for session in agents.snapshot()["sessions"] if session["id"] == "session-1"
    )
    assert session["throughput_tps"] == 0
    assert session["throughput_output_tokens"] == session["throughput_known_samples"] == 0
    store.close()


def test_throughput_counts_deduplicated_calls_and_never_borrows_other_sessions(
    tmp_path, monkeypatch
):
    agents, store, clock = throughput_registry(tmp_path, monkeypatch)
    first = completed_at(5, id="first", request_id="same-call", output_tokens=30)
    late = completed_at(4, id="late", request_id="same-call", output_tokens=40)
    agents.ingest(
        [
            first,
            completed_at(6, id="updated", request_id="same-call", output_tokens=50),
            late,
            late,
            first,
            completed_at(5, id="other", session_id="other-session", output_tokens=100),
        ]
    )
    clock["monotonic"] = 110
    sessions = {session["id"]: session for session in agents.snapshot()["sessions"]}
    assert sessions["session-1"]["throughput_tps"] == 5
    assert sessions["session-1"]["throughput_known_samples"] == 1
    assert sessions["session-1"]["throughput_output_tokens"] == 50
    assert (
        sessions["session-1"]["calls"][0]["end_time"]
        == (THROUGHPUT_START + timedelta(seconds=6)).isoformat()
    )
    assert sessions["other-session"]["throughput_tps"] == 10
    assert sessions["other-session"]["throughput_known_samples"] == 1
    store.close()


def test_throughput_pause_resume_resets_window_and_excludes_old_completions(tmp_path, monkeypatch):
    agents, store, clock = throughput_registry(tmp_path, monkeypatch)
    agents.ingest([completed_at(5)])
    clock["monotonic"] = 110
    assert agents.snapshot()["sessions"][0]["throughput_tps"] == 10
    agents.observing = False
    clock.update(monotonic=130, wall=THROUGHPUT_START + timedelta(seconds=30))
    agents.ingest([completed_at(20, output_tokens=9000)])
    paused = agents.snapshot()["sessions"][0]
    assert paused["throughput_tps"] is None
    assert paused["throughput_window_ms"] == 10000
    agents.observing = True
    clock["monotonic"] = 130.5
    assert agents.snapshot()["sessions"][0]["throughput_tps"] is None
    agents.ingest([completed_at(32, output_tokens=20)])
    clock["monotonic"] = 135
    resumed = agents.snapshot()["sessions"][0]
    assert resumed["throughput_tps"] == 4
    assert resumed["throughput_output_tokens"] == 20
    assert resumed["throughput_known_samples"] == 1
    store.close()


def test_throughput_uses_explicit_completion_or_known_scope_and_ignores_wall_clock_jump(
    tmp_path, monkeypatch
):
    agents, store, clock = throughput_registry(tmp_path, monkeypatch)
    session = {
        "id": "real-codex",
        "agent": "codex",
        "source": "otel",
        "calls": [
            {
                "source": "otel",
                "status": "success",
                "output_tokens": 20,
                "duration_scope": "event",
                "started_at": (THROUGHPUT_START + timedelta(seconds=2)).isoformat(),
            },
            {
                "source": "otel",
                "status": "success",
                "output_tokens": 30,
                "duration_scope": "request",
                "duration_ms": 3000,
                "started_at": (THROUGHPUT_START + timedelta(seconds=1)).isoformat(),
            },
            {
                "source": "otel",
                "status": "success",
                "output_tokens": 50,
                "end_time": (THROUGHPUT_START + timedelta(seconds=5)).isoformat(),
            },
            {
                "source": "otel",
                "status": "success",
                "output_tokens": 9000,
                "started_at": (THROUGHPUT_START + timedelta(seconds=5)).isoformat(),
            },
        ],
    }
    clock.update(monotonic=110, wall=THROUGHPUT_START - timedelta(days=1))
    throughput = agents._throughput(session, {})
    assert throughput["throughput_tps"] == 10
    assert throughput["throughput_known_samples"] == 3
    assert throughput["throughput_output_tokens"] == 100
    store.close()


def test_compact_sessions_follow_updates_and_proxy_promotion(tmp_path):
    store = Store(tmp_path)
    try:
        agents = AgentRegistry(store)
        assert not agents.overview()["sessions"]
        agents.ingest(
            [event(session_id="proxy-unattributed:conn", source="proxy", output_tokens=7)]
        )
        [header] = agents.overview()["sessions"]
        assert header["details_pending"] and not header["calls"]
        agents.ingest([event(id="new", output_tokens=7)])
        [header] = agents.overview()["sessions"]
        assert header["id"] == "session-1"
        assert header["request_count"] == 1
        assert not agents.snapshot("proxy-unattributed:conn")["sessions"]
        assert agents.snapshot("session-1")["sessions"][0]["calls"][0]["output_tokens"] == 7
        assert not AgentRegistry(store).overview()["sessions"][0]["calls"]
    finally:
        store.close()
