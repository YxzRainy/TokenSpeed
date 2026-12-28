"""Correlate Codex's native sampling topology without reading model/tool content.

Verified against openai/codex rust-v0.166.0-alpha.5.1 (f79b26c):
core/src/session/turn.rs creates one ``stream_request`` and ``receiving_stream``
under ``try_run_sampling_request``. Only the Completed ``handle_responses``
records usage. The observation window starts at client_session.stream() and
ends after that Completed event is handled; it includes setup/wait/consumption,
not just model decoding. These auxiliary records never join log usage totals.
"""

import hashlib
import re
import threading
import uuid
from collections import OrderedDict, defaultdict
from time import monotonic

from tokenspeed.telemetry import _attributes, _datetime, _identifier, _number, _read, _text

_NAMES = {
    "try_run_sampling_request",
    "stream_request",
    "receiving_stream",
    "handle_responses",
    "codex.sampling",
}


def _id(value, length):
    identifier = _identifier(value, length)
    return identifier if identifier and re.fullmatch(rf"[0-9a-f]{{{length}}}", identifier) else None


def _tokens(values, *keys):
    value = _number(_read(values, *keys))
    return int(value) if value is not None and value.is_integer() else None


def _session(values):
    explicit = _text(
        _read(values, "conversation.id", "session.id", "conversation_id", "session_id")
    )
    if explicit:
        return explicit
    thread = _text(values.get("thread_id"))
    if thread:
        try:
            return str(uuid.UUID(thread))
        except ValueError:
            pass
    # thread.id is normally the OS/Rust execution thread, not a Codex chat.
    return None


class CodexTraceCorrelator:
    def __init__(self, max_nodes=2048, ttl_seconds=600):
        self.max_nodes = max(4, min(max_nodes, 8192))
        self.ttl_seconds = max(1, min(ttl_seconds, 3600))
        self.nodes = OrderedDict()
        self.emitted = OrderedDict()
        self.lock = threading.RLock()
        self.pending_reasons = {}
        self.emitted_total = 0
        self.temporal_checks = []

    def clear(self):
        with self.lock:
            self.nodes.clear()
            self.emitted.clear()
            self.pending_reasons.clear()
            self.temporal_checks.clear()

    def diagnostics(self):
        with self.lock:
            names = defaultdict(int)
            for _, node in self.nodes.values():
                names[node["name"]] += 1
            return {
                "cached_nodes": len(self.nodes),
                "max_nodes": self.max_nodes,
                "ttl_seconds": self.ttl_seconds,
                "node_names": dict(names),
                "emitted_total": self.emitted_total,
                "pending_reasons": dict(self.pending_reasons),
                "temporal_checks": [dict(check) for check in self.temporal_checks],
            }

    def observe(self, payload, signal):
        if signal != "traces":
            return []
        now = monotonic()
        with self.lock:
            for cache in (self.nodes, self.emitted):
                expired = [key for key, entry in cache.items() if now - entry[0] > self.ttl_seconds]
                for key in expired:
                    cache.pop(key, None)
            for root in payload.get("resourceSpans", []):
                if not isinstance(root, dict):
                    continue
                resource = _attributes((root.get("resource") or {}).get("attributes"))
                service = str(resource.get("service.name") or "").lower()
                if "codex" not in service:
                    continue
                for scoped in root.get("scopeSpans", []):
                    if not isinstance(scoped, dict):
                        continue
                    for record in scoped.get("spans", []):
                        if not isinstance(record, dict) or record.get("name") not in _NAMES:
                            continue
                        values = {**resource, **_attributes(record.get("attributes"))}
                        output = _tokens(values, "gen_ai.usage.output_tokens")
                        if record["name"] == "handle_responses" and output is None:
                            continue
                        trace = _id(record.get("traceId"), 32)
                        span = _id(record.get("spanId"), 16)
                        parent = _id(record.get("parentSpanId"), 16)
                        start = _datetime(record.get("startTimeUnixNano"))
                        end = _datetime(record.get("endTimeUnixNano"))
                        if (
                            not trace
                            or not span
                            or (not parent and record["name"] != "try_run_sampling_request")
                            or not start
                            or not end
                            or end < start
                        ):
                            continue
                        node = {
                            "name": record["name"],
                            "trace": trace,
                            "span": span,
                            "parent": parent,
                            "start": start,
                            "end": end,
                            "session_id": _session(values),
                            "model": _text(_read(values, "model", "gen_ai.request.model")),
                            "client_version": _text(
                                _read(values, "service.version", "app.version")
                            ),
                            "input_tokens": _tokens(values, "gen_ai.usage.input_tokens"),
                            "output_tokens": output,
                            "reasoning_tokens": _tokens(
                                values, "codex.usage.reasoning_output_tokens"
                            ),
                            "cache_read_tokens": _tokens(
                                values, "gen_ai.usage.cache_read.input_tokens"
                            ),
                        }
                        key = (trace, span)
                        previous = self.nodes.get(key)
                        if previous and previous[1] != node:
                            # Conflicting final spans cannot establish a unique request.
                            previous[1]["invalid"] = True
                            continue
                        self.nodes[key] = (now, node)
                        self.nodes.move_to_end(key)
                        while len(self.nodes) > self.max_nodes:
                            self.nodes.popitem(last=False)
            return self._complete(now)

    def _complete(self, now):
        children = defaultdict(list)
        roots = []
        for _, node in self.nodes.values():
            if node.get("invalid"):
                continue
            children[(node["trace"], node["parent"])].append(node)
            if node["name"] == "try_run_sampling_request":
                roots.append(node)
        results = []
        pending = defaultdict(int)
        temporal_checks = []
        for root in roots:
            root_key = (root["trace"], root["span"])
            if root_key in self.emitted:
                continue
            direct = children[root_key]
            streams = [node for node in direct if node["name"] == "stream_request"]
            receivers = [node for node in direct if node["name"] == "receiving_stream"]
            if len(streams) != 1 or len(receivers) != 1:
                pending["missing_or_ambiguous_stream_receiver"] += 1
                continue
            stream, receiver = streams[0], receivers[0]
            identities = [node for node in direct if node["name"] == "codex.sampling"]
            if len(identities) > 1:
                pending["ambiguous_sampling_identity"] += 1
                continue
            completed = [
                node
                for node in children[(root["trace"], receiver["span"])]
                if node["name"] == "handle_responses" and node["output_tokens"] is not None
            ]
            if len(completed) != 1:
                pending["missing_or_ambiguous_completion"] += 1
                continue
            terminal = completed[0]
            nodes = (root, stream, receiver, terminal, *identities)
            sessions = {node["session_id"] for node in nodes if node["session_id"]}
            if len(sessions) != 1:
                pending["missing_or_conflicting_session"] += 1
                continue
            if not (
                root["start"]
                <= stream["start"]
                <= stream["end"]
                <= receiver["start"]
                <= terminal["start"]
                <= terminal["end"]
                <= receiver["end"]
                <= root["end"]
            ):
                pending["invalid_temporal_order"] += 1
                temporal_checks.append(
                    {
                        "stream_ms": (stream["end"] - stream["start"]).total_seconds() * 1000,
                        "stream_to_receive_ms": (receiver["start"] - stream["end"]).total_seconds()
                        * 1000,
                        "receive_to_terminal_ms": (
                            terminal["start"] - receiver["start"]
                        ).total_seconds()
                        * 1000,
                        "terminal_to_receive_end_ms": (
                            receiver["end"] - terminal["end"]
                        ).total_seconds()
                        * 1000,
                        "receive_to_root_end_ms": (root["end"] - receiver["end"]).total_seconds()
                        * 1000,
                    }
                )
                continue
            duration_ms = (terminal["end"] - stream["start"]).total_seconds() * 1000
            if duration_ms <= 0:
                continue
            identifier = hashlib.sha256(":".join(root_key).encode()).hexdigest()[:32]
            results.append(
                {
                    "id": f"codex_trace_{identifier}",
                    "session_id": sessions.pop(),
                    "agent": "codex",
                    "source": "otel_trace",
                    "status": "success",
                    "connection_id": "otel_trace",
                    "connection_name": "Codex · 本机观测",
                    "model": root["model"] or stream["model"] or terminal["model"] or "模型未知",
                    "client_version": root["client_version"] or terminal["client_version"],
                    "protocol": "otel",
                    "transport": "native_trace",
                    "timing_source": "codex_trace_observed",
                    "correlation_basis": "codex_sampling_conversation_v1",
                    "duration_scope": "client_observed_request",
                    "started_at": stream["start"].isoformat(),
                    "end_time": terminal["end"].isoformat(),
                    "duration_ms": round(duration_ms, 3),
                    "input_tokens": terminal["input_tokens"],
                    "output_tokens": terminal["output_tokens"],
                    "reasoning_tokens": terminal["reasoning_tokens"],
                    "cache_read_tokens": terminal["cache_read_tokens"],
                    "token_source": "usage",
                    "avg_tps": round(terminal["output_tokens"] * 1000 / duration_ms, 3),
                    "ttft_ms": None,
                    "first_text_ms": None,
                    "streaming_tps": None,
                }
            )
            self.emitted[root_key] = (now, None)
            self.emitted_total += 1
            while len(self.emitted) > self.max_nodes:
                self.emitted.popitem(last=False)
        self.pending_reasons = dict(pending)
        self.temporal_checks = temporal_checks[-8:]
        return results
