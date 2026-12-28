"""Client-side streaming measurements for the three supported model protocols.

The parser retains counters and at most one SSE event, never a transcript.  A
stream event is deliberately not treated as a token.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

MAX_EVENT_BYTES = 1024 * 1024
PROTOCOLS = {"chat_completions", "responses", "anthropic"}
Emitter = Callable[[dict[str, Any]], Awaitable[Any]]


def _tokens(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _identifier(value: Any) -> str | None:
    return value[:256] if isinstance(value, str) and value else None


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(
            str(part.get("text", ""))
            for part in value
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    return ""


def endpoint_url(base_url: str, protocol: str) -> str:
    """Append a protocol endpoint, accepting a host, /v1 base, or full endpoint."""
    suffix = {
        "chat_completions": "/chat/completions",
        "responses": "/responses",
        "anthropic": "/messages",
    }[protocol]
    parts = urlsplit(base_url)
    path = parts.path.rstrip("/")
    if not path.endswith(suffix):
        if not path:
            path = "/v1"
        path += suffix
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


def request_payload(connection: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """Build only portable fields, without inference-server-specific extensions."""
    protocol = connection["protocol"]
    prompt = config["prompt"]
    payload: dict[str, Any] = {"model": connection["model"], "stream": True}
    if protocol == "responses":
        payload.update(input=prompt, max_output_tokens=config["max_tokens"], store=False)
    else:
        payload["messages"] = [{"role": "user", "content": prompt}]
        parameter = (
            "max_tokens"
            if protocol == "anthropic"
            else connection.get("max_tokens_parameter", "max_tokens")
        )
        if parameter not in {"max_tokens", "max_completion_tokens"}:
            parameter = "max_tokens"
        payload[parameter] = config["max_tokens"]
        if protocol == "chat_completions" and connection.get("include_usage", True):
            payload["stream_options"] = {"include_usage": True}
    if connection.get("send_temperature", True) and config.get("temperature") is not None:
        payload["temperature"] = config["temperature"]
    return payload


class StreamMeter:
    """Parse incrementally and count provider usage using a monotonic clock."""

    def __init__(self, protocol: str, start_ns: int | None = None):
        if protocol not in PROTOCOLS:
            raise ValueError("Unsupported streaming protocol")
        self.protocol = protocol
        self.start_ns = time.monotonic_ns() if start_ns is None else start_ns
        self.first_ns: int | None = None
        self.first_text_ns: int | None = None
        self.last_generation_ns: int | None = None
        self.text_chars = 0
        self.reasoning_chars = 0
        self.tool_chars = 0
        self.stream_events = 0
        self.finish_reason: str | None = None
        self.response_id: str | None = None
        self.server_request_id: str | None = None
        self.usage: dict[str, int | None] = {
            "input_tokens": None,
            "output_tokens": None,
            "reasoning_tokens": None,
            "cache_read_tokens": None,
            "cache_creation_tokens": None,
        }
        self._buffer = b""
        self._data_lines: list[str] = []
        self._event_bytes = 0
        self._event_name = ""
        self._terminal = False
        self._stream_error: str | None = None
        self._stream_incomplete = False
        self._nonstream = False

    def _elapsed(self, now_ns: int) -> float:
        return max(0.0, (now_ns - self.start_ns) / 1_000_000)

    def _record(self, kind: str, delta: str, now_ns: int) -> dict[str, Any] | None:
        if not delta:
            return None
        if self.first_ns is None:
            self.first_ns = now_ns
        self.last_generation_ns = now_ns
        if kind == "text":
            if self.first_text_ns is None:
                self.first_text_ns = now_ns
            self.text_chars += len(delta)
        elif kind == "reasoning":
            self.reasoning_chars += len(delta)
        else:
            self.tool_chars += len(delta)
        return {"kind": kind, "delta": delta, "elapsed_ms": self._elapsed(now_ns)}

    def _usage(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        if self.protocol == "chat_completions":
            names = {"prompt_tokens": "input_tokens", "completion_tokens": "output_tokens"}
            detail = payload.get("completion_tokens_details") or {}
            prompt_detail = payload.get("prompt_tokens_details") or {}
        else:
            names = {
                "input_tokens": "input_tokens",
                "output_tokens": "output_tokens",
                "cache_read_input_tokens": "cache_read_tokens",
                "cache_creation_input_tokens": "cache_creation_tokens",
            }
            detail = payload.get("output_tokens_details") or {}
            prompt_detail = payload.get("input_tokens_details") or {}
        for source, target in names.items():
            value = _tokens(payload.get(source))
            if value is not None:
                self.usage[target] = value
        if isinstance(detail, dict):
            value = _tokens(detail.get("reasoning_tokens"))
            if value is not None:
                self.usage["reasoning_tokens"] = value
        if isinstance(prompt_detail, dict):
            value = _tokens(prompt_detail.get("cached_tokens"))
            if value is not None:
                self.usage["cache_read_tokens"] = value

    def _handle(self, obj: Any, event_name: str, now_ns: int) -> list[dict[str, Any]]:
        if not isinstance(obj, dict):
            return []
        out: list[dict[str, Any]] = []

        def record(kind: str, value: Any) -> None:
            event = self._record(kind, _text(value), now_ns)
            if event:
                out.append(event)

        if "error" in obj and obj.get("error"):
            self._stream_error = "上游返回流式错误"
            self._terminal = True
            return []
        if self.protocol == "chat_completions":
            self.response_id = _identifier(obj.get("id")) or self.response_id
            self._usage(obj.get("usage"))
            choices = obj.get("choices") or []
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                if not isinstance(delta, dict):
                    continue
                record("text", delta.get("content"))
                for key in ("reasoning_content", "reasoning", "reasoning_text"):
                    record("reasoning", delta.get(key))
                calls = delta.get("tool_calls") or []
                if delta.get("function_call"):
                    calls = [*calls, {"function": delta["function_call"]}]
                for call in calls:
                    if not isinstance(call, dict):
                        continue
                    function = call.get("function") or {}
                    if isinstance(function, dict):
                        record("tool", function.get("name"))
                        record("tool", function.get("arguments"))
                if choice.get("finish_reason"):
                    self.finish_reason = str(choice["finish_reason"])[:128]
                    self._terminal = True
        elif self.protocol == "responses":
            kind = obj.get("type") or event_name
            response = obj.get("response") or {}
            if isinstance(response, dict):
                self.response_id = _identifier(response.get("id")) or self.response_id
                self._usage(response.get("usage"))
            if kind == "response.output_text.delta":
                record("text", obj.get("delta"))
            elif kind in {
                "response.reasoning_text.delta",
                "response.reasoning_summary_text.delta",
                "response.reasoning.delta",
            }:
                record("reasoning", obj.get("delta"))
            elif kind == "response.function_call_arguments.delta":
                record("tool", obj.get("delta"))
            elif kind == "response.output_item.added":
                item = obj.get("item") or {}
                if isinstance(item, dict) and item.get("type") in {
                    "function_call",
                    "custom_tool_call",
                }:
                    record("tool", item.get("name"))
            elif kind == "response.completed":
                self._terminal = True
                self.finish_reason = "completed"
            elif kind == "response.incomplete":
                self._terminal = True
                self._stream_incomplete = True
                self.finish_reason = "incomplete"
            elif kind in {"response.failed", "error"}:
                self._terminal = True
                self._stream_error = "上游返回流式错误"
        else:
            kind = obj.get("type") or event_name
            if kind == "message_start":
                message = obj.get("message") or {}
                if isinstance(message, dict):
                    self.response_id = _identifier(message.get("id")) or self.response_id
                    self._usage(message.get("usage"))
            elif kind == "content_block_start":
                block = obj.get("content_block") or {}
                if isinstance(block, dict):
                    if block.get("type") == "text":
                        record("text", block.get("text"))
                    elif block.get("type") == "thinking":
                        record("reasoning", block.get("thinking"))
                    elif block.get("type") == "tool_use":
                        record("tool", block.get("name"))
                        if block.get("input"):
                            record("tool", json.dumps(block["input"], ensure_ascii=False))
                    elif block.get("type") == "redacted_thinking" and block.get("data"):
                        self.first_ns = self.first_ns if self.first_ns is not None else now_ns
                        self.last_generation_ns = now_ns
            elif kind == "content_block_delta":
                delta = obj.get("delta") or {}
                if isinstance(delta, dict):
                    delta_type = delta.get("type")
                    if delta_type == "text_delta":
                        record("text", delta.get("text"))
                    elif delta_type == "thinking_delta":
                        record("reasoning", delta.get("thinking"))
                    elif delta_type == "input_json_delta":
                        record("tool", delta.get("partial_json"))
            elif kind == "message_delta":
                self._usage(obj.get("usage"))
                delta = obj.get("delta") or {}
                if isinstance(delta, dict) and delta.get("stop_reason"):
                    self.finish_reason = str(delta["stop_reason"])[:128]
            elif kind == "message_stop":
                self._terminal = True
            elif kind == "error":
                self._terminal = True
                self._stream_error = "上游返回流式错误"
        return out

    def _dispatch(self, now_ns: int) -> list[dict[str, Any]]:
        lines, event_name = self._data_lines, self._event_name
        self._data_lines = []
        self._event_bytes = 0
        self._event_name = ""
        if not lines:
            return []
        data = "\n".join(lines)
        if data.strip() == "[DONE]":
            if self.protocol == "chat_completions":
                self._terminal = True
            return []
        try:
            obj = json.loads(data)
        except (ValueError, TypeError):
            self._stream_error = "上游返回无法解析的流式事件"
            return []
        self.stream_events += 1
        try:
            return self._handle(obj, event_name, now_ns)
        except (TypeError, ValueError, AttributeError, KeyError):
            self._stream_error = "上游返回不符合协议的流式事件"
            return []

    def _line(self, raw: bytes, now_ns: int) -> list[dict[str, Any]]:
        raw = raw.removesuffix(b"\r")
        if not raw:
            return self._dispatch(now_ns)
        if raw.startswith(b":"):
            return []
        self._event_bytes += len(raw)
        if self._event_bytes > MAX_EVENT_BYTES:
            self._stream_error = "上游流式事件超过大小限制"
            self._data_lines = []
            self._event_bytes = 0
            return []
        line = raw.decode("utf-8", errors="replace")
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "data":
            self._data_lines.append(value)
        elif field == "event":
            self._event_name = value
        return []

    def feed(self, data: bytes, now_ns: int | None = None) -> list[dict[str, Any]]:
        """Consume arbitrary UTF-8/SSE network boundaries without counting chunks."""
        now_ns = time.monotonic_ns() if now_ns is None else now_ns
        events: list[dict[str, Any]] = []
        parts = data.split(b"\n")
        for part in parts[:-1]:
            raw = self._buffer + part
            self._buffer = b""
            if len(raw) > MAX_EVENT_BYTES:
                self._stream_error = "上游流式事件超过大小限制"
                self._data_lines = []
                self._event_bytes = 0
                continue
            events.extend(self._line(raw, now_ns))
        tail = parts[-1]
        if len(self._buffer) + len(tail) > MAX_EVENT_BYTES:
            self._buffer = b""
            self._data_lines = []
            self._event_bytes = 0
            self._stream_error = "上游流式事件超过大小限制"
        else:
            self._buffer += tail
        return events

    def feed_cli(self, answer: str, usage: dict[str, Any]) -> None:
        """A completed CLI answer has counts but no observable generation timestamps."""
        self._nonstream = True
        self._terminal = True
        self.text_chars = len(answer)
        self.usage.update(
            input_tokens=_tokens(usage.get("input_tokens")),
            output_tokens=_tokens(usage.get("output_tokens")),
            cache_read_tokens=_tokens(usage.get("cached_input_tokens")),
        )

    def feed_json(self, payload: Any, now_ns: int | None = None) -> list[dict[str, Any]]:
        """Count a non-streaming response without inventing first-token timing."""
        now_ns = time.monotonic_ns() if now_ns is None else now_ns
        self._nonstream = True
        if not isinstance(payload, dict):
            self._stream_error = "上游返回无法解析的响应"
            return []
        if payload.get("error"):
            self._stream_error = "上游返回请求错误"
            return []
        events: list[dict[str, Any]] = []

        def record(kind: str, value: Any) -> None:
            event = self._record(kind, _text(value), now_ns)
            if event:
                events.append(event)

        self.response_id = _identifier(payload.get("id"))
        self._usage(payload.get("usage"))
        if self.protocol == "chat_completions":
            for choice in payload.get("choices") or []:
                message = choice.get("message") or {}
                record("text", message.get("content"))
                record("reasoning", message.get("reasoning_content") or message.get("reasoning"))
                for call in message.get("tool_calls") or []:
                    function = call.get("function") or {}
                    record("tool", function.get("name"))
                    record("tool", function.get("arguments"))
                self.finish_reason = choice.get("finish_reason") or self.finish_reason
            self._terminal = isinstance(payload.get("choices"), list)
        elif self.protocol == "responses":
            for item in payload.get("output") or []:
                if item.get("type") in {"function_call", "custom_tool_call"}:
                    record("tool", item.get("name"))
                    record("tool", item.get("arguments") or item.get("input"))
                for content in item.get("content") or item.get("summary") or []:
                    record(
                        "reasoning" if item.get("type") == "reasoning" else "text",
                        content.get("text"),
                    )
            self.finish_reason = payload.get("status")
            self._terminal = payload.get("status") in {"completed", "incomplete", "failed"}
            self._stream_incomplete = payload.get("status") == "incomplete"
            if payload.get("status") == "failed":
                self._stream_error = "上游返回请求错误"
        else:
            for block in payload.get("content") or []:
                if block.get("type") == "text":
                    record("text", block.get("text"))
                elif block.get("type") == "thinking":
                    record("reasoning", block.get("thinking"))
                elif block.get("type") == "tool_use":
                    record("tool", block.get("name"))
                    if block.get("input"):
                        record("tool", json.dumps(block["input"], ensure_ascii=False))
            self.finish_reason = payload.get("stop_reason")
            self._terminal = payload.get("type") == "message"
        return events

    def finish(
        self, status: str = "success", error: str | None = None, now_ns: int | None = None
    ) -> dict[str, Any]:
        """Return one metadata-only result; missing usage remains unknown."""
        now_ns = time.monotonic_ns() if now_ns is None else now_ns
        if self._buffer:
            self._line(self._buffer, now_ns)
            self._buffer = b""
        self._dispatch(now_ns)
        if status == "success":
            if self._stream_error:
                status, error = "error", self._stream_error
            elif self._stream_incomplete or not self._terminal:
                status = "incomplete"
                error = "上游未正常结束流式响应"
        duration_ms = self._elapsed(now_ns)
        output_tokens = self.usage["output_tokens"]
        return {
            "status": status,
            "error": error,
            "duration_ms": duration_ms,
            "ttft_ms": self._elapsed(self.first_ns)
            if self.first_ns is not None and not self._nonstream
            else None,
            "first_text_ms": self._elapsed(self.first_text_ns)
            if self.first_text_ns is not None and not self._nonstream
            else None,
            "last_generation_ms": self._elapsed(self.last_generation_ns)
            if self.last_generation_ns is not None
            else None,
            **self.usage,
            "token_source": "usage" if output_tokens is not None else "missing",
            "avg_tps": output_tokens * 1000 / duration_ms
            if output_tokens is not None and duration_ms > 0
            else None,
            "streaming_tps": None,
            "text_chars": self.text_chars,
            "reasoning_chars": self.reasoning_chars,
            "tool_chars": self.tool_chars,
            "stream_events": self.stream_events,
            "finish_reason": self.finish_reason,
            "response_id": self.response_id,
            "server_request_id": self.server_request_id,
            "timing_source": "client_nonstream" if self._nonstream else "client_monotonic",
        }


async def _safe_emit(emit: Emitter, event: dict[str, Any]) -> None:
    try:
        await emit(event)
    except Exception:
        # A disconnected dashboard must not invalidate a provider measurement.
        pass


async def perform_request(
    connection: dict[str, Any],
    api_key: str | None,
    config: dict[str, Any],
    emit: Emitter,
) -> dict[str, Any]:
    """Measure one HTTP request without retries or persistent response contents."""
    request_id = config.get("request_id") or uuid.uuid4().hex
    protocol = connection["protocol"]
    timeout_seconds = float(config.get("timeout_seconds", 120))
    started_at = datetime.now(UTC).isoformat()
    headers = {
        "Accept": "text/event-stream",
        "Content-Type": "application/json",
        "User-Agent": "TokenSpeed/0.1",
        "x-client-request-id": request_id,
    }
    if protocol == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
        if api_key:
            headers["x-api-key"] = api_key
    elif api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    await _safe_emit(
        emit,
        {
            "type": "request.started",
            "request_id": request_id,
            "connection_id": connection["id"],
            "connection_name": connection["name"],
            "model": connection["model"],
            "started_at": started_at,
        },
    )
    client = config.get("http_client")
    own_client = client is None
    if client is None:
        client = httpx.AsyncClient(
            verify=True,
            follow_redirects=False,
            trust_env=urlsplit(connection["base_url"]).hostname
            not in {"127.0.0.1", "localhost", "::1"},
            timeout=httpx.Timeout(timeout_seconds, connect=min(15.0, timeout_seconds)),
        )
    meter = StreamMeter(protocol)
    status, error, http_status = "success", None, None
    last_progress_ns = meter.start_ns
    pending_text = ""

    async def progress(events: list[dict[str, Any]], force: bool = False) -> None:
        nonlocal last_progress_ns, pending_text
        pending_text = (
            pending_text + "".join(event["delta"] for event in events if event["kind"] == "text")
        )[-2048:]
        now_ns = time.monotonic_ns()
        if not force and now_ns - last_progress_ns < 100_000_000:
            return
        last_progress_ns = now_ns
        elapsed_ms = meter._elapsed(now_ns)
        text_delta, pending_text = pending_text, ""
        await _safe_emit(
            emit,
            {
                "type": "request.progress",
                "request_id": request_id,
                "connection_id": connection["id"],
                "connection_name": connection["name"],
                "model": connection["model"],
                "elapsed_ms": elapsed_ms,
                "ttft_ms": meter._elapsed(meter.first_ns)
                if meter.first_ns is not None and not meter._nonstream
                else None,
                "first_text_ms": meter._elapsed(meter.first_text_ns)
                if meter.first_text_ns is not None and not meter._nonstream
                else None,
                "text_chars": meter.text_chars,
                "reasoning_chars": meter.reasoning_chars,
                "tool_chars": meter.tool_chars,
                "char_rate": meter.text_chars * 1000 / elapsed_ms if elapsed_ms > 0 else 0,
                "text_delta": text_delta,
                "rate_unit": "chars/s",
            },
        )

    try:
        async with asyncio.timeout(timeout_seconds):
            async with client.stream(
                "POST",
                endpoint_url(connection["base_url"], protocol),
                headers=headers,
                json=request_payload(connection, config),
            ) as response:
                http_status = response.status_code
                meter.server_request_id = (
                    response.headers.get("x-request-id") or response.headers.get("request-id") or ""
                )[:256] or None
                if (
                    response.status_code >= 400
                    or response.status_code < 200
                    or response.status_code >= 300
                ):
                    status, error = "error", f"上游返回 HTTP {response.status_code}"
                elif "application/json" in response.headers.get("content-type", "").lower():
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(body) + len(chunk) > MAX_EVENT_BYTES:
                            raise ValueError("Response exceeds size limit")
                        body.extend(chunk)
                    await progress(meter.feed_json(json.loads(body)), force=True)
                else:
                    async for chunk in response.aiter_bytes():
                        now_ns = time.monotonic_ns()
                        await progress(meter.feed(chunk, now_ns=now_ns))
                    await progress([], force=True)
    except asyncio.CancelledError:
        status, error = "cancelled", "测试已停止"
    except (TimeoutError, httpx.TimeoutException):
        status, error = "error", "请求超时"
    except httpx.RequestError:
        status, error = "error", "无法连接上游或连接中断"
    except (ValueError, TypeError, KeyError):
        status, error = "error", "上游响应格式不符合所选协议"
    finally:
        result = meter.finish(status=status, error=error)
        if own_client:
            await client.aclose()
    result.update(
        {
            "id": request_id,
            "connection_id": connection["id"],
            "connection_name": connection["name"],
            "model": connection["model"],
            "protocol": protocol,
            "started_at": started_at,
            "source": "native",
            "http_status": http_status,
        }
    )
    await _safe_emit(
        emit, {"type": "request.completed", "request_id": request_id, "measurement": result}
    )
    return result
