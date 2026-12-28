"""Correlate measurement metadata without retaining prompts or raw telemetry."""

from datetime import UTC, datetime, timedelta
from time import monotonic

from tokenspeed.codex_settings import REASONING_EFFORTS
from tokenspeed.local_sources import DATABASE_REQUESTS, LOCAL_SOURCES, REQUEST_AGENTS
from tokenspeed.stats import summarize
from tokenspeed.storage import Store

_ALIAS_KEYS = ("request_id", "response_id", "server_request_id", "client_request_id")
_TOKEN_KEYS = (
    "input_tokens",
    "output_tokens",
    "reasoning_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
)
_UNATTRIBUTED = ("proxy-unattributed:", "unattributed:", "trace:")


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _aliases(event: dict) -> set[str]:
    return {str(event[key]) for key in _ALIAS_KEYS if event.get(key)} | set(
        event.get("request_aliases", [])
    )


def _time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(UTC) if stamp.tzinfo else None
    except (TypeError, ValueError):
        return None


def _earlier(first: str | None, second: str | None) -> str:
    a, b = _time(first), _time(second)
    if a and b:
        return first if a <= b else second
    return first if a else second if b else utc_now()


def _later(first: str | None, second: str | None) -> str:
    a, b = _time(first), _time(second)
    if a and b:
        return first if a >= b else second
    return first if a else second if b else utc_now()


def _unattributed(session_id: str) -> bool:
    return session_id.startswith(_UNATTRIBUTED)


def _timing_rank(event: dict) -> int:
    if event.get("source") == "proxy":
        return 3
    if event.get("duration_scope") == "request":
        return 2
    return 0


def _request_end(event: dict) -> str | None:
    if event.get("end_time"):
        return event["end_time"]
    start = _time(event.get("timestamp") or event.get("started_at"))
    duration = event.get("duration_ms")
    if start and isinstance(duration, (int, float)) and duration >= 0 and _timing_rank(event):
        return (start + timedelta(milliseconds=duration)).isoformat()
    return event.get("timestamp") or event.get("started_at")


class AgentRegistry:
    def __init__(self, store: Store):
        self.store = store
        self.observing = True
        self._headers = None
        self._revision = 0
        self.received = 0
        self.last_received: str | None = None

    @property
    def observing(self) -> bool:
        return self._observing

    @observing.setter
    def observing(self, enabled: bool) -> None:
        with self.store.lock:
            if enabled and not getattr(self, "_observing", False):
                self.observation_started_at = _time(utc_now())
                self.observation_monotonic = monotonic()
                self.observation_paused_monotonic = None
            elif not enabled and getattr(self, "_observing", False):
                self.observation_paused_monotonic = monotonic()
            self._observing = bool(enabled)

    def ingest(self, events: list[dict]) -> None:
        with self.store.lock:
            if not self.observing:
                return
            native_sessions = {}
            for event in events:
                agent, source = event.get("agent"), event.get("source")
                session_id = event.get("session_id", "")
                if (
                    event.get("kind") == "session_title"
                    and source == "zcode_local"
                    and agent == "zcode"
                ):
                    session = native_sessions.get(session_id) or self.store.get("agent", session_id)
                    if session and session.get("source") == source:
                        calls = session["calls"]
                        visible = [call for call in calls if call["id"] != event["id"]]
                        if len(visible) != len(calls):
                            session["calls"] = visible
                            native_sessions[session_id] = session
                    continue
                if (
                    event.get("kind") == "request"
                    and agent in REQUEST_AGENTS
                    and source == agent + "_local"
                    and session_id.startswith(agent + ":local:")
                    and _aliases(event) <= {event.get("id")}
                ):
                    if session_id not in native_sessions:
                        native_sessions[session_id] = self.store.get(
                            "agent", session_id
                        ) or self._new_session(session_id, event)
                    self._ingest_one(event, native_sessions[session_id])
                else:
                    self._ingest_one(event)
            # Large native history imports should not serialize/rewrite a growing
            # session document for every response. Per-turn records are independent.
            for session in native_sessions.values():
                session["calls"].sort(
                    key=lambda call: (
                        call.get("end_time") or call.get("started_at") or "",
                        call["id"],
                    )
                )
                if session["agent"] == "workbuddy" and session["calls"]:
                    newest = session["calls"][-1]
                    session["model"] = newest.get("model") or session.get("model")
                self._refresh(session)
                self._save(session)

    def ingest_trace_calls(self, calls: list[dict]) -> None:
        """Keep native trace observations separate from log-based usage totals."""
        with self.store.lock:
            if not self.observing:
                return
            for call in calls:
                session_id = call.get("session_id")
                if not session_id or str(session_id).isdigit() or not call.get("id"):
                    continue
                session = self.store.get("agent", session_id) or self._new_session(
                    session_id,
                    {"timestamp": call["started_at"], "agent": "codex", "source": "otel"},
                )
                trace_calls = session.setdefault("trace_calls", [])
                if any(existing["id"] == call["id"] for existing in trace_calls):
                    continue
                trace_calls.append(
                    {key: value for key, value in call.items() if key != "session_id"}
                )
                self.received += 1
                self.last_received = utc_now()
                session["trace_calls"] = sorted(
                    trace_calls, key=lambda item: item["end_time"], reverse=True
                )[:1000]
                session["agent"] = "codex"
                session["client_version"] = call.get("client_version") or session.get(
                    "client_version"
                )
                session["model"] = call.get("model") or session.get("model")
                session["started_at"] = _earlier(session.get("started_at"), call["started_at"])
                session["last_seen"] = _later(session.get("last_seen"), call["end_time"])
                session["sources"] = sorted(set(session.get("sources", [])) | {"otel"})
                session["source"] = "merged" if len(session["sources"]) > 1 else "otel"
                self._refresh(session)
                self._save(session)

    def _new_session(self, session_id: str, event: dict) -> dict:
        stamp = event.get("timestamp") or utc_now()
        return {
            "id": session_id,
            "agent": event.get("agent", "unknown"),
            "started_at": stamp,
            "last_seen": stamp,
            "source": event.get("source", "otel"),
            "sources": [],
            "calls": [],
            "tools": [],
            "turns": [],
            "capabilities": [],
            "event_ids": [],
        }

    def _resolve_session(self, session_id: str, event: dict) -> dict:
        session = self.store.get("agent", session_id) or self._new_session(session_id, event)
        aliases = _aliases(event) if event.get("kind") == "request" else set()
        if not aliases:
            return session
        # An attributed request can only promote unattributed calls. Avoid
        # decoding the entire telemetry archive under the shared writer lock.
        if _unattributed(session_id):
            others = self.store.list("agent")
        else:
            others = [
                item
                for key in self.store.ids("agent")
                if _unattributed(key) and (item := self.store.get("agent", key))
            ]
        # Never join two attributed sessions by timestamp/model or an ID reused
        # by a gateway. Only incomplete proxy/trace groups can be promoted.
        if _unattributed(session_id):
            for other in others:
                if other["id"] == session_id or _unattributed(other["id"]):
                    continue
                if any(
                    aliases.intersection(call.get("request_aliases", [])) for call in other["calls"]
                ):
                    session = other
                    break
        if _unattributed(session["id"]):
            return session
        for other in others:
            if other["id"] == session["id"] or not _unattributed(other["id"]):
                continue
            matches = [
                call
                for call in other["calls"]
                if aliases.intersection(call.get("request_aliases", []))
            ]
            if not matches:
                continue
            for call in matches:
                self._request(session, call)
                session["started_at"] = _earlier(session["started_at"], call.get("started_at"))
                session["last_seen"] = _later(session["last_seen"], _request_end(call))
            session["event_ids"] = list(
                dict.fromkeys(session.get("event_ids", []) + other.get("event_ids", []))
            )[-4000:]
            session["sources"] = sorted(
                set(session.get("sources", []))
                | set(other.get("sources", [other.get("source", "proxy")]))
            )
            other["calls"] = [call for call in other["calls"] if call not in matches]
            if other["calls"] or other["tools"] or other["turns"]:
                self._refresh(other)
                self._save(other)
            else:
                self.store.delete("agent", other["id"])
                if self._headers is not None:
                    self._headers.pop(other["id"], None)
        return session

    def _ingest_one(self, event: dict, batch_session: dict | None = None) -> None:
        if not event.get("id") or event.get("kind") not in {"request", "tool", "turn", "session"}:
            return
        self.received += 1
        self.last_received = utc_now()
        session_id = event.get("session_id") or f"unattributed:{event['id']}"
        session = (
            batch_session if batch_session is not None else self._resolve_session(session_id, event)
        )
        native_update = (
            event.get("kind") == "request"
            and (
                event.get("agent"),
                event.get("source"),
            )
            in DATABASE_REQUESTS
        )
        if event["id"] in session["event_ids"] and not native_update:
            if event.get("source") == "workbuddy_local" and event.get("request_effort"):
                # A later scan of a rotated file may supply the request
                # metadata for a completion that was already accounted for.
                for call in session["calls"]:
                    if call["id"] == event["id"]:
                        self._merge_workbuddy_effort(call, event)
                        break
            return
        session["event_ids"] = (session["event_ids"] + [event["id"]])[-4000:]
        if event.get("agent") not in {None, "unknown"}:
            session["agent"] = event["agent"]
        session["client_version"] = event.get("client_version") or session.get("client_version")
        session["model"] = event.get("model") or session.get("model")
        session["started_at"] = _earlier(session["started_at"], event.get("timestamp"))
        session["last_seen"] = _later(session["last_seen"], _request_end(event))
        source = event.get("source", "otel")
        session["sources"] = sorted(set(session.get("sources", [])) | {source})
        session["source"] = "merged" if len(session["sources"]) > 1 else source
        if event["kind"] == "request":
            self._request(session, event)
        elif event["kind"] == "tool":
            self._tool(session, event)
        elif event["kind"] == "turn":
            self._turn(session, event)
        if batch_session is None:
            self._refresh(session)
            self._save(session)

    @staticmethod
    def _merge_workbuddy_effort(current: dict, event: dict) -> None:
        if event.get("request_effort") in REASONING_EFFORTS and (
            sent := _time(event.get("request_effort_at"))
        ):
            current.update(
                request_effort=event["request_effort"], request_effort_at=sent.isoformat()
            )

    @staticmethod
    def _merge_call(current: dict, event: dict) -> None:
        old_rank, new_rank = _timing_rank(current), _timing_rank(event)
        cli_buffered = any(
            record.get("transport") == "cli_buffered"
            or record.get("timing_source") == "cli_buffered"
            for record in (current, event)
        )
        current["request_aliases"] = sorted(_aliases(current) | _aliases(event))
        if event.get("source") == "workbuddy_local":
            AgentRegistry._merge_workbuddy_effort(current, event)
        for field in (
            "model",
            "client_version",
            "response_id",
            "server_request_id",
            "request_id",
            "client_request_id",
            "turn_id",
            "transport",
            "clock_source",
            "attempts",
            "first_content_ms",
        ):
            if event.get(field) is not None:
                current[field] = event[field]
        for field in _TOKEN_KEYS:
            if event.get(field) is not None:
                current[field] = max(current.get(field) or 0, event[field])
        if current.get("output_tokens") is not None:
            current["token_source"] = "usage"
        if new_rank > 0 and new_rank >= old_rank:
            for field in (
                "duration_ms",
                "ttft_ms",
                "first_text_ms",
                "text_chars",
                "reasoning_chars",
                "tool_chars",
            ):
                if event.get(field) is not None:
                    current[field] = event[field]
            if event.get("duration_ms") is not None:
                current["duration_scope"] = "request"
                current["timing_source"] = (
                    "client"
                    if new_rank == 3
                    else event["source"]
                    if event.get("agent") in REQUEST_AGENTS
                    and event.get("source") == event["agent"] + "_local"
                    else "otel"
                )
                current["started_at"] = (
                    event.get("timestamp") or event.get("started_at") or current.get("started_at")
                )
                current["end_time"] = _request_end(event) or current.get("end_time")
        elif new_rank == 0 and old_rank == 0:
            if event.get("duration_scope") in {"event", "api_request"}:
                current["duration_scope"] = event["duration_scope"]
            if (
                event.get("source") == "otel"
                and event.get("duration_scope") == "event"
                and event.get("status") in {"success", "error", "cancelled"}
                and _time(event.get("timestamp"))
            ):
                # A terminal stream event timestamp is a completion timestamp,
                # never a request start or a complete request duration.
                current["end_time"] = _later(current.get("end_time"), event["timestamp"])
                current["completion_time_source"] = "otel_terminal_event"
        for field in ("ttft_ms", "first_text_ms"):
            if current.get(field) is None and event.get(field) is not None:
                current[field] = event[field]
        if not current.get("started_at"):
            current["started_at"] = event.get("timestamp") or event.get("started_at") or utc_now()
        incoming_status = event.get("status")
        if incoming_status not in {None, "unknown", "running"} and (
            new_rank >= old_rank or current.get("status") in {"unknown", "running", None}
        ):
            current["status"] = incoming_status
        elif current.get("status") in {"unknown", None} and incoming_status == "running":
            current["status"] = "running"
        if event.get("source") == "proxy":
            current["source"] = "proxy"
            for field in ("connection_id", "connection_name", "protocol"):
                if event.get(field):
                    current[field] = event[field]
        duration = current.get("duration_ms")
        if (
            current.get("status") == "success"
            and current.get("duration_scope") == "request"
            and duration
            and current.get("output_tokens") is not None
        ):
            current["avg_tps"] = round(current["output_tokens"] * 1000 / duration, 3)
        else:
            current["avg_tps"] = None
        if cli_buffered:
            current.update(
                transport="cli_buffered",
                timing_source="cli_buffered",
                ttft_ms=None,
                first_text_ms=None,
                last_generation_ms=None,
                streaming_tps=None,
            )

    def _request(self, session: dict, event: dict) -> None:
        aliases = _aliases(event)
        matching = [
            call
            for call in session["calls"]
            if aliases.intersection(call.get("request_aliases", [])) or call["id"] == event["id"]
        ]
        current = (
            matching[0]
            if matching
            else {
                "id": event["id"],
                "connection_id": event.get("connection_id", "otel"),
                "connection_name": event.get("connection_name") or "Agent 遥测",
                "protocol": event.get("protocol", "otel"),
                "source": event.get("source", "otel"),
                "token_source": "missing",
                "avg_tps": None,
                "streaming_tps": None,
                "ttft_ms": None,
                "first_text_ms": None,
                "duration_ms": None,
                "input_tokens": None,
                "output_tokens": None,
                "reasoning_tokens": None,
                "cache_read_tokens": None,
                "cache_creation_tokens": None,
                "text_chars": 0,
                "reasoning_chars": 0,
                "tool_chars": 0,
                "status": "unknown",
                "request_aliases": [],
            }
        )
        # A final trace can bridge formerly disjoint client/server IDs.
        for duplicate in matching[1:]:
            self._merge_call(current, duplicate)
            session["calls"].remove(duplicate)
        self._merge_call(current, event)
        if not matching:
            session["calls"].append(current)

    @staticmethod
    def _span_values(event: dict) -> dict:
        return {
            "name": event.get("name", "unknown"),
            "start_time": event.get("timestamp"),
            "end_time": event.get("end_time"),
            "duration_ms": event.get("duration_ms"),
            "status": event.get("status", "unknown"),
            "span_id": event.get("span_id"),
            "parent_span_id": event.get("parent_span_id"),
            "turn_id": event.get("turn_id"),
            "tool_id": event.get("tool_id"),
            "phase": event.get("phase"),
        }

    @staticmethod
    def _merge_span(existing: dict, values: dict) -> None:
        complete = existing.get("end_time") is not None and existing.get("duration_ms") is not None
        incoming_complete = (
            values.get("end_time") is not None and values.get("duration_ms") is not None
        )
        for key, value in values.items():
            if value is None:
                continue
            if (
                key == "status"
                and value in {"unknown", "running"}
                and existing.get("status") in {"success", "error", "cancelled"}
            ):
                continue
            if (
                complete
                and not incoming_complete
                and key in {"start_time", "end_time", "duration_ms"}
            ):
                continue
            existing[key] = value

    def _turn(self, session: dict, event: dict) -> None:
        turn_id, span_id = event.get("turn_id"), event.get("span_id")
        existing = next(
            (
                turn
                for turn in session["turns"]
                if (turn_id and turn.get("turn_id") == turn_id)
                or (span_id and turn.get("span_id") == span_id)
                or turn["id"] == event["id"]
            ),
            None,
        )
        values = self._span_values(event)
        values["boundary_complete"] = bool(
            event.get("end_time") and event.get("duration_ms") is not None
        )
        if existing:
            if existing.get("boundary_complete"):
                values.pop("boundary_complete", None)
            self._merge_span(existing, values)
        else:
            session["turns"].append({"id": turn_id or span_id or event["id"], **values})

    def _tool(self, session: dict, event: dict) -> None:
        tool_id, span_id = event.get("tool_id"), event.get("span_id")
        phase = event.get("phase") or "tool"
        is_child = phase in {"tool.execution", "tool.blocked_on_user"}
        parent_id = event.get("parent_span_id") if is_child else None
        existing = next(
            (
                tool
                for tool in session["tools"]
                if (tool_id and tool.get("tool_id") == tool_id)
                or (span_id and tool.get("span_id") == span_id)
                or (parent_id and tool.get("span_id") == parent_id)
                or tool["id"] == event["id"]
            ),
            None,
        )
        if existing is None:
            existing = {
                "id": tool_id or parent_id or span_id or event["id"],
                "name": event.get("name", "unknown"),
                "tool_id": tool_id,
                "span_id": parent_id if is_child else span_id,
                "parent_span_id": None if is_child else event.get("parent_span_id"),
                "turn_id": event.get("turn_id"),
                "start_time": event.get("timestamp"),
                "end_time": None,
                "duration_ms": None,
                "status": "unknown",
                "phase": "tool",
                "phases": [],
                "has_complete_span": False,
            }
            session["tools"].append(existing)
        if tool_id:
            existing["tool_id"] = tool_id
        if not is_child:
            values = self._span_values(event)
            # The trace parent covers the full lifetime. A log records execution
            # and cannot erase the parent's permission-wait timing.
            if not existing.get("has_complete_span") or (phase == "tool" and span_id):
                self._merge_span(existing, values)
                existing["has_complete_span"] = bool(
                    phase == "tool" and span_id and event.get("end_time")
                )
            elif event.get("name") and not event["name"].startswith(("claude.", "codex.")):
                existing["name"] = event["name"]
        if is_child or phase == "tool_result":
            values = self._span_values(event)
            values["phase"] = "tool.execution" if phase == "tool_result" else phase
            phases = existing["phases"]
            child = next(
                (
                    item
                    for item in phases
                    if (span_id and item.get("span_id") == span_id)
                    or (
                        item["phase"] == values["phase"]
                        and (not span_id or not item.get("span_id"))
                    )
                ),
                None,
            )
            if child:
                self._merge_span(child, values)
            else:
                phases.append({"id": span_id or f"{existing['id']}:{values['phase']}", **values})

    @staticmethod
    def _refresh(session: dict) -> None:
        session["calls"], session["tools"], session["turns"] = (
            session["calls"][-1000:],
            session["tools"][-1000:],
            session["turns"][-500:],
        )
        summary = summarize(session["calls"])
        session["request_count"], session["output_tokens"], session["avg_tps"] = (
            len(session["calls"]),
            summary["output_tokens"],
            summary["avg_tps"],
        )
        session["capabilities"] = ["用量"] if summary["output_tokens"] is not None else []
        if any(call.get("ttft_ms") is not None for call in session["calls"]):
            session["capabilities"].append("首响应")
        if session["tools"]:
            session["capabilities"].append("工具时间线")
        if any(turn.get("boundary_complete") for turn in session["turns"]):
            session["capabilities"].append("回合边界")
        if any(
            call.get("source") == "proxy"
            and call.get("transport") != "cli_buffered"
            and call.get("timing_source") != "cli_buffered"
            for call in session["calls"]
        ):
            session["capabilities"].append("流式采集")
        if session.get("trace_calls"):
            session["capabilities"].append("本机观测计时")

    @staticmethod
    def _hidden(session):
        agent = session.get("agent")
        if agent and agent not in LOCAL_SOURCES and session.get("source") == f"{agent}_local":
            return True
        return (
            str(session.get("id", "")).isdigit()
            and session.get("trace_calls")
            and not session.get("calls")
            and not session.get("tools")
            and not session.get("turns")
        )

    def _save(self, session):
        self.store.put("agent", session)
        if self._headers is not None:
            self._update_header(session)

    def _update_header(self, session):
        if self._hidden(session):
            self._headers.pop(session["id"], None)
            return
        header = {
            key: session.get(key)
            for key in (
                "id",
                "agent",
                "source",
                "client_version",
                "model",
                "started_at",
                "last_seen",
                "request_count",
                "capabilities",
            )
        }
        self._revision += 1
        header.update(
            calls=[], tools=[], turns=[], details_pending=True, details_version=self._revision
        )
        self._headers[session["id"]] = header

    def overview(self):
        with self.store.lock:
            if self._headers is None:
                sessions = self.store.list("agent")
                self._headers = {}
                for session in sessions:
                    self._update_header(session)
            return {
                "observing": self.observing,
                "sessions": sorted(
                    (dict(row) for row in self._headers.values()),
                    key=lambda row: row.get("last_seen") or "",
                    reverse=True,
                ),
                "diagnostics": self.diagnostics(),
            }

    def snapshot(self, session_id: str | None = None) -> dict:
        with self.store.lock:
            if session_id is None:
                sessions = self.store.list("agent")
            else:
                session = self.store.get("agent", session_id)
                sessions = [session] if session else []
            sessions = [session for session in sessions if not self._hidden(session)]
            connections = {
                connection["id"]: connection for connection in self.store.list("connection")
            }
            buffered_connections = {
                connection["id"]
                for connection in connections.values()
                if connection.get("source_kind") in {"codex_cli", "qoder_cli"}
            }
            for session in sessions:
                for call in session.get("calls", []):
                    if call.get("connection_id") in buffered_connections:
                        # Older bridge records predate the transport marker.
                        # Correct the public projection without rewriting history.
                        self._merge_call(call, {"transport": "cli_buffered"})
                    call["speed_unavailable_reason"] = self._speed_unavailable_reason(call)
                self._refresh(session)
                session["speed_unavailable_reason"] = (
                    None
                    if session["avg_tps"] is not None
                    else "缺少请求计时"
                    if any(
                        call.get("status") == "success" and call.get("output_tokens") is not None
                        for call in session["calls"]
                    )
                    else next(
                        (
                            call["speed_unavailable_reason"]
                            for call in reversed(session["calls"])
                            if call.get("speed_unavailable_reason")
                        ),
                        "尚无调用",
                    )
                )
                session.update(self._throughput(session, connections))
                session.pop("event_ids", None)
            sessions.sort(
                key=lambda session: (
                    _time(session.get("last_seen"))
                    or _time(session.get("started_at"))
                    or datetime.min.replace(tzinfo=UTC)
                ),
                reverse=True,
            )
            return {
                "observing": self.observing,
                "sessions": sessions,
                "diagnostics": self.diagnostics(),
            }

    def _throughput(self, session: dict, connections: dict) -> dict:
        clock_now = self.observation_paused_monotonic
        if clock_now is None:
            clock_now = monotonic()
        elapsed_ms = max(0, (clock_now - self.observation_monotonic) * 1000)
        window_ms = min(60000.0, elapsed_ms)
        result = {
            "throughput_tps": None,
            "throughput_window_ms": round(window_ms, 3),
            "throughput_output_tokens": 0,
            "throughput_known_samples": 0,
        }
        if (
            session.get("agent") != "codex"
            or session.get("source") not in {"otel", "merged"}
            or session.get("id", "").startswith(
                ("subscription-test:", "proxy-unattributed:", "unattributed:")
            )
        ):
            return result
        observed_now = self.observation_started_at + timedelta(milliseconds=elapsed_ms)
        window_start = observed_now - timedelta(milliseconds=window_ms)
        for call in session.get("calls", []):
            tokens = call.get("output_tokens")
            connection_id = call.get("connection_id", "")
            connection = connections.get(connection_id, {})
            if (
                call.get("status") != "success"
                or not isinstance(tokens, int)
                or isinstance(tokens, bool)
                or tokens < 0
                or call.get("source") not in {"otel", "proxy"}
                or call.get("transport") == "cli_buffered"
                or call.get("timing_source") == "cli_buffered"
                or connection.get("source_kind") in {"codex_cli", "qoder_cli"}
                or connection.get("is_demo")
                or connection_id.startswith("demo-")
                or str(call.get("model", "")).startswith("tokenspeed-demo")
            ):
                continue
            completed_at = _time(call.get("end_time"))
            start = _time(call.get("started_at"))
            if completed_at is None and call.get("duration_scope") == "request":
                duration = call.get("duration_ms")
                if start and isinstance(duration, (int, float)) and duration >= 0:
                    completed_at = start + timedelta(milliseconds=duration)
            if completed_at is None and call.get("duration_scope") == "event":
                completed_at = start
            if completed_at is not None and window_start <= completed_at <= observed_now:
                result["throughput_output_tokens"] += tokens
                result["throughput_known_samples"] += 1
        if self.observing and window_ms >= 1000:
            result["throughput_tps"] = round(
                result["throughput_output_tokens"] * 1000 / window_ms, 3
            )
        return result

    @staticmethod
    def _speed_unavailable_reason(call: dict) -> str | None:
        if call.get("avg_tps") is not None:
            return None
        if call.get("status") in {"running", "unknown", None}:
            return "调用尚未完成"
        if call.get("status") != "success":
            return "调用未成功完成"
        if call.get("output_tokens") is None:
            return "缺少输出 token 用量"
        if not call.get("duration_ms") or call.get("duration_scope") != "request":
            return "缺少请求计时"
        return "缺少有效速度数据"

    def diagnostics(self) -> dict:
        return {
            "observing": self.observing,
            "received_events": self.received,
            "last_received": self.last_received,
            "otlp_signals": ["logs", "traces"],
            "otlp_formats": ["json", "protobuf"],
            "proxy_transport": "HTTP/SSE",
            "message": "等待客户端接入" if not self.last_received else "已收到采集事件",
            "limitations": [
                "订阅遥测不包含逐块 token 时间",
                "缺少可靠边界时任务耗时不可用",
                "桌面端以实际收到的字段为准",
            ],
        }
