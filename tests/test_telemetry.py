import json
import shlex
import tomllib

import pytest

from tokenspeed.setup_guides import build_setup
from tokenspeed.telemetry import (
    TelemetrySchemaDiagnostics,
    decode_otlp,
    merge_measurements,
    normalize_otlp,
)

STAMP = 1_793_318_400_000_000_000


def attributes(**values):
    result = []
    for key, value in values.items():
        field = (
            "boolValue"
            if isinstance(value, bool)
            else "intValue"
            if isinstance(value, int)
            else "doubleValue"
            if isinstance(value, float)
            else "stringValue"
        )
        result.append({"key": key, "value": {field: str(value) if field == "intValue" else value}})
    return result


def logs(agent="claude-code", records=None):
    return {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": attributes(
                        **{"service.name": agent, "service.version": "2.1.310"}
                    )
                },
                "scopeLogs": [{"logRecords": records or []}],
            }
        ]
    }


def log(name="claude_code.api_request", session="chat-a", **values):
    return {
        "timeUnixNano": str(STAMP),
        "attributes": attributes(**{"event.name": name, "session.id": session, **values}),
    }


def traces(spans, agent="claude-code"):
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": attributes(
                        **{"service.name": agent, "service.version": "2.1.310"}
                    )
                },
                "scopeSpans": [{"spans": spans}],
            }
        ]
    }


def span(name="claude_code.llm_request", span_id="0123456789abcdef", **values):
    return {
        "name": name,
        "traceId": "0123456789abcdef0123456789abcdef",
        "spanId": span_id,
        "startTimeUnixNano": str(STAMP),
        "endTimeUnixNano": str(STAMP + 2_000_000_000),
        "attributes": attributes(**{"session.id": "chat-a", "prompt.id": "turn-a", **values}),
    }


def test_claude_usage_timing_and_sensitive_fields_are_normalized():
    payload = logs(
        records=[
            log(
                request_id="req-1",
                model="claude-model",
                input_tokens=100,
                output_tokens=80,
                cache_read_tokens=20,
                duration_ms=2000,
                prompt="secret prompt",
                tool_input="private source",
                body="raw api secret",
                **{"workspace.host_paths": "/private/repo"},
            )
        ]
    )
    event = normalize_otlp(payload, "logs")[0]
    assert event["agent"] == "claude"
    assert event["output_tokens"] == 80
    assert event["cache_read_tokens"] == 20
    assert event["status"] == "success"
    assert event["duration_scope"] == "request"
    assert event["timestamp"] == "2026-10-29T23:59:58.000000Z"
    assert event["end_time"] == "2026-10-30T00:00:00.000000Z"
    serialized = json.dumps(event)
    assert all(
        value not in serialized
        for value in ["secret prompt", "private source", "raw api secret", "/private/repo"]
    )


def test_trace_preserves_first_content_without_inventing_first_text():
    event = normalize_otlp(
        traces(
            [
                span(
                    request_id="req-1",
                    output_tokens=80,
                    ttft_ms=120,
                    first_content_ms=130,
                    attempt=2,
                    success=True,
                )
            ]
        ),
        "traces",
    )[0]
    assert event["duration_ms"] == 2000
    assert event["ttft_ms"] == 120
    assert event["first_text_ms"] is None
    assert event["first_content_ms"] == 130
    assert event["attempts"] == 2
    assert event["status"] == "success"
    assert "avg_tps" not in event


def test_duplicate_requests_use_cumulative_snapshots_not_sum():
    first = log(request_id="req-1", output_tokens=40, input_tokens=100)
    second = log(request_id="req-1", output_tokens=80, input_tokens=100)
    events = normalize_otlp(logs(records=[first, second, second]), "logs")
    assert len(events) == 2
    merged = merge_measurements(events[0], events[1])
    assert merged["output_tokens"] == 80
    assert merged["input_tokens"] == 100
    assert events[0]["id"] == normalize_otlp(logs(records=[first]), "logs")[0]["id"]


def test_logs_and_traces_keep_observations_but_share_request_identity():
    call = normalize_otlp(
        logs(records=[log(request_id="req-1", output_tokens=80, duration_ms=2000)]), "logs"
    )[0]
    traced = normalize_otlp(traces([span(request_id="req-1", output_tokens=80)]), "traces")[0]
    assert call["id"] != traced["id"]
    assert call["request_id"] == traced["request_id"]
    assert merge_measurements(call, traced)["output_tokens"] == 80


def test_codex_stream_event_duration_is_never_total_call_duration():
    records = [
        log("codex.sse_event", kind="response.output_text.delta", duration_ms=17),
        log(
            "codex.sse_event",
            kind="response.completed",
            duration_ms=23,
            output_tokens=100,
            request_id="req-2",
            success=True,
        ),
    ]
    events = normalize_otlp(logs("codex", records), "logs")
    assert len(events) == 1
    assert events[0]["duration_ms"] is None
    assert events[0]["duration_scope"] == "event"
    assert events[0]["transport"] == "sse"
    assert events[0]["output_tokens"] == 100
    assert events[0]["status"] == "success"


def test_codex_transport_request_duration_cannot_replace_complete_span():
    traced = normalize_otlp(
        traces([span("codex.llm_request", request_id="req-1", output_tokens=100)], "codex"),
        "traces",
    )[0]
    headers = normalize_otlp(
        logs("codex", [log("codex.api_request", request_id="req-1", duration_ms=30)]), "logs"
    )[0]
    merged = merge_measurements(traced, headers)
    assert merged["duration_scope"] == "request"
    assert merged["duration_ms"] == 2000


def test_schema_diagnostics_retain_only_fixed_shapes_and_timing_scalars():
    diagnostics = TelemetrySchemaDiagnostics()
    record = log(
        "codex.sse_event",
        request_id="request-secret-canary",
        duration_ms=23,
        output_tokens=80,
        ttft_ms=120,
        prompt="prompt-secret-canary",
        **{"credential-secret-canary": "api-key-secret-canary"},
    )
    diagnostics.observe(logs("codex", [record]), "logs")
    diagnostics.observe(
        traces([span("codex.model_request", request_id="request-secret-canary")], "codex"),
        "traces",
    )
    snapshot = diagnostics.snapshot()
    assert snapshot["records"] == 2
    logged, traced = snapshot["schemas"]
    assert logged["name"] == "codex.sse_event"
    assert logged["timing"] == {"duration_ms": 23, "ttft_ms": 120}
    assert "request_id" in logged["fields"] and "output_tokens" in logged["fields"]
    assert traced["timing"]["span_duration_ms"] == 2000
    assert "secret-canary" not in json.dumps(snapshot)
    assert "prompt" not in logged["fields"]


def test_schema_diagnostics_are_bounded_and_do_not_expose_arbitrary_span_names():
    diagnostics = TelemetrySchemaDiagnostics(limit=2)
    for name in ("codex.model_request", "private-customer-canary", "codex.tool", "codex.run_turn"):
        diagnostics.observe(traces([span(name)], "codex"), "traces")
    snapshot = diagnostics.snapshot()
    assert snapshot["records"] == 4
    assert len(snapshot["schemas"]) == 2
    assert snapshot["omitted_shapes"] == 2
    assert snapshot["schemas"][1]["name"] == "other"
    assert "private-customer-canary" not in json.dumps(snapshot)
    snapshot["schemas"][0]["fields"].append("mutation-canary")
    snapshot["schemas"][0]["timing"]["span_duration_ms"] = 999
    fresh = diagnostics.snapshot()["schemas"][0]
    assert "mutation-canary" not in fresh["fields"]
    assert fresh["timing"]["span_duration_ms"] == 2000


def test_sessions_and_parallel_tool_phases_remain_separate():
    records = [
        log(request_id="same", session="chat-a", output_tokens=80),
        log(request_id="same", session="chat-b", output_tokens=70),
    ]
    assert len(normalize_otlp(logs(records=records), "logs")) == 2
    tool_spans = [
        span(
            "claude_code.tool", span_id="0000000000000001", tool_use_id="tool-a", tool_name="Read"
        ),
        span(
            "claude_code.tool.execution",
            span_id="0000000000000002",
            tool_use_id="tool-a",
            success=True,
        ),
        span("claude_code.tool.blocked_on_user", span_id="0000000000000003", tool_use_id="tool-a"),
    ]
    events = normalize_otlp(traces(tool_spans), "traces")
    assert len(events) == 3
    assert {event["phase"] for event in events} == {
        "tool",
        "tool.execution",
        "tool.blocked_on_user",
    }
    assert all(event["output_tokens"] is None for event in events)


def test_turn_boundaries_require_explicit_sources():
    events = normalize_otlp(
        traces([span("claude_code.interaction", **{"interaction.duration_ms": 2000})]), "traces"
    )
    assert events[0]["kind"] == "turn"
    assert events[0]["turn_id"] == "turn-a"
    assert events[0]["duration_ms"] == 2000
    prompt = normalize_otlp(
        logs(records=[log("claude_code.user_prompt", **{"prompt.id": "turn-a"})]), "logs"
    )[0]
    assert prompt["status"] == "running"
    assert prompt["duration_ms"] is None
    assert prompt["end_time"] is None


def test_source_timestamp_required_and_unknown_content_events_ignored():
    record = log(request_id="req-1")
    del record["timeUnixNano"]
    assert normalize_otlp(logs(records=[record]), "logs") == []
    assert (
        normalize_otlp(logs(records=[log("claude_code.api_request_body", body="secret")]), "logs")
        == []
    )
    assert normalize_otlp(logs("other-service", [log("custom.event")]), "logs") == []


def test_json_decode_errors_and_invalid_numbers():
    with pytest.raises(ValueError):
        decode_otlp(b"[]", "application/json", "logs")
    with pytest.raises(ValueError):
        decode_otlp(b"not json", "application/json", "logs")
    with pytest.raises(ValueError):
        decode_otlp(b"{}", "text/plain", "logs")
    with pytest.raises(ValueError):
        normalize_otlp({}, "metrics")
    event = normalize_otlp(logs(records=[log(output_tokens="NaN", input_tokens=-5)]), "logs")[0]
    assert event["output_tokens"] is None
    assert event["input_tokens"] is None


def test_protobuf_and_json_trace_ids_normalize_equally():
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    message = ExportTraceServiceRequest()
    resource = message.resource_spans.add()
    item = resource.resource.attributes.add()
    item.key = "service.name"
    item.value.string_value = "claude-code"
    entry = resource.scope_spans.add().spans.add()
    entry.name = "claude_code.llm_request"
    entry.trace_id = bytes.fromhex("0123456789abcdef0123456789abcdef")
    entry.span_id = bytes.fromhex("0123456789abcdef")
    entry.start_time_unix_nano = STAMP
    entry.end_time_unix_nano = STAMP + 2_000_000_000
    for key, value in {
        "session.id": "chat-a",
        "prompt.id": "turn-a",
        "request_id": "req-1",
    }.items():
        item = entry.attributes.add()
        item.key = key
        item.value.string_value = value
    raw = decode_otlp(message.SerializeToString(), "application/x-protobuf", "traces")
    binary_event = normalize_otlp(raw, "traces")[0]
    json_payload = traces([span(request_id="req-1")])
    json_event = normalize_otlp(
        decode_otlp(json.dumps(json_payload).encode(), "application/json; charset=utf-8", "traces"),
        "traces",
    )[0]
    for key in ("id", "trace_id", "span_id", "session_id", "timestamp", "end_time", "duration_ms"):
        assert binary_event[key] == json_event[key]


def test_protobuf_logs_decode_and_keep_zero_usage():
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest

    message = ExportLogsServiceRequest()
    resource = message.resource_logs.add()
    item = resource.resource.attributes.add()
    item.key = "service.name"
    item.value.string_value = "codex"
    entry = resource.scope_logs.add().log_records.add()
    entry.time_unix_nano = STAMP
    entry.body.string_value = "codex.sse_event"
    for key, value in {
        "conversation.id": "chat-a",
        "kind": "response.completed",
        "output_tokens": "0",
    }.items():
        item = entry.attributes.add()
        item.key = key
        item.value.string_value = value
    payload = decode_otlp(message.SerializeToString(), "application/x-protobuf", "logs")
    event = normalize_otlp(payload, "logs")[0]
    assert event["output_tokens"] == 0
    assert event["session_id"] == "chat-a"


def test_setup_subscription_never_changes_provider_or_contains_key():
    connection = {
        "id": "channel",
        "protocol": "responses",
        "model": "model-a",
        "api_key": "secret-upstream-key",
    }
    for agent in ("codex", "claude"):
        for surface in ("cli", "desktop"):
            setup = build_setup(agent, connection, surface=surface, auth_mode="subscription")
            assert "secret-upstream-key" not in json.dumps(setup)
            assert "ANTHROPIC_BASE_URL" not in setup["snippet"]
            assert "model_provider" not in setup["snippet"]
            assert "/otel" in setup["snippet"]


def test_setup_protocol_mismatch_and_claude_base_url():
    connection = {"id": "channel", "protocol": "chat_completions", "model": "model-a"}
    assert not build_setup("codex", connection)["supported"]
    assert not build_setup("claude", None)["supported"]
    connection["protocol"] = "anthropic"
    setup = build_setup("claude", connection)
    assert "ANTHROPIC_BASE_URL=http://127.0.0.1:8765/proxy/channel" in setup["snippet"]
    assert "ANTHROPIC_BASE_URL=http://127.0.0.1:8765/proxy/channel/v1" not in setup["snippet"]
    assert "\n+" not in setup["snippet"]


def test_codex_snippets_are_valid_toml_and_shell_quoted():
    connection = {"id": "channel", "protocol": "responses", "model": 'model"; $(echo bad)'}
    setup = build_setup("codex", connection, surface="desktop")
    config = tomllib.loads(setup["snippet"])
    assert config["model"] == connection["model"]
    assert not config["model_providers"]["tokenspeed"]["supports_websockets"]
    assert config["otel"]["exporter"]["otlp-http"]["protocol"] == "json"
    command = build_setup("codex", connection)["snippet"]
    arguments = shlex.split(command.replace("\\\n", ""))
    settings = [arguments[index + 1] for index, value in enumerate(arguments) if value == "-c"]
    parsed = [tomllib.loads(setting) for setting in settings]
    assert any(item.get("model") == connection["model"] for item in parsed)
    assert "\n+" not in command


def test_desktop_claude_uses_gateway_form_not_environment_base_override():
    connection = {"id": "channel", "protocol": "anthropic", "model": "model-a"}
    setup = build_setup("claude", connection, surface="desktop")
    assert "Configure Third-Party Inference" in setup["snippet"]
    assert "ANTHROPIC_BASE_URL" not in setup["snippet"]
    assert setup["support_status"] == "requires_client_configuration"
