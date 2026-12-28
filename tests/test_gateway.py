"""Gateway authentication, bounded capacity, accounting and stream transparency."""

import asyncio
import hashlib
import inspect
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from tokenspeed.agents import AgentRegistry
from tokenspeed.app import create_app
from tokenspeed.gateway import GatewayRegistry, GatewayTokenInput, gateway_forward
from tokenspeed.storage import EventBus, Store


class RawStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


@pytest.fixture
def gateway_client(tmp_path, monkeypatch):
    handler = {"callback": None}
    original = httpx.AsyncClient

    async def dispatch(request):
        result = handler["callback"](request)
        result = await result if inspect.isawaitable(result) else result
        # Real streaming HTTP responses have unread bodies. MockTransport's
        # content/json convenience constructors otherwise mark them consumed.
        if result.is_stream_consumed:
            return httpx.Response(
                result.status_code,
                headers=result.headers,
                stream=RawStream([result.content]),
            )
        return result

    def factory(**kwargs):
        return original(transport=httpx.MockTransport(dispatch), trust_env=False)

    monkeypatch.setattr("tokenspeed.proxy.httpx.AsyncClient", factory)
    with TestClient(create_app(tmp_path)) as client:
        yield client, handler


def connection(client, protocol="chat_completions", **overrides):
    response = client.post(
        "/api/connections",
        json={
            "name": "Gateway test",
            "base_url": "https://upstream.example/v1",
            "model": "model-a",
            "api_key": "upstream-key-canary",
            "protocol": protocol,
            **overrides,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def token(client, item, **overrides):
    response = client.post(
        "/api/gateway/tokens",
        json={"name": "My client", "connection_id": item["id"], **overrides},
    )
    assert response.status_code == 201, response.text
    return response.json()


def auth(item):
    return {"Authorization": "Bearer " + item["token"]}


def chat_body():
    return {
        "model": "model-a",
        "stream": True,
        "messages": [{"role": "user", "content": "private-prompt-canary"}],
    }


def chat_bytes(usage=True):
    output = b'data: {"choices":[{"delta":{"content":"private-output-canary"}}]}\n\n'
    if usage:
        output += b'data: {"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":13}}\n\n'
    return output + b"data: [DONE]\n\n"


def wait_stats(client, item, completed=1):
    for _ in range(100):
        record = next(
            row for row in client.get("/api/gateway/tokens").json() if row["id"] == item["id"]
        )
        stats = record["stats"]
        if stats["success_count"] + stats["error_count"] >= completed:
            return record
        time.sleep(0.01)
    pytest.fail("Gateway usage was not recorded")


def test_tokens_are_shown_once_hashed_and_revocable(gateway_client):
    client, _ = gateway_client
    item = connection(client)
    created = token(client, item, allowed_models=["model-a", "model-b", "model-a"])
    assert created["allowed_models"] == ["model-a", "model-b"]
    assert created["token"].startswith("ts_")
    assert "token_hash" not in created
    stored = client.app.state.store.list("gateway_token")[0]
    assert stored["token_hash"] == hashlib.sha256(created["token"].encode()).hexdigest()
    public = client.get("/api/gateway/tokens")
    assert created["token"] not in public.text
    assert stored["token_hash"] not in public.text
    assert created["token"].encode() not in client.app.state.store.path.read_bytes()
    models = client.get("/gateway/v1/models", headers=auth(created))
    assert [m["id"] for m in models.json()["data"]] == ["model-a", "model-b"]
    assert models.headers["cache-control"] == "no-store"
    disabled = client.patch(f"/api/gateway/tokens/{created['id']}", json={"enabled": False})
    assert disabled.status_code == 200 and disabled.json()["enabled"] is False
    assert client.get("/gateway/v1/models", headers=auth(created)).status_code == 401
    client.patch(f"/api/gateway/tokens/{created['id']}", json={"enabled": True})
    assert client.get("/gateway/v1/models", headers=auth(created)).status_code == 200


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer bad"}, {"Authorization": "Basic bad"}, {"x-api-key": "unknown"}],
)
def test_authentication_failure_never_reaches_upstream(gateway_client, headers):
    client, handler = gateway_client
    handler["callback"] = lambda request: pytest.fail("Unauthenticated request reached upstream")
    response = client.post("/gateway/v1/chat/completions", json=chat_body(), headers=headers)
    assert response.status_code == 401
    assert response.json()["error"]["type"] == "authentication_error"
    assert response.headers["www-authenticate"] == "Bearer"


def test_expiry_deleted_channel_and_model_or_protocol_restrictions(gateway_client):
    client, handler = gateway_client
    handler["callback"] = lambda request: pytest.fail("Rejected request reached upstream")
    item = connection(client)
    created = token(client, item)
    assert (
        client.post("/gateway/v1/responses", json=chat_body(), headers=auth(created)).status_code
        == 422
    )
    assert (
        client.post("/gateway/v1/unknown", json=chat_body(), headers=auth(created)).status_code
        == 404
    )
    assert (
        client.post(
            "/gateway/v1/chat/completions",
            json={**chat_body(), "model": "forbidden-model"},
            headers=auth(created),
        ).status_code
        == 403
    )
    registry = client.app.state.gateway
    registry._tokens[created["id"]]["expires_at"] = (
        datetime.now(UTC) - timedelta(seconds=1)
    ).isoformat()
    assert client.get("/gateway/v1/models", headers=auth(created)).status_code == 401
    registry._tokens[created["id"]]["expires_at"] = None
    assert client.delete(f"/api/connections/{item['id']}").status_code == 204
    assert client.get("/gateway/v1/models", headers=auth(created)).status_code == 410


def test_upstream_secret_substitution_byte_transparency_and_observation_paused(gateway_client):
    client, handler = gateway_client
    item = connection(client)
    created = token(client, item)
    client.post("/api/agents/observation", json={"enabled": False})
    raw = chat_bytes()
    sent = json.dumps(chat_body(), separators=(",", ":")).encode()
    captured = []

    def upstream(request):
        captured.append(request)
        assert request.content == sent
        assert request.headers["authorization"] == "Bearer upstream-key-canary"
        assert "cookie" not in request.headers
        assert "x-api-key" not in request.headers
        assert "x-gateway-key" not in request.headers
        assert created["token"] not in str(request.headers)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream", "Set-Cookie": "upstream-cookie-canary=1"},
            stream=RawStream([raw[:37], raw[37:]]),
        )

    handler["callback"] = upstream
    response = client.post(
        "/gateway/v1/chat/completions",
        content=sent,
        headers={
            **auth(created),
            "x-api-key": created["token"],
            "Cookie": "client-cookie-canary=1",
            "x-gateway-key": created["token"],
            "Content-Type": "application/json",
        },
    )
    assert response.status_code == 200 and response.content == raw
    assert "set-cookie" not in response.headers
    record = wait_stats(client, created)
    assert record["active_requests"] == 0
    assert record["stats"] == {
        "request_count": 1,
        "success_count": 1,
        "error_count": 0,
        "input_tokens": 7,
        "output_tokens": 13,
        "known_usage_samples": 1,
        "unknown_usage_samples": 0,
    }
    assert client.get("/api/agents").json()["sessions"] == []
    assert len(captured) == 1
    for secret in (
        "private-prompt-canary",
        "private-output-canary",
        "upstream-key-canary",
        created["token"],
    ):
        assert secret not in json.dumps(client.app.state.store.list("gateway_token"))
        assert secret.encode() not in client.app.state.store.path.read_bytes()


@pytest.mark.parametrize(
    "protocol,path,body,result",
    [
        (
            "responses",
            "responses",
            {"input": "hello"},
            {
                "id": "resp1",
                "status": "completed",
                "output": [],
                "usage": {"input_tokens": 2, "output_tokens": 4},
            },
        ),
        (
            "anthropic",
            "messages",
            {"messages": [{"role": "user", "content": "hello"}], "max_tokens": 20},
            {
                "id": "msg1",
                "type": "message",
                "content": [],
                "usage": {"input_tokens": 3, "output_tokens": 5},
                "stop_reason": "end_turn",
            },
        ),
    ],
)
def test_native_protocol_nonstream_and_anthropic_key_header(
    gateway_client, protocol, path, body, result
):
    client, handler = gateway_client
    item = connection(client, protocol)
    created = token(client, item)

    def upstream(request):
        if protocol == "anthropic":
            assert request.headers["x-api-key"] == "upstream-key-canary"
            assert "authorization" not in request.headers
            assert request.headers["anthropic-version"] == "2023-06-01"
        return httpx.Response(200, json=result)

    handler["callback"] = upstream
    response = client.post(
        f"/gateway/v1/{path}",
        json={"model": "model-a", **body},
        headers={"x-api-key": created["token"]},
    )
    assert response.status_code == 200 and response.json() == result
    assert wait_stats(client, created)["stats"]["output_tokens"] == result["usage"]["output_tokens"]


def test_no_upstream_key_and_loopback_without_key_never_forward_local_token(gateway_client):
    client, handler = gateway_client
    remote = connection(client, api_key="")
    remote_token = token(client, remote)
    assert (
        client.post(
            "/gateway/v1/chat/completions", json=chat_body(), headers=auth(remote_token)
        ).status_code
        == 422
    )
    local = connection(client, api_key="", base_url="http://127.0.0.1:12345/v1")
    local_token = token(client, local)

    def upstream(request):
        assert "authorization" not in request.headers and "x-api-key" not in request.headers
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, content=chat_bytes()
        )

    handler["callback"] = upstream
    assert (
        client.post(
            "/gateway/v1/chat/completions", json=chat_body(), headers=auth(local_token)
        ).status_code
        == 200
    )
    assert wait_stats(client, local_token)["stats"]["success_count"] == 1


def test_rpm_limit_and_unknown_usage_stays_unknown(gateway_client):
    client, handler = gateway_client
    created = token(client, connection(client), requests_per_minute=1)
    handler["callback"] = lambda request: httpx.Response(
        200, headers={"Content-Type": "text/event-stream"}, content=chat_bytes(usage=False)
    )
    assert (
        client.post(
            "/gateway/v1/chat/completions", json=chat_body(), headers=auth(created)
        ).status_code
        == 200
    )
    record = wait_stats(client, created)
    assert record["stats"]["input_tokens"] is None and record["stats"]["output_tokens"] is None
    assert record["stats"]["unknown_usage_samples"] == 1
    response = client.post("/gateway/v1/chat/completions", json=chat_body(), headers=auth(created))
    assert response.status_code == 429 and int(response.headers["retry-after"]) >= 1
    assert wait_stats(client, created)["stats"]["request_count"] == 1


def test_concurrency_limit_during_upstream_wait_and_release(gateway_client):
    client, handler = gateway_client
    created = token(client, connection(client), max_concurrency=1)
    started, release = threading.Event(), threading.Event()

    async def upstream(request):
        started.set()
        while not release.is_set():
            await asyncio.sleep(0.005)
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, content=chat_bytes()
        )

    handler["callback"] = upstream
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(
            client.post, "/gateway/v1/chat/completions", json=chat_body(), headers=auth(created)
        )
        try:
            assert started.wait(3)
            rejected = client.post(
                "/gateway/v1/chat/completions", json=chat_body(), headers=auth(created)
            )
            assert rejected.status_code == 429
        finally:
            release.set()
        assert first.result(timeout=5).status_code == 200
    assert wait_stats(client, created)["active_requests"] == 0
    assert (
        client.post(
            "/gateway/v1/chat/completions", json=chat_body(), headers=auth(created)
        ).status_code
        == 200
    )
    assert wait_stats(client, created, 2)["stats"]["success_count"] == 2


def test_transport_failure_records_error_and_releases_capacity(gateway_client):
    client, handler = gateway_client
    created = token(client, connection(client), max_concurrency=1)

    def failed(request):
        raise httpx.ConnectError("upstream-private-canary", request=request)

    handler["callback"] = failed
    response = client.post("/gateway/v1/chat/completions", json=chat_body(), headers=auth(created))
    assert response.status_code == 502 and "upstream-private-canary" not in response.text
    record = wait_stats(client, created)
    assert record["active_requests"] == 0 and record["stats"]["error_count"] == 1


@pytest.mark.parametrize("marker", ["response_header", "connection_metadata"])
def test_cli_buffered_sse_does_not_claim_native_first_token_timing(gateway_client, marker):
    client, handler = gateway_client
    item = connection(client)
    if marker == "connection_metadata":
        stored = client.app.state.store.get("connection", item["id"])
        stored.update(transport="cli_buffered", source_kind="codex_cli")
        client.app.state.store.put("connection", stored)
    created = token(client, item)
    headers = {"Content-Type": "text/event-stream"}
    if marker == "response_header":
        headers["x-tokenspeed-transport"] = "cli-buffered"
    handler["callback"] = lambda request: httpx.Response(
        200, headers=headers, stream=RawStream([chat_bytes()])
    )
    response = client.post("/gateway/v1/chat/completions", json=chat_body(), headers=auth(created))
    assert response.status_code == 200 and response.content == chat_bytes()
    wait_stats(client, created)
    sessions = client.get("/api/agents").json()["sessions"]
    measured = sessions[0]["calls"][0]
    assert measured["transport"] == "cli_buffered"
    assert measured["timing_source"] == "cli_buffered"
    for field in ("ttft_ms", "first_text_ms", "last_generation_ms", "streaming_tps"):
        assert measured[field] is None
    assert measured["input_tokens"] == 7 and measured["output_tokens"] == 13
    assert measured["avg_tps"] == pytest.approx(13000 / measured["duration_ms"], rel=0.001)


def test_later_telemetry_cannot_restore_buffered_cli_first_token_claims():
    current = {
        "id": "call",
        "source": "proxy",
        "transport": "cli_buffered",
        "timing_source": "cli_buffered",
        "duration_scope": "request",
        "duration_ms": 1000,
        "status": "success",
        "output_tokens": 5,
    }
    AgentRegistry._merge_call(
        current,
        {
            "id": "event",
            "source": "otel",
            "transport": "sse",
            "duration_scope": "request",
            "duration_ms": 50,
            "ttft_ms": 1,
            "first_text_ms": 2,
        },
    )
    assert current["duration_ms"] == 1000 and current["avg_tps"] == 5
    assert current["transport"] == "cli_buffered" and current["timing_source"] == "cli_buffered"
    assert current["ttft_ms"] is None and current["first_text_ms"] is None


@pytest.mark.parametrize(
    "body",
    [
        {"name": " ", "connection_id": "x"},
        {"name": "x", "connection_id": "x", "allowed_models": ["\n"]},
        {"name": "x", "connection_id": "x", "requests_per_minute": 0},
        {"name": "x", "connection_id": "x", "max_concurrency": 0},
        {"name": "x", "connection_id": "x", "expires_at": "2099-01-01T00:00:00"},
    ],
)
def test_management_validation(gateway_client, body):
    client, _ = gateway_client
    assert client.post("/api/gateway/tokens", json=body).status_code == 422


async def test_stream_cancellation_releases_capacity_and_finishes_meter(tmp_path, monkeypatch):
    store = Store(tmp_path)
    bus = EventBus()
    registry = GatewayRegistry(store, bus)
    item = {
        "id": "local",
        "name": "local",
        "base_url": "http://127.0.0.1:9999/v1",
        "model": "model-a",
        "protocol": "chat_completions",
    }
    store.put("connection", item)
    created = await registry.create(
        GatewayTokenInput(name="cancel", connection_id="local", max_concurrency=1), item
    )
    original = httpx.AsyncClient
    stream = RawStream([chat_bytes()[:40], chat_bytes()[40:]])
    monkeypatch.setattr(
        "tokenspeed.proxy.httpx.AsyncClient",
        lambda **kwargs: original(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, headers={"Content-Type": "text/event-stream"}, stream=stream
                )
            )
        ),
    )
    agents = SimpleNamespace(observing=False)
    state = SimpleNamespace(
        store=store, gateway=registry, agents=agents, bus=bus, observer_tasks=set()
    )
    app = SimpleNamespace(state=state)
    data = json.dumps(chat_body()).encode()

    async def receive():
        return {"type": "http.request", "body": data, "more_body": False}

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/gateway/v1/chat/completions",
            "query_string": b"",
            "headers": [(b"authorization", ("Bearer " + created["token"]).encode())],
            "server": ("127.0.0.1", 8765),
            "scheme": "http",
            "app": app,
        },
        receive,
    )
    response = await gateway_forward("chat/completions", request)
    assert registry._active[created["id"]] == 1
    assert await anext(response.body_iterator)
    with pytest.raises(asyncio.CancelledError):
        await response.body_iterator.athrow(asyncio.CancelledError())
    if state.observer_tasks:
        await asyncio.gather(*list(state.observer_tasks))
    assert registry._active[created["id"]] == 0
    assert registry._tokens[created["id"]]["stats"]["error_count"] == 1
    assert stream.closed
    store.close()


async def test_persisted_hash_survives_restart_and_cli_model_scope(tmp_path):
    store = Store(tmp_path)
    connection = {
        "id": "subscription",
        "name": "Codex",
        "protocol": "chat_completions",
        "model": "codex-default",
        "source_kind": "codex_cli",
    }
    registry = GatewayRegistry(store, EventBus())
    body = GatewayTokenInput(name="local", connection_id="subscription")
    result = await registry.create(body, connection)
    assert result["source_kind"] == "codex_cli"
    restored = GatewayRegistry(store, EventBus())
    request = SimpleNamespace(headers={"authorization": "Bearer " + result["token"]})
    assert restored.authenticate(request)["id"] == result["id"]
    with pytest.raises(Exception) as error:
        await registry.create(
            GatewayTokenInput(name="wrong", connection_id="subscription", allowed_models=["other"]),
            connection,
        )
    assert error.value.status_code == 422
    store.close()


async def test_cancel_before_upstream_headers_closes_client_and_releases_lease(
    tmp_path, monkeypatch
):
    store = Store(tmp_path)
    bus = EventBus()
    registry = GatewayRegistry(store, bus)
    item = {
        "id": "local",
        "name": "local",
        "base_url": "http://127.0.0.1:9999/v1",
        "model": "model-a",
        "protocol": "chat_completions",
    }
    store.put("connection", item)
    created = await registry.create(
        GatewayTokenInput(name="cancel", connection_id="local", max_concurrency=1), item
    )
    started = asyncio.Event()
    closed = asyncio.Event()

    class WaitingClient:
        def build_request(self, *args, **kwargs):
            return None

        async def send(self, *args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        async def aclose(self):
            closed.set()

    monkeypatch.setattr("tokenspeed.proxy.httpx.AsyncClient", lambda **kwargs: WaitingClient())
    state = SimpleNamespace(
        store=store,
        gateway=registry,
        agents=SimpleNamespace(observing=False),
        bus=bus,
        observer_tasks=set(),
    )
    data = json.dumps(chat_body()).encode()

    async def receive():
        return {"type": "http.request", "body": data, "more_body": False}

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/gateway/v1/chat/completions",
            "query_string": b"",
            "headers": [(b"authorization", ("Bearer " + created["token"]).encode())],
            "server": ("127.0.0.1", 8765),
            "scheme": "http",
            "app": SimpleNamespace(state=state),
        },
        receive,
    )
    task = asyncio.create_task(gateway_forward("chat/completions", request))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(closed.wait(), 2)
    if state.observer_tasks:
        await asyncio.gather(*list(state.observer_tasks))
    assert registry._active[created["id"]] == 0
    assert registry._tokens[created["id"]]["stats"]["error_count"] == 1
    store.close()
