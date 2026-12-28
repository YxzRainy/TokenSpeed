"""Privacy-preserving normalization of official Agent OTLP events.

Only explicit measurement and correlation fields survive normalization. In
particular, an exporter accidentally enabled with prompt/body logging cannot
cause those contents to be saved in TokenSpeed's history.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import threading
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from typing import Any


def decode_otlp(body: bytes, content_type: str, signal: str) -> dict:
    """Decode an OTLP/HTTP JSON or protobuf logs/traces export request.

    :raises ValueError: If the signal, media type, or encoded request is invalid.
    """
    if signal not in {"logs", "traces"}:
        raise ValueError("Only OTLP logs and traces are supported")
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type in {"application/json", "application/otlp+json"}:
        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Invalid OTLP JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("OTLP request must be an object")
        return payload
    if media_type not in {
        "application/x-protobuf",
        "application/protobuf",
        "application/octet-stream",
    }:
        raise ValueError("Use application/json or application/x-protobuf")
    try:
        from google.protobuf.json_format import MessageToDict
        from google.protobuf.message import DecodeError
        from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
            ExportTraceServiceRequest,
        )
    except ImportError as exc:
        raise ValueError("OTLP protobuf support requires opentelemetry-proto") from exc
    message = ExportLogsServiceRequest() if signal == "logs" else ExportTraceServiceRequest()
    try:
        message.ParseFromString(body)
    except DecodeError as exc:
        raise ValueError("Invalid OTLP protobuf") from exc
    return MessageToDict(message)


def _read(mapping: dict, *keys: str) -> Any:
    if not isinstance(mapping, dict):
        return None
    for key in keys:
        value = mapping.get(key)
        if value is not None and value != "":
            return value
    return None


def _any_value(value: Any, depth: int = 0) -> Any:
    if not isinstance(value, dict) or depth > 5:
        return value if isinstance(value, (str, int, float, bool)) else None
    for key in (
        "stringValue",
        "string_value",
        "intValue",
        "int_value",
        "doubleValue",
        "double_value",
        "boolValue",
        "bool_value",
    ):
        if key in value:
            return value[key]
    kv = _read(value, "kvlistValue", "kvlist_value")
    if isinstance(kv, dict):
        return _attributes(kv.get("values", []), depth + 1)
    return None


def _attributes(items: Any, depth: int = 0) -> dict:
    if isinstance(items, dict):
        return {str(key): _any_value(value, depth + 1) for key, value in items.items()}
    if not isinstance(items, list):
        return {}
    return {
        item["key"]: _any_value(item.get("value"), depth + 1)
        for item in items
        if isinstance(item, dict) and isinstance(item.get("key"), str)
    }


def _flatten_known_containers(values: dict) -> dict:
    """Accept structured Rust log bodies without retaining arbitrary body data."""
    result = dict(values)
    for root in ("usage", "token_usage", "response", "last_token_usage"):
        nested = values.get(root)
        if isinstance(nested, dict):
            for key, value in nested.items():
                result.setdefault(f"{root}.{key}", value)
    return result


def _text(value: Any, limit: int = 180) -> str | None:
    if value is None or not isinstance(value, (str, int)):
        return None
    result = re.sub(r"[\x00-\x1f\x7f]", "", str(value)).strip()
    return result[:limit] or None


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


def _count(values: dict, *keys: str) -> int | None:
    value = _number(_read(values, *keys))
    return int(value) if value is not None else None


def _bool(value: Any) -> bool | None:
    if value is True or str(value).lower() == "true":
        return True
    if value is False or str(value).lower() == "false":
        return False
    return None


def _identifier(value: Any, hex_length: int) -> str | None:
    text = _text(value)
    if not text:
        return None
    if len(text) == hex_length and re.fullmatch(r"[0-9a-fA-F]+", text):
        return text.lower() if int(text, 16) else None
    # MessageToDict uses normal protobuf JSON (base64), while OTLP's JSON
    # mapping sends trace/span IDs in hex. Normalize both to the same identity.
    try:
        decoded = base64.b64decode(text, validate=True)
        if len(decoded) * 2 == hex_length:
            return decoded.hex() if any(decoded) else None
    except (ValueError, TypeError):
        pass
    return text


def _datetime(value: Any) -> datetime | None:
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
        try:
            raw = int(value)
            if raw <= 0:
                return None
            seconds, nanos = divmod(raw, 1_000_000_000)
            return datetime.fromtimestamp(seconds, UTC).replace(microsecond=nanos // 1000)
        except (ValueError, OverflowError, OSError):
            return None
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is None:
                return None
            return stamp.astimezone(UTC)
        except ValueError:
            return None
    return None


def _iso(stamp: datetime | None) -> str | None:
    return stamp.isoformat(timespec="microseconds").replace("+00:00", "Z") if stamp else None


def _agent(values: dict, name: str | None) -> str:
    service = str(_read(values, "service.name", "service_name") or "").lower()
    name = (name or "").lower()
    if "claude" in service or name.startswith(("claude_code.", "claude.")):
        return "claude"
    if "codex" in service or name.startswith("codex."):
        return "codex"
    return "unknown"


_NAMES = {
    "conversation_starts": "session",
    "conversation.started": "session",
    "session.started": "session",
    "interaction": "turn",
    "user_prompt": "turn",
    "turn": "turn",
    "turn.started": "turn",
    "turn.completed": "turn",
    "turn_completed": "turn",
    "turn.complete": "turn",
    "llm_request": "request",
    "model_request": "request",
    "api_request": "request",
    "api_error": "request",
    "sse_event": "request",
    "websocket_event": "request",
    "websocket_request": "request",
    "tool": "tool",
    "tool_result": "tool",
    "tool.execution": "tool",
    "tool.blocked_on_user": "tool",
}


def _event_name(record: dict, values: dict, span: bool) -> str | None:
    name = (
        _read(record, "name")
        if span
        else _read(values, "event.name", "otel.event.name", "event_name")
    )
    if not name:
        name = _read(record, "eventName", "event_name")
    if not name:
        body = _any_value(record.get("body"))
        if isinstance(body, str) and (
            body in _NAMES or body.startswith(("codex.", "claude_code."))
        ):
            name = body
    return _text(name)


_SCHEMA_FIELDS = frozenset(
    {
        "event.name",
        "otel.event.name",
        "event_name",
        "event.kind",
        "kind",
        "event_type",
        "session.id",
        "session_id",
        "conversation.id",
        "conversation_id",
        "thread.id",
        "thread_id",
        "request_id",
        "request.id",
        "response_id",
        "response.id",
        "gen_ai.response.id",
        "client_request_id",
        "client.request.id",
        "prompt.id",
        "turn.id",
        "turn_id",
        "prompt_id",
        "model",
        "gen_ai.request.model",
        "gen_ai.response.model",
        "service.name",
        "service.version",
        "app.version",
        "client.version",
        "version",
        "duration_ms",
        "interaction.duration_ms",
        "request.duration_ms",
        "elapsed_ms",
        "ttft_ms",
        "time_to_first_token_ms",
        "first_text_ms",
        "time_to_first_text_ms",
        "first_content_ms",
        "input_tokens",
        "input_token_count",
        "output_tokens",
        "output_token_count",
        "completion_tokens",
        "gen_ai.usage.output_tokens",
        "usage.output_tokens",
        "token_usage.output_tokens",
        "last_token_usage.output_tokens",
        "reasoning_tokens",
        "reasoning_token_count",
        "success",
        "request.success",
        "attempt",
        "attempts",
        "request.attempt",
        "transport",
        "status_code",
        "http.status_code",
    }
)
_STRUCTURAL_WORDS = frozenset(
    "codex claude code conversation conversations session interaction user prompt turn run agent "
    "llm model request api error sse event websocket tool result execution blocked on decision "
    "stream response responses chat completion completions generate generation client transport "
    "fetch perform send receive process handle poll retry connect started starts completed complete "
    "failed incomplete end start execute call turn counter timing duration message inference".split()
)


def _schema_name(value: str | None) -> str:
    # Span names can contain arbitrary user data. Only known structural words
    # may reach diagnostics; other names and all attribute values are omitted.
    if (
        isinstance(value, str)
        and value
        and len(value) <= 80
        and re.fullmatch(r"[a-zA-Z_.: -]+", value)
    ):
        words = re.split(r"[_.: -]+", value.lower())
        if words and all(word in _STRUCTURAL_WORDS for word in words if word):
            return value
    return "other"


class TelemetrySchemaDiagnostics:
    """Bounded, memory-only shapes; never raw bodies, IDs or arbitrary values."""

    def __init__(self, limit: int = 32):
        self.limit = max(1, min(limit, 64))
        self.lock = threading.RLock()
        self.schemas: OrderedDict[tuple, dict] = OrderedDict()
        self.records = 0
        self.omitted_shapes = 0

    def observe(self, payload: dict, signal: str) -> None:
        if signal not in {"logs", "traces"}:
            return
        span = signal == "traces"
        roots = payload.get("resourceSpans" if span else "resourceLogs", [])
        names_in_batch = {}
        if span:
            # These temporary lookup keys are discarded with the input batch;
            # diagnostics retain only the safe structural parent name.
            for root in roots if isinstance(roots, list) else []:
                if not isinstance(root, dict):
                    continue
                for scoped in root.get("scopeSpans", []):
                    if not isinstance(scoped, dict):
                        continue
                    for record in scoped.get("spans", []):
                        if isinstance(record, dict) and record.get("spanId"):
                            names_in_batch[record["spanId"]] = _schema_name(record.get("name"))
        for root in roots if isinstance(roots, list) else []:
            if not isinstance(root, dict):
                continue
            resource = _attributes((root.get("resource") or {}).get("attributes"))
            scopes = root.get("scopeSpans" if span else "scopeLogs", [])
            for scoped in scopes if isinstance(scopes, list) else []:
                if not isinstance(scoped, dict):
                    continue
                records = scoped.get("spans" if span else "logRecords", [])
                for record in records if isinstance(records, list) else []:
                    if not isinstance(record, dict):
                        continue
                    values = {**resource, **_attributes(record.get("attributes"))}
                    body = _any_value(record.get("body")) if not span else None
                    if isinstance(body, dict):
                        values.update(body)
                    values = _flatten_known_containers(values)
                    name = _event_name(record, values, span)
                    agent = _agent(values, name)
                    if agent == "unknown":
                        continue
                    fields = sorted(_SCHEMA_FIELDS.intersection(values))
                    timing = {
                        key: number
                        for key in (
                            "duration_ms",
                            "request.duration_ms",
                            "elapsed_ms",
                            "ttft_ms",
                            "time_to_first_token_ms",
                            "first_content_ms",
                            "first_text_ms",
                        )
                        if (number := _number(values.get(key))) is not None
                    }
                    begin = _datetime(_read(record, "startTimeUnixNano", "start_time_unix_nano"))
                    end = _datetime(_read(record, "endTimeUnixNano", "end_time_unix_nano"))
                    if span and begin and end and end >= begin:
                        timing["span_duration_ms"] = (end - begin).total_seconds() * 1000
                    safe_name = _schema_name(name)
                    key = (signal, agent, safe_name, tuple(fields))
                    with self.lock:
                        self.records += 1
                        if key not in self.schemas:
                            if len(self.schemas) >= self.limit:
                                self.omitted_shapes += 1
                                continue
                            self.schemas[key] = {
                                "signal": signal,
                                "agent": agent,
                                "name": safe_name,
                                "fields": fields,
                                "count": 0,
                            }
                        shape = self.schemas[key]
                        shape["count"] += 1
                        shape["timing"] = timing
                        shape["record_fields"] = [
                            field
                            for field in (
                                "traceId",
                                "spanId",
                                "parentSpanId",
                                "timeUnixNano",
                                "startTimeUnixNano",
                                "endTimeUnixNano",
                            )
                            if record.get(field)
                        ]
                        shape["parent_name"] = (
                            names_in_batch.get(record.get("parentSpanId"), "not_in_batch")
                            if span and record.get("parentSpanId")
                            else None
                        )

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "records": self.records,
                "omitted_shapes": self.omitted_shapes,
                "schemas": [
                    {
                        **shape,
                        "fields": list(shape["fields"]),
                        "record_fields": list(shape["record_fields"]),
                        "timing": dict(shape["timing"]),
                    }
                    for shape in self.schemas.values()
                ],
            }


def _normalize_record(record: dict, resource: dict, scope: dict, span: bool) -> dict | None:
    scope = scope if isinstance(scope, dict) else {}
    values = {
        **resource,
        **_attributes(scope.get("attributes")),
        **_attributes(record.get("attributes")),
    }
    # Some exporters place structured fields in a log body. We only ever read
    # the allowlisted fields below; the original body is never returned.
    if not span:
        body = _any_value(record.get("body"))
        if isinstance(body, dict):
            values.update(body)
    values = _flatten_known_containers(values)
    event_name = _event_name(record, values, span)
    agent = _agent(values, event_name)
    short_name = re.sub(r"^(?:claude_code|claude|codex)\.", "", event_name or "")
    kind = _NAMES.get(short_name)
    if kind is None or agent == "unknown":
        return None

    event_type = _text(
        _read(
            values, "event.kind", "kind", "event_type", "response.event_type", "event.type", "event"
        )
    )
    output_tokens = _count(
        values,
        "output_tokens",
        "output_token_count",
        "completion_tokens",
        "gen_ai.usage.output_tokens",
        "usage.output_tokens",
        "usage.completion_tokens",
        "token_usage.output_tokens",
        "last_token_usage.output_tokens",
    )
    # Nonterminal stream events have no token timing information and can occur
    # thousands of times. The collector only needs the completion.
    if (
        short_name in {"sse_event", "websocket_event"}
        and event_type
        not in {
            "response.completed",
            "response.failed",
            "response.incomplete",
            "completed",
            "failed",
            "incomplete",
        }
        and output_tokens is None
    ):
        return None

    trace_id = _identifier(
        _read(record, "traceId", "trace_id") or _read(values, "trace_id", "trace.id"), 32
    )
    span_id = _identifier(
        _read(record, "spanId", "span_id") or _read(values, "span_id", "span.id"), 16
    )
    parent_span_id = _identifier(_read(record, "parentSpanId", "parent_span_id"), 16)
    time_value = (
        _read(record, "startTimeUnixNano", "start_time_unix_nano")
        if span
        else _read(record, "timeUnixNano", "time_unix_nano")
    )
    stamp = _datetime(time_value) or _datetime(_read(values, "event.timestamp", "timestamp"))
    # Using ingestion time would make a delayed exporter appear faster/slower.
    # An event with no source timestamp cannot form a measurement.
    if stamp is None:
        return None
    end = _datetime(_read(record, "endTimeUnixNano", "end_time_unix_nano")) if span else None

    duration = _number(
        _read(values, "duration_ms", "interaction.duration_ms", "request.duration_ms", "elapsed_ms")
    )
    duration_scope = (
        "request"
        if kind == "request"
        and (agent == "claude" or (span and short_name in {"llm_request", "model_request"}))
        else kind
    )
    if short_name in {"sse_event", "websocket_event"}:
        # codex.sse_event.duration_ms describes a single stream event, not E2E.
        duration, duration_scope = None, "event"
    elif short_name in {"api_request", "websocket_request"} and agent == "codex":
        # Transport-request timing is not guaranteed to cover body consumption.
        duration_scope = "api_request"
    if span and end and end >= stamp:
        duration = (end - stamp).total_seconds() * 1000
    elif not span and duration is not None and duration_scope != "event":
        end = stamp
        stamp -= timedelta(milliseconds=duration)

    session_id = _text(
        _read(
            values,
            "session.id",
            "session_id",
            "conversation.id",
            "conversation_id",
            "thread.id",
            "thread_id",
        )
    )
    turn_id = _text(_read(values, "prompt.id", "turn.id", "turn_id", "prompt_id"))
    request_id = _text(
        _read(
            values, "request_id", "request.id", "gen_ai.response.id", "response.id", "response_id"
        )
    )
    client_request_id = _text(_read(values, "client_request_id", "client.request.id"))
    response_id = _text(
        _read(values, "response_id", "response.id", "gen_ai.response.id", "message.id")
    )
    tool_id = _text(_read(values, "tool_use_id", "gen_ai.tool.call.id", "call_id", "tool_call_id"))
    if kind == "turn" and not turn_id and span:
        turn_id = span_id

    success = _bool(_read(values, "success", "request.success"))
    raw_status = record.get("status") or {}
    status_code = _read(raw_status, "code") if isinstance(raw_status, dict) else None
    if (
        success is False
        or status_code in {2, "STATUS_CODE_ERROR", "ERROR"}
        or short_name == "api_error"
        or event_type in {"response.failed", "response.incomplete", "failed", "incomplete"}
    ):
        status = "error"
    elif (
        success is True
        or status_code in {1, "STATUS_CODE_OK", "OK"}
        or (span and end)
        or event_type in {"response.completed", "completed"}
        or (agent == "claude" and short_name == "api_request" and output_tokens is not None)
    ):
        status = "success"
    elif short_name in {"user_prompt", "turn.started"}:
        status = "running"
    else:
        status = "unknown"

    # If no explicit session correlation exists, isolate each trace rather than
    # silently mixing independent chats into a single "unknown" session.
    identity = {
        "agent": agent,
        "kind": kind,
        "request": request_id or client_request_id if kind == "request" else None,
        "tool": tool_id if kind == "tool" else None,
        "turn": turn_id if kind == "turn" else None,
    }
    identity["session"] = session_id or (f"trace:{trace_id}" if trace_id else None)
    # IDs identify individual observations, not requests. A log and a richer
    # trace for the same call must both reach the registry; request_id aliases
    # establish their common call identity. Only exact repeated observations
    # have the same ID, including exports with later cumulative usage updates.
    identity.update(
        {
            "name": short_name,
            "span": span_id,
            "timestamp": _iso(stamp),
            "end": _iso(end),
            "duration_ms": duration,
            "status": status,
            "output_tokens": output_tokens,
            "input_tokens": _count(
                values, "input_tokens", "input_token_count", "gen_ai.usage.input_tokens"
            ),
            "event_sequence": _text(_read(values, "event.sequence")),
        }
    )
    # Child timing spans intentionally remain separate from their tool parent.
    if short_name in {"tool.execution", "tool.blocked_on_user"}:
        identity["phase"] = short_name
    digest = hashlib.sha256(
        json.dumps(identity, sort_keys=True, ensure_ascii=True).encode()
    ).hexdigest()[:32]
    session_id = session_id or (f"trace:{trace_id}" if trace_id else f"unattributed:{digest}")
    tool_name = _text(_read(values, "tool_name_safe", "tool", "tool_name", "gen_ai.tool.name"))
    name = tool_name if kind == "tool" and tool_name else f"{agent}.{short_name}"
    transport = (
        "websocket"
        if short_name.startswith("websocket")
        else "sse"
        if short_name == "sse_event"
        else _text(_read(values, "transport"))
    )
    if transport not in {"sse", "websocket"}:
        transport = None

    return {
        "id": f"otel_{digest}",
        "agent": agent,
        "session_id": session_id,
        "turn_id": turn_id,
        "request_id": request_id,
        "client_request_id": client_request_id,
        "response_id": response_id,
        "tool_id": tool_id,
        "trace_id": trace_id,
        "span_id": span_id,
        "parent_span_id": parent_span_id,
        "kind": kind,
        "name": name,
        "phase": short_name if kind == "tool" else None,
        "model": _text(_read(values, "model", "gen_ai.request.model", "gen_ai.response.model")),
        "client_version": _text(
            _read(values, "app.version", "service.version", "client.version", "version")
        ),
        "timestamp": _iso(stamp),
        "end_time": _iso(end),
        "duration_ms": duration,
        "duration_scope": duration_scope,
        "status": status,
        "input_tokens": _count(
            values,
            "input_tokens",
            "input_token_count",
            "prompt_tokens",
            "gen_ai.usage.input_tokens",
            "usage.input_tokens",
            "usage.prompt_tokens",
            "token_usage.input_tokens",
            "last_token_usage.input_tokens",
        ),
        "output_tokens": output_tokens if kind == "request" else None,
        "reasoning_tokens": _count(
            values,
            "reasoning_tokens",
            "reasoning_token_count",
            "reasoning_output_tokens",
            "gen_ai.usage.reasoning_tokens",
            "usage.reasoning_tokens",
            "output_tokens_details.reasoning_tokens",
        ),
        "cache_read_tokens": _count(
            values,
            "cache_read_tokens",
            "cache_read_input_tokens",
            "cached_input_tokens",
            "cached_input_token_count",
            "cached_tokens",
            "cache_tokens",
            "gen_ai.usage.cache_read.input_tokens",
        ),
        "cache_creation_tokens": _count(
            values,
            "cache_creation_tokens",
            "cache_creation_input_tokens",
            "gen_ai.usage.cache_creation.input_tokens",
        ),
        "ttft_ms": _number(_read(values, "ttft_ms", "time_to_first_token_ms")),
        # first_content can be a thinking/tool block, never label it first text.
        "first_text_ms": _number(_read(values, "first_text_ms", "time_to_first_text_ms")),
        "first_content_ms": _number(_read(values, "first_content_ms")),
        "attempts": _count(values, "attempt", "attempts", "request.attempt"),
        "http_status": _count(
            values, "status_code", "http.status_code", "http.response.status_code"
        ),
        "source": "otel",
        "transport": transport,
    }


def normalize_otlp(payload: dict, signal: str) -> list[dict]:
    """Return safe per-call, per-tool and per-turn Agent measurements.

    Duplicate events within an export are collapsed by a stable correlation ID.
    Events without an official Agent name or source timestamp are ignored.
    No token-per-second value is inferred from stream-event timings.
    """
    if signal not in {"logs", "traces"}:
        raise ValueError("Only OTLP logs and traces are supported")
    roots = (
        _read(payload, "resourceLogs", "resource_logs")
        if signal == "logs"
        else _read(payload, "resourceSpans", "resource_spans")
    )
    if not isinstance(roots, list):
        return []
    results: dict[str, dict] = {}
    for root in roots:
        if not isinstance(root, dict):
            continue
        resource = _attributes(_read(root.get("resource") or {}, "attributes"))
        scopes = (
            _read(root, "scopeLogs", "scope_logs", "instrumentationLibraryLogs")
            if signal == "logs"
            else _read(root, "scopeSpans", "scope_spans", "instrumentationLibrarySpans")
        )
        for scoped in scopes if isinstance(scopes, list) else []:
            if not isinstance(scoped, dict):
                continue
            scope = scoped.get("scope") or scoped.get("instrumentationLibrary") or {}
            records = (
                _read(scoped, "logRecords", "log_records")
                if signal == "logs"
                else scoped.get("spans")
            )
            for record in records if isinstance(records, list) else []:
                if not isinstance(record, dict):
                    continue
                event = _normalize_record(record, resource, scope, signal == "traces")
                if event:
                    previous = results.get(event["id"])
                    results[event["id"]] = (
                        merge_measurements(previous, event) if previous else event
                    )
    return list(results.values())


def merge_measurements(existing: dict, incoming: dict) -> dict:
    """Merge duplicate observations without adding cumulative token counters.

    Callers must establish identity first. Independent requests remain distinct.
    A complete request span is preferred over a transport-only log duration.
    """
    result = dict(existing)
    prefer_existing_timing = (
        existing.get("duration_scope") == "request" and incoming.get("duration_scope") != "request"
    )
    timing_keys = {"timestamp", "end_time", "duration_ms", "duration_scope"}
    for key, value in incoming.items():
        if value is None or (prefer_existing_timing and key in timing_keys):
            continue
        if key in {
            "input_tokens",
            "output_tokens",
            "reasoning_tokens",
            "cache_read_tokens",
            "cache_creation_tokens",
        }:
            previous = result.get(key)
            # Updates are cumulative snapshots; use max rather than summation.
            result[key] = max(previous, value) if isinstance(previous, (int, float)) else value
        elif (
            key == "status"
            and value in {"running", "unknown"}
            and result.get("status") in {"success", "error"}
        ):
            continue
        else:
            result[key] = value
    return result
