import copy
import json

import pytest
from fastapi.testclient import TestClient

from tokenspeed.agents import AgentRegistry
from tokenspeed.app import create_app
from tokenspeed.codex_trace import CodexTraceCorrelator
from tokenspeed.storage import Store

BASE = 1_793_491_200_000_000_000
TRACE = "0123456789abcdef0123456789abcdef"


def attrs(**values):
    return [{"key": key, "value": {"stringValue": str(value)}} for key, value in values.items()]


def sampling(trace=TRACE, session="real-session", offset=0):
    names = (
        "try_run_sampling_request",
        "stream_request",
        "receiving_stream",
        "handle_responses",
        "codex.sampling",
    )
    ids = [f"{offset + index:016x}" for index in range(1, 6)]
    parents = [f"{offset + 9:016x}", ids[0], ids[0], ids[2], ids[0]]
    bounds = [(0, 35000), (1000, 1005), (1006, 35000), (10000, 10025), (500, 10026)]
    spans = []
    for index, name in enumerate(names):
        values = {
            "thread.id": str(100 + index),
            "private_prompt": "prompt-canary",
            "api_key": "key-canary",
        }
        if index == 4:
            values.update({"conversation.id": session, "turn.id": "real-turn"})
        if index == 0:
            values.update(model="real-model", turn_id="real-turn")
        if index == 3:
            values.update(
                {
                    "gen_ai.usage.output_tokens": 100,
                    "gen_ai.usage.input_tokens": 12,
                    "codex.usage.reasoning_output_tokens": 20,
                    "gen_ai.usage.cache_read.input_tokens": 5,
                }
            )
        spans.append(
            {
                "name": name,
                "traceId": trace,
                "spanId": ids[index],
                "parentSpanId": parents[index],
                "startTimeUnixNano": str(BASE + bounds[index][0] * 1_000_000),
                "endTimeUnixNano": str(BASE + bounds[index][1] * 1_000_000),
                "attributes": attrs(**values),
            }
        )
    return spans


def payload(spans, service="codex"):
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": attrs(
                        **{"service.name": service, "service.version": "0.166.0-alpha.5.1"}
                    )
                },
                "scopeSpans": [{"spans": spans}],
            }
        ]
    }


def test_native_sampling_uses_full_observed_window_not_short_span_or_tool_drain():
    correlator = CodexTraceCorrelator()
    result = correlator.observe(payload(sampling()), "traces")
    assert len(result) == 1
    call = result[0]
    assert call["duration_ms"] == 9025
    assert call["avg_tps"] == 11.08
    assert call["input_tokens"] == 12 and call["output_tokens"] == 100
    assert call["reasoning_tokens"] == 20 and call["cache_read_tokens"] == 5
    assert call["model"] == "real-model" and call["session_id"] == "real-session"
    assert call["client_version"] == "0.166.0-alpha.5.1"
    assert call["timing_source"] == "codex_trace_observed"
    assert call["correlation_basis"] == "codex_sampling_conversation_v1"
    assert call["source"] == "otel_trace" and call["status"] == "success"
    assert call["ttft_ms"] is call["first_text_ms"] is call["streaming_tps"] is None
    assert "canary" not in json.dumps(result)
    assert "canary" not in str(correlator.nodes)


def test_native_sampling_waits_for_missing_ancestors_across_out_of_order_batches():
    correlator = CodexTraceCorrelator()
    spans = sampling()
    for index in (3, 2, 1, 4):
        assert correlator.observe(payload([spans[index]]), "traces") == []
    result = correlator.observe(payload([spans[0]]), "traces")
    assert len(result) == 1
    assert correlator.observe(payload(spans), "traces") == []
    assert correlator.observe(payload(list(reversed(spans))), "traces") == []


def test_different_os_thread_ids_require_explicit_sampling_conversation_anchor():
    correlator = CodexTraceCorrelator()
    spans = sampling(session="actual-codex-conversation")
    assert correlator.observe(payload(spans[:4]), "traces") == []
    assert correlator.diagnostics()["pending_reasons"] == {"missing_or_conflicting_session": 1}
    result = correlator.observe(payload([spans[4]]), "traces")
    assert len(result) == 1 and result[0]["session_id"] == "actual-codex-conversation"
    assert correlator.diagnostics()["pending_reasons"] == {}


@pytest.mark.parametrize("extra_index", [1, 2, 3, 4])
def test_native_sampling_rejects_ambiguous_stream_receiver_or_terminal(extra_index):
    spans = sampling()
    duplicate = copy.deepcopy(spans[extra_index])
    duplicate["spanId"] = "0000000000000088"
    spans.append(duplicate)
    assert CodexTraceCorrelator().observe(payload(spans), "traces") == []


def test_native_sampling_never_pairs_different_trace_or_conversation():
    spans = sampling()
    spans[3]["traceId"] = "fedcba9876543210fedcba9876543210"
    assert CodexTraceCorrelator().observe(payload(spans), "traces") == []
    spans = sampling()
    spans[3]["attributes"] = attrs(
        **{"conversation.id": "other-session", "gen_ai.usage.output_tokens": 100}
    )
    assert CodexTraceCorrelator().observe(payload(spans), "traces") == []


def test_parallel_sampling_with_reused_span_ids_remains_separate_by_trace():
    first = sampling(session="first-session")
    second = sampling(trace="fedcba9876543210fedcba9876543210", session="second-session")
    results = CodexTraceCorrelator().observe(payload([*first, *second]), "traces")
    assert len(results) == 2
    assert {result["session_id"] for result in results} == {"first-session", "second-session"}
    assert len({result["id"] for result in results}) == 2


def test_multiple_requests_in_same_trace_are_keyed_by_sampling_ancestor():
    results = CodexTraceCorrelator().observe(
        payload([*sampling(), *sampling(offset=100)]), "traces"
    )
    assert len(results) == 2
    assert len({result["id"] for result in results}) == 2


def test_nonterminal_delta_spans_do_not_consume_bounded_topology_cache():
    correlator = CodexTraceCorrelator(max_nodes=5)
    ordinary = copy.deepcopy(sampling()[3])
    ordinary["attributes"] = attrs(**{"thread.id": "real-session"})
    bulk = [{**ordinary, "spanId": f"{index:016x}"} for index in range(100, 2100)]
    spans = sampling()
    assert correlator.observe(payload([*bulk, *spans[:3], spans[4]]), "traces") == []
    assert len(correlator.nodes) == 4
    assert len(correlator.observe(payload([spans[3]]), "traces")) == 1
    assert len(correlator.nodes) <= 5
    for offset in (100, 200, 300):
        correlator.observe(payload(sampling(offset=offset)), "traces")
        assert len(correlator.nodes) <= 5 and len(correlator.emitted) <= 5


def test_expired_partial_topology_cannot_be_completed_from_stale_nodes(monkeypatch):
    clock = {"now": 0}
    monkeypatch.setattr("tokenspeed.codex_trace.monotonic", lambda: clock["now"])
    correlator = CodexTraceCorrelator(ttl_seconds=5)
    spans = sampling()
    assert correlator.observe(payload(spans[1:]), "traces") == []
    clock["now"] = 6
    assert correlator.observe(payload([spans[0]]), "traces") == []
    assert len(correlator.nodes) == 1
    assert len(correlator.observe(payload(spans[1:]), "traces")) == 1


def test_conflicting_duplicate_final_span_cannot_establish_unique_topology():
    correlator = CodexTraceCorrelator()
    spans = sampling()
    assert correlator.observe(payload(spans[1:]), "traces") == []
    changed = copy.deepcopy(spans[3])
    changed["endTimeUnixNano"] = str(BASE + 11000 * 1_000_000)
    assert correlator.observe(payload([changed, spans[0]]), "traces") == []


@pytest.mark.parametrize(
    "mutation", ["backwards", "missing_usage", "negative_usage", "missing_parent", "wrong_service"]
)
def test_invalid_or_incomplete_native_records_never_invent_speed(mutation):
    spans = sampling()
    service = "codex"
    if mutation == "backwards":
        spans[3]["endTimeUnixNano"] = str(BASE)
    elif mutation in {"missing_usage", "negative_usage"}:
        spans[3]["attributes"] = attrs(
            **({"gen_ai.usage.output_tokens": -1} if mutation == "negative_usage" else {})
        )
    elif mutation == "missing_parent":
        spans[3].pop("parentSpanId")
    else:
        service = "other-service"
    assert CodexTraceCorrelator().observe(payload(spans, service), "traces") == []


def test_auxiliary_trace_calls_do_not_double_count_log_usage_or_throughput(tmp_path):
    store = Store(tmp_path)
    agents = AgentRegistry(store)
    call = CodexTraceCorrelator().observe(payload(sampling()), "traces")[0]
    agents.ingest(
        [
            {
                "id": "usage-log",
                "session_id": "real-session",
                "kind": "request",
                "agent": "codex",
                "source": "otel",
                "status": "success",
                "duration_scope": "event",
                "output_tokens": 100,
                "timestamp": call["end_time"],
            }
        ]
    )
    before = agents.snapshot()["sessions"][0]
    agents.ingest_trace_calls([call, call])
    session = agents.snapshot()["sessions"][0]
    assert len(session["trace_calls"]) == 1
    assert session["trace_calls"][0]["avg_tps"] == 11.08
    assert session["request_count"] == 1 and len(session["calls"]) == 1
    assert session["output_tokens"] == before["output_tokens"] == 100
    assert session["throughput_output_tokens"] == before["throughput_output_tokens"]
    assert session["avg_tps"] is None
    assert "本机观测计时" in session["capabilities"]
    assert b"canary" not in store.path.read_bytes()
    agents.observing = False
    another = {**call, "id": "other-observation"}
    agents.ingest_trace_calls([another])
    assert len(agents.snapshot()["sessions"][0]["trace_calls"]) == 1
    store.close()


def test_numeric_os_thread_auxiliary_sessions_are_hidden_without_deleting_data(tmp_path):
    store = Store(tmp_path)
    agents = AgentRegistry(store)
    call = CodexTraceCorrelator().observe(payload(sampling()), "traces")[0]
    legacy = {
        "id": "4752",
        "agent": "codex",
        "source": "otel",
        "sources": ["otel"],
        "calls": [],
        "tools": [],
        "turns": [],
        "event_ids": [],
        "started_at": call["started_at"],
        "last_seen": call["end_time"],
        "trace_calls": [{key: value for key, value in call.items() if key != "session_id"}],
    }
    store.put("agent", legacy)
    agents.ingest_trace_calls([{**call, "id": "new-numeric", "session_id": "4748"}])
    assert store.get("agent", "4748") is None
    assert agents.snapshot()["sessions"] == []
    assert store.get("agent", "4752") == legacy
    real_id = "01900007-0000-7000-8000-000000000007"
    agents.ingest_trace_calls([{**call, "session_id": real_id}])
    sessions = agents.snapshot()["sessions"]
    assert len(sessions) == 1 and sessions[0]["id"] == real_id
    assert len(sessions[0]["trace_calls"]) == 1
    # A numeric identifier with native history is not erased or hidden.
    agents.ingest(
        [
            {
                "id": "native-numeric",
                "session_id": "4752",
                "kind": "request",
                "agent": "codex",
                "source": "otel",
                "status": "success",
                "duration_scope": "event",
                "output_tokens": 20,
                "timestamp": call["end_time"],
            }
        ]
    )
    assert {session["id"] for session in agents.snapshot()["sessions"]} == {real_id, "4752"}
    store.close()


def test_trace_http_ingest_waits_for_graph_and_clears_pending_cache_on_pause(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        spans = sampling()
        assert client.post("/otel/v1/traces", json=payload(spans[1:])).status_code == 200
        assert client.get("/api/agents").json()["sessions"] == []
        assert client.post("/otel/v1/traces", json=payload([spans[0]])).status_code == 200
        session = client.get("/api/agents").json()["sessions"][0]
        assert len(session["trace_calls"]) == 1 and session["trace_calls"][0]["duration_ms"] == 9025
        assert session["request_count"] == 0 and session["output_tokens"] is None
        assert client.post("/otel/v1/traces", json=payload(spans)).status_code == 200
        assert len(client.get("/api/agents").json()["sessions"][0]["trace_calls"]) == 1
        next_spans = sampling(offset=100)
        client.post("/otel/v1/traces", json=payload(next_spans[1:]))
        client.post("/api/agents/observation", json={"enabled": False})
        client.post("/otel/v1/traces", json=payload(next_spans))
        client.post("/api/agents/observation", json={"enabled": True})
        client.post("/otel/v1/traces", json=payload([next_spans[0]]))
        assert len(client.get("/api/agents").json()["sessions"][0]["trace_calls"]) == 1
