"""Reverse-proxy contracts: byte transparency, metadata fidelity and bounded observation."""

import asyncio
import gzip
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from tokenspeed.app import create_app
from tokenspeed.proxy import target_url


class RawStream(httpx.AsyncByteStream):
    def __init__(self, chunks, error=None):
        self.chunks = chunks
        self.error = error
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk
        if self.error:
            raise self.error

    async def aclose(self):
        self.closed = True


@pytest.fixture
def proxy_client(tmp_path, monkeypatch):
    handler = {"callback": None}
    original = httpx.AsyncClient

    async def dispatch(request):
        return handler["callback"](request)

    def factory(**kwargs):
        return original(transport=httpx.MockTransport(dispatch), trust_env=False)

    monkeypatch.setattr("tokenspeed.proxy.httpx.AsyncClient", factory)
    with TestClient(create_app(tmp_path)) as client:
        yield client, handler


def add_connection(client, protocol="chat_completions", key="upstream-secret"):
    response = client.post(
        "/api/connections",
        json={
            "name": "proxy-test",
            "base_url": "https://upstream.example/v1",
            "model": "configured-default",
            "protocol": protocol,
            "api_key": key,
        },
    )
    assert response.status_code == 201
    return response.json()


def calls(client):
    for _ in range(100):
        sessions = client.get("/api/agents").json()["sessions"]
        if sessions and sessions[0]["calls"]:
            return sessions[0]["calls"]
        time.sleep(0.01)
    pytest.fail("Observation was not completed")


def chat_stream():
    return (
        b": ping\r\n\r\n"
        b'event: future-event\r\ndata: {"future":"untouched"}\r\n\r\n'
        b'data: {"id":"r1","choices":[{"delta":{"content":"hello"}}]}\n\n'
        b'data: {"choices":[],"usage":{"prompt_tokens":8,"completion_tokens":20}}\n\n'
        b"data: [DONE]\n\n"
    )


def test_sse_byte_transparency_actual_model_credentials_and_repeated_headers(proxy_client):
    client, handler = proxy_client
    connection = add_connection(client)
    original_body = (
        b'{ "model": "agent-selected-model", "stream": true, "unknown": {"tools": [1,2]} }'
    )
    captured = {}
    raw = chat_stream()

    def upstream(request):
        captured.update(url=str(request.url), body=request.content, headers=request.headers)
        return httpx.Response(
            200,
            headers=[
                ("Content-Type", "text/event-stream"),
                ("x-request-id", "server-123"),
                ("set-cookie", "one=1"),
                ("set-cookie", "two=2"),
                ("connection", "keep-alive, x-upstream-hop"),
                ("x-upstream-hop", "remove"),
            ],
            stream=RawStream([raw[:47], raw[47:]]),
        )

    handler["callback"] = upstream
    response = client.post(
        f"/proxy/{connection['id']}/v1/chat/completions?feature=one",
        content=original_body,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer TOKEN_SPEED_LOCAL",
            "x-api-key": "do-not-forward",
            "Connection": "x-client-hop",
            "x-client-hop": "remove",
            "x-tokenspeed-session-id": "session-1",
            "User-Agent": "codex-test",
        },
    )
    assert response.status_code == 200
    assert response.content == raw
    assert response.headers.get_list("set-cookie") == ["one=1", "two=2"]
    assert "x-upstream-hop" not in response.headers
    assert captured["body"] == original_body
    assert captured["url"] == "https://upstream.example/v1/chat/completions?feature=one"
    assert captured["headers"]["authorization"] == "Bearer upstream-secret"
    assert "x-api-key" not in captured["headers"]
    assert "x-client-hop" not in captured["headers"]
    assert "x-tokenspeed-session-id" not in captured["headers"]
    measurement = calls(client)[0]
    assert measurement["model"] == "agent-selected-model"
    assert measurement["output_tokens"] == 20
    assert measurement["status"] == "success"
    assert "hello" not in json.dumps(client.get("/api/agents").json())


def test_nonstream_json_and_anthropic_headers(proxy_client):
    client, handler = proxy_client
    connection = add_connection(client, "anthropic")
    captured = {}
    payload = {
        "id": "msg-1",
        "type": "message",
        "content": [{"type": "text", "text": "private-output"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 4, "output_tokens": 9},
    }
    raw = json.dumps(payload).encode()

    def upstream(request):
        captured.update(headers=request.headers)
        return httpx.Response(
            200, headers={"Content-Type": "application/json"}, stream=RawStream([raw])
        )

    handler["callback"] = upstream
    response = client.post(
        f"/proxy/{connection['id']}/v1/messages",
        json={"model": "claude-chosen", "stream": False},
        headers={
            "Authorization": "Bearer TOKEN_SPEED_LOCAL",
            "anthropic-version": "2023-06-01",
            "anthropic-beta": "feature",
        },
    )
    assert response.content == raw
    assert captured["headers"]["x-api-key"] == "upstream-secret"
    assert "authorization" not in captured["headers"]
    assert captured["headers"]["anthropic-beta"] == "feature"
    measurement = calls(client)[0]
    assert measurement["protocol"] == "anthropic"
    assert measurement["model"] == "claude-chosen"
    assert measurement["output_tokens"] == 9
    assert measurement["ttft_ms"] is None
    assert measurement["first_text_ms"] is None
    assert "private-output" not in json.dumps(client.get("/api/agents").json())


def test_gzip_keeps_original_encoding_and_decodes_only_observation(proxy_client):
    client, handler = proxy_client
    connection = add_connection(client)
    compressed = gzip.compress(chat_stream())
    handler["callback"] = lambda request: httpx.Response(
        200,
        headers={
            "Content-Type": "text/event-stream",
            "Content-Encoding": "gzip",
            "Content-Length": str(len(compressed)),
        },
        stream=RawStream([compressed[:7], compressed[7:19], compressed[19:]]),
    )
    response = client.post(f"/proxy/{connection['id']}/v1/chat/completions", json={"model": "x"})
    assert response.content == chat_stream()  # downstream HTTP client decodes preserved gzip once
    assert response.headers["content-encoding"] == "gzip"
    assert response.headers["content-length"] == str(len(compressed))
    assert calls(client)[0]["output_tokens"] == 20


@pytest.mark.parametrize(
    "path,method",
    [("models", "GET"), ("messages/count_tokens", "POST"), ("responses/compact", "POST")],
)
def test_auxiliary_routes_forward_without_generation_records(proxy_client, path, method):
    client, handler = proxy_client
    connection = add_connection(client)
    captured = {}

    def upstream(request):
        captured["path"] = request.url.path
        return httpx.Response(
            200, headers={"Content-Type": "application/json"}, stream=RawStream([b'{"ok":true}'])
        )

    handler["callback"] = upstream
    response = client.request(method, f"/proxy/{connection['id']}/v1/{path}")
    assert response.json() == {"ok": True}
    assert captured["path"] == f"/v1/{path}"
    assert client.get("/api/agents").json()["sessions"] == []


def test_http_errors_preserve_body_and_status_but_not_error_secrets(proxy_client):
    client, handler = proxy_client
    connection = add_connection(client)
    raw = b'{"error":{"message":"private-server-error-key-secret"}}'
    handler["callback"] = lambda request: httpx.Response(
        429,
        headers={"Content-Type": "application/json", "Retry-After": "4"},
        stream=RawStream([raw]),
    )
    response = client.post(f"/proxy/{connection['id']}/v1/chat/completions", json={"model": "x"})
    assert response.status_code == 429 and response.content == raw
    assert response.headers["retry-after"] == "4"
    measured = calls(client)[0]
    assert measured["status"] == "error"
    assert "private-server-error" not in json.dumps(client.get("/api/agents").json())


def test_bounded_observer_drops_measurement_not_forwarded_bytes(proxy_client, monkeypatch):
    client, handler = proxy_client
    connection = add_connection(client)
    monkeypatch.setattr("tokenspeed.proxy.OBSERVATION_QUEUE_SIZE", 1)

    class SlowObservationQueue(asyncio.Queue):
        async def get(self):
            await asyncio.sleep(0.02)
            return await super().get()

    monkeypatch.setattr("tokenspeed.proxy.Queue", SlowObservationQueue)
    chunks = [b": heartbeat\n\n" for _ in range(200)] + [chat_stream()]
    handler["callback"] = lambda request: httpx.Response(
        200,
        headers={"Content-Type": "text/event-stream"},
        stream=RawStream(chunks),
    )
    response = client.post(f"/proxy/{connection['id']}/v1/chat/completions", json={"model": "x"})
    assert response.content == b"".join(chunks)
    assert calls(client)[0]["status"] == "incomplete"


def test_connection_error_is_actionable_and_does_not_expose_url_credentials(proxy_client):
    client, handler = proxy_client
    connection = add_connection(client)

    def failed(request):
        raise httpx.ConnectError("private-transport-details", request=request)

    handler["callback"] = failed
    response = client.post(f"/proxy/{connection['id']}/v1/chat/completions", json={"model": "x"})
    assert response.status_code == 502
    assert "private-transport-details" not in response.text


def test_local_placeholder_without_saved_upstream_key_has_clear_error(proxy_client):
    client, handler = proxy_client
    connection = add_connection(client, key="")
    response = client.post(
        f"/proxy/{connection['id']}/v1/responses",
        json={"model": "x"},
        headers={"Authorization": "Bearer TOKEN_SPEED_LOCAL"},
    )
    assert response.status_code == 422
    assert "密钥" in response.json()["detail"]


def test_auxiliary_target_url_preserves_base_prefix():
    assert (
        target_url("https://upstream.example/gateway/v1", "v1/models")
        == "https://upstream.example/gateway/v1/models"
    )
    assert (
        target_url("https://upstream.example/gateway/v1/messages", "v1/messages/count_tokens")
        == "https://upstream.example/gateway/v1/messages/count_tokens"
    )
    assert (
        target_url("https://upstream.example", "v1/responses/compact")
        == "https://upstream.example/v1/responses/compact"
    )


def test_interrupted_upstream_is_not_recorded_as_success(proxy_client):
    client, handler = proxy_client
    connection = add_connection(client)
    stream = RawStream(
        [b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'],
        httpx.ReadError("synthetic read interruption"),
    )
    handler["callback"] = lambda request: httpx.Response(
        200, headers={"Content-Type": "text/event-stream"}, stream=stream
    )
    with pytest.raises((httpx.ReadError, ExceptionGroup)):
        client.post(f"/proxy/{connection['id']}/v1/chat/completions", json={"model": "x"})
    assert calls(client)[0]["status"] == "incomplete"
    assert stream.closed


def test_compressed_observation_limit_does_not_limit_forwarding(proxy_client, monkeypatch):
    client, handler = proxy_client
    connection = add_connection(client)
    raw = chat_stream()
    compressed = gzip.compress(raw)
    monkeypatch.setattr("tokenspeed.proxy.MAX_OBSERVATION_BYTES", 64)
    handler["callback"] = lambda request: httpx.Response(
        200,
        headers={"Content-Type": "text/event-stream", "Content-Encoding": "gzip"},
        stream=RawStream([compressed]),
    )
    response = client.post(f"/proxy/{connection['id']}/v1/chat/completions", json={"model": "x"})
    assert response.content == raw
    assert calls(client)[0]["status"] == "incomplete"


async def test_downstream_disconnect_closes_upstream_and_reaps_observers(proxy_client):
    client, handler = proxy_client
    connection = add_connection(client)

    class SlowStream(RawStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"first"}}]}\n\n'
            await asyncio.sleep(30)
            yield b"data: [DONE]\n\n"

    upstream_stream = SlowStream([])
    handler["callback"] = lambda request: httpx.Response(
        200, headers={"Content-Type": "text/event-stream"}, stream=upstream_stream
    )
    path = f"/proxy/{connection['id']}/v1/chat/completions"
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"testserver"), (b"content-type", b"application/json")],
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 1234),
    }
    sent_request = False

    async def receive():
        nonlocal sent_request
        if not sent_request:
            sent_request = True
            return {
                "type": "http.request",
                "body": b'{"model":"x","stream":true}',
                "more_body": False,
            }
        await asyncio.sleep(30)
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            raise asyncio.CancelledError

    try:
        await asyncio.wait_for(client.app(scope, receive, send), timeout=2)
    except asyncio.CancelledError:
        pass
    for _ in range(100):
        if not client.app.state.observer_tasks:
            break
        await asyncio.sleep(0.01)
    assert upstream_stream.closed
    assert not client.app.state.observer_tasks
