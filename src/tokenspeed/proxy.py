"""Streaming reverse proxy: forwarding does not await observation or disk I/O."""

import asyncio
import ipaddress
import json
import time
import uuid
import zlib
from asyncio import Queue
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from tokenspeed.engine import StreamMeter

router = APIRouter()
HOP_HEADERS = {
    "host",
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
MAX_REQUEST_BYTES = 32 * 1024 * 1024
MAX_OBSERVATION_BYTES = 2 * 1024 * 1024
OBSERVATION_QUEUE_SIZE = 128


def target_url(base_url: str, path: str) -> str:
    base = base_url.rstrip("/")
    for suffix in ("/chat/completions", "/responses", "/messages"):
        if base.endswith(suffix):
            base = base.removesuffix(suffix)
    if base.endswith("/v1") and path.startswith("v1/"):
        return base + "/" + path[3:]
    return base + "/" + path.lstrip("/")


def _hop_headers(headers: httpx.Headers | dict) -> set[str]:
    # RFC 9110 also makes each header named in Connection hop-by-hop.
    return HOP_HEADERS | {
        name.strip().lower() for name in headers.get("connection", "").split(",") if name.strip()
    }


def _generation_protocol(path: str) -> str | None:
    canonical = "/" + path.strip("/")
    for suffix, protocol in (
        ("/chat/completions", "chat_completions"),
        ("/responses", "responses"),
        ("/messages", "anthropic"),
    ):
        if canonical.endswith(suffix):
            return protocol
    return None


def _local_target(url: str) -> bool:
    hostname = urlsplit(url).hostname
    if hostname in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        return ipaddress.ip_address(hostname or "").is_private
    except ValueError:
        return False


@router.api_route(
    "/proxy/{connection_id}/{path:path}", methods=["GET", "POST", "DELETE", "OPTIONS"]
)
async def forward(connection_id: str, path: str, request: Request):
    state = request.app.state
    gateway = getattr(request.state, "gateway_context", None)
    connection = gateway["connection"] if gateway else state.store.get("connection", connection_id)
    if not connection:
        raise HTTPException(404, "渠道不存在")
    if not path or path.startswith("/") or ".." in path.split("/"):
        raise HTTPException(400, "代理路径无效")
    url = target_url(connection["base_url"], path)
    if request.url.query:
        url += "?" + request.url.query
    body = bytearray(gateway["body"]) if gateway else bytearray()
    if not gateway:
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_REQUEST_BYTES:
                raise HTTPException(413, "请求超过 32 MiB")
            body.extend(chunk)
    # Inspect only the requested model; the exact original bytes are forwarded.
    requested_model = connection["model"]
    try:
        metadata = json.loads(body)
        if isinstance(metadata, dict) and isinstance(metadata.get("model"), str):
            requested_model = metadata["model"].strip()[:200] or requested_model
    except (ValueError, UnicodeError):
        pass
    excluded = _hop_headers(request.headers)
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in excluded and not k.lower().startswith("x-tokenspeed-")
    }
    if gateway:
        # The local access token is never an upstream credential, including
        # when the upstream intentionally does not require authentication.
        for name in ("authorization", "x-api-key", "cookie", "x-gateway-key", "x-gateway-token"):
            headers.pop(name, None)
    headers["accept-encoding"] = "identity"
    key = gateway["key"] if gateway else state.store.credential(connection)
    if key:
        if connection["protocol"] == "anthropic":
            headers["x-api-key"] = key
            headers.pop("authorization", None)
            if gateway:
                headers.setdefault("anthropic-version", "2023-06-01")
        else:
            headers["authorization"] = f"Bearer {key}"
            headers.pop("x-api-key", None)
    elif not _local_target(url) and (
        headers.get("authorization", "").removeprefix("Bearer ") == "TOKEN_SPEED_LOCAL"
        or headers.get("x-api-key") == "TOKEN_SPEED_LOCAL"
    ):
        raise HTTPException(422, "所选渠道没有可用的上游密钥，请保存 API Key 或设置对应环境变量")
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(1800, connect=15),
        verify=True,
        follow_redirects=False,
        trust_env=urlsplit(url).hostname not in {"127.0.0.1", "localhost", "::1"},
    )
    started_ns = time.monotonic_ns()
    started_at = datetime.now(UTC).isoformat()
    try:
        upstream = await client.send(
            client.build_request(request.method, url, headers=headers, content=bytes(body)),
            stream=True,
        )
    except BaseException as exc:
        # Cancellation can arrive before response headers (notably while a
        # local CLI bridge is still working). Always close the owned client.
        cleanup = asyncio.create_task(client.aclose())
        state.observer_tasks.add(cleanup)
        cleanup.add_done_callback(state.observer_tasks.discard)
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            pass
        if isinstance(exc, httpx.HTTPError):
            raise HTTPException(502, "上游连接失败，请检查渠道地址与网络") from None
        raise

    protocol = _generation_protocol(path) if request.method == "POST" else None
    cli_buffered = (
        str(connection.get("transport", "")).replace("-", "_") == "cli_buffered"
        or upstream.headers.get("x-tokenspeed-transport", "").lower().replace("-", "_")
        == "cli_buffered"
    )
    observing = protocol is not None and (state.agents.observing or gateway is not None)
    request_id = "proxy-" + uuid.uuid4().hex
    session_id = (
        request.headers.get("x-tokenspeed-session-id")
        or request.headers.get("session_id")
        or request.headers.get("x-codex-session-id")
    )
    # Unattributed connections are labelled as such instead of inventing task boundaries.
    session_id = session_id or f"proxy-unattributed:{connection_id}"
    server_request_id = upstream.headers.get("x-request-id") or upstream.headers.get("request-id")
    queue: Queue = Queue(maxsize=OBSERVATION_QUEUE_SIZE)
    dropped = False
    ended_ns = started_ns
    interrupted = False
    capture_stopped = False

    def track(task: asyncio.Task) -> None:
        state.observer_tasks.add(task)

        def completed(done: asyncio.Task) -> None:
            state.observer_tasks.discard(done)
            if not done.cancelled() and done.exception() is not None:
                # A collector failure must not become a stream failure or retain its body.
                state.bus.publish(
                    {"type": "agent.observation_error", "message": "部分观测未能完成"}
                )

        task.add_done_callback(completed)

    async def observe():
        meter = StreamMeter(protocol, start_ns=started_ns)
        is_sse = "text/event-stream" in upstream.headers.get("content-type", "").lower()
        buffer = bytearray()
        encoding = upstream.headers.get("content-encoding", "identity").strip().lower()
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
        observed_error = None if encoding in {"", "identity", "gzip"} else "响应压缩格式不可观测"
        last_emit = 0.0
        end_ns = started_ns
        while True:
            item = await queue.get()
            if item is None:
                break
            chunk, end_ns = item
            if observed_error or capture_stopped and not gateway:
                continue
            try:
                decoded = decoder.decompress(chunk, MAX_OBSERVATION_BYTES + 1) if decoder else chunk
                if len(decoded) > MAX_OBSERVATION_BYTES or decoder and decoder.unconsumed_tail:
                    observed_error = "单次观测数据超过上限"
                    continue
                deltas = meter.feed(decoded, now_ns=end_ns) if is_sse else []
                if not is_sse:
                    if len(buffer) + len(decoded) > MAX_OBSERVATION_BYTES:
                        observed_error = "非流式观测数据超过上限"
                        continue
                    buffer.extend(decoded)
                if (
                    state.agents.observing
                    and not capture_stopped
                    and not cli_buffered
                    and time.monotonic() - last_emit > 0.15
                ):
                    state.bus.publish(
                        {
                            "type": "request.progress",
                            "source": "proxy",
                            "request_id": request_id,
                            "elapsed_ms": (end_ns - started_ns) / 1e6,
                            "text_delta": "".join(
                                d.get("delta", "") for d in deltas if d.get("kind") == "text"
                            )[:2048],
                        }
                    )
                    last_emit = time.monotonic()
            except (ValueError, TypeError, KeyError, zlib.error, UnicodeError):
                observed_error = "部分观测数据无法解析"
        if decoder and not decoder.eof and (not capture_stopped or gateway):
            observed_error = observed_error or "压缩响应未完整结束"
        if not is_sse and not observed_error and (not capture_stopped or gateway):
            try:
                meter.feed_json(json.loads(buffer), now_ns=end_ns)
            except (ValueError, TypeError, KeyError, UnicodeError):
                observed_error = "上游未返回可识别的生成结果"
        if not 200 <= upstream.status_code < 300:
            status = "error"
        elif dropped or observed_error or interrupted:
            status = "incomplete"
        else:
            status = "success"
        measured = meter.finish(
            status=status,
            error=f"HTTP {upstream.status_code}" if status == "error" else observed_error,
            now_ns=ended_ns,
        )
        if cli_buffered:
            # A CLI can return a whole completed answer wrapped in SSE. Its
            # arrival timestamps are not first-token or generation timings.
            measured.update(
                ttft_ms=None,
                first_text_ms=None,
                last_generation_ms=None,
                streaming_tps=None,
                timing_source="cli_buffered",
            )
        measured.update(
            {
                "id": request_id,
                "kind": "request",
                "source": "proxy",
                "duration_scope": "request",
                "session_id": session_id,
                "request_id": server_request_id or measured.get("response_id") or request_id,
                "server_request_id": server_request_id,
                "client_request_id": request.headers.get("x-client-request-id"),
                "timestamp": started_at,
                "started_at": started_at,
                "agent": "claude"
                if "claude" in request.headers.get("user-agent", "").lower()
                else "codex"
                if "codex" in request.headers.get("user-agent", "").lower()
                else "unknown",
                "connection_id": connection_id,
                "connection_name": connection["name"],
                "protocol": protocol,
                "model": requested_model,
                "transport": "cli_buffered" if cli_buffered else "sse" if is_sse else "http",
                "observation_incomplete": dropped or bool(observed_error) or interrupted,
            }
        )
        # Stopping observation never aborts inference or saves a partial stopped capture.
        if state.agents.observing and not capture_stopped:
            await asyncio.to_thread(state.agents.ingest, [measured])
            state.bus.publish({"type": "agent.updated"})
        if gateway:
            await gateway["on_complete"](measured)

    observer = asyncio.create_task(observe()) if observing else None
    if observer:
        track(observer)

    async def stream():
        nonlocal dropped, ended_ns, interrupted, capture_stopped
        try:
            async for chunk in upstream.aiter_raw():
                if observer:
                    if not state.agents.observing:
                        capture_stopped = True
                    if not capture_stopped or gateway:
                        try:
                            queue.put_nowait((chunk, time.monotonic_ns()))
                        except asyncio.QueueFull:
                            dropped = True
                yield chunk
        except (httpx.HTTPError, asyncio.CancelledError):
            interrupted = True
            raise
        finally:
            ended_ns = time.monotonic_ns()
            if gateway:
                gateway["on_release"]()
            if observer:
                # Even in a cancelled response scope, enqueue completion without awaiting it.
                if queue.full():
                    queue.get_nowait()
                    dropped = True
                queue.put_nowait(None)

            async def close_upstream():
                try:
                    await upstream.aclose()
                finally:
                    await client.aclose()

            cleanup = asyncio.create_task(close_upstream())
            track(cleanup)
            await asyncio.shield(cleanup)

    response_headers = _hop_headers(upstream.headers)
    response = StreamingResponse(stream(), status_code=upstream.status_code)
    # Preserve repeated end-to-end response headers and the original encoded body.
    if gateway:
        response_headers |= {"set-cookie", "authorization", "x-api-key", "x-gateway-token"}
    response.raw_headers = [
        (name, value)
        for name, value in upstream.headers.raw
        if name.decode("latin-1").lower() not in response_headers | {"x-accel-buffering"}
    ] + [(b"x-accel-buffering", b"no")]
    return response
