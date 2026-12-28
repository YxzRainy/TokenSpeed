import asyncio
import time

import httpx
import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from tokenspeed.app import create_app


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path)) as result:
        yield result


def connection(client, **kwargs):
    body = {"name": "Test", "base_url": "https://example.com/v1", "model": "test-model", **kwargs}
    response = client.post("/api/connections", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def test_frontend_html_revalidates_after_rebuild(client):
    for path in ("/", "/index.html", "/?agent=codex"):
        response = client.get(path)
        assert response.status_code == 200
        assert "no-cache" in response.headers["cache-control"]
    assert client.get("/api/health").headers["cache-control"] == "no-store"


async def test_event_streams_leave_room_for_dashboard_requests(tmp_path):
    app = create_app(tmp_path, client_probe=set)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as ui,
    ):
        subscribers = app.state.bus.subscribers
        tasks = []

        async def subscribe(path, **kwargs):
            count = len(subscribers)
            task = asyncio.create_task(ui.get(path, **kwargs))
            tasks.append(task)
            async with asyncio.timeout(2):
                while len(subscribers) == count:
                    assert not task.done()
                    await asyncio.sleep(0.005)
            return task

        try:
            for _ in range(3):
                await subscribe("/api/events")
            async with asyncio.timeout(2):
                assert (await ui.get("/api/events")).status_code == 204
                active = await subscribe("/api/events?foreground=true")
                assert (await ui.get("/api/events?foreground=true")).status_code == 204
                assert (await ui.get("/api/agents?compact=true&progress=true")).status_code == 200
            await subscribe("/api/events", headers={"user-agent": "another browser"})
            active.cancel()
            await asyncio.gather(active, return_exceptions=True)
            assert len(subscribers) == 4
            await subscribe("/api/events?foreground=true")
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert not subscribers


@pytest.mark.parametrize("disconnect_at", ["http.response.start", "http.response.body"])
async def test_event_stream_releases_slot_when_send_is_cancelled(tmp_path, disconnect_at):
    app = create_app(tmp_path, client_probe=set)
    endpoint = next(
        route.endpoint for route in app.routes if getattr(route, "path", "") == "/api/events"
    )
    scope = {"type": "http", "asgi": {"spec_version": "2.4"}, "http_version": "1.1", "headers": []}

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == disconnect_at:
            raise asyncio.CancelledError

    async with app.router.lifespan_context(app):
        for _ in range(4):
            response = await endpoint(Request(scope, receive))
            assert response.status_code == 200
            with pytest.raises(asyncio.CancelledError):
                await response(scope, receive, send)
            assert not app.state.bus.subscribers


def test_configuration_secrets_and_origin(client):
    item = connection(client, api_key="secret-canary-not-on-disk")
    assert item["has_api_key"] is True
    assert "api_key" not in item
    assert "secret-canary" not in client.get("/api/connections").text
    assert b"secret-canary" not in client.app.state.store.path.read_bytes()
    assert (
        client.post(
            "/api/connections", json={}, headers={"Origin": "https://evil.example"}
        ).status_code
        == 403
    )
    assert client.get("/api/health", headers={"Host": "evil.example"}).status_code == 403
    assert (
        client.post(
            "/api/connections", json={"name": "x", "base_url": "file:///etc/passwd", "model": "x"}
        ).status_code
        == 422
    )
    assert client.delete(f"/api/connections/{item['id']}").status_code == 204
    assert not client.app.state.store.session_keys


def test_benchmark_history_and_exports_never_store_prompt(client, monkeypatch):
    async def fake_perform(connection, api_key, config, emit):
        assert config["prompt"] == "private-prompt-canary"
        assert api_key == "secret-key"
        await emit({"type": "request.progress", "text_delta": "private-response-canary"})
        return {
            "id": config["request_id"],
            "connection_id": connection["id"],
            "connection_name": connection["name"],
            "model": connection["model"],
            "protocol": connection["protocol"],
            "status": "success",
            "duration_ms": 2000,
            "ttft_ms": 200,
            "first_text_ms": 400,
            "output_tokens": 100,
            "input_tokens": 10,
            "avg_tps": 50,
            "token_source": "usage",
            "text_chars": 40,
        }

    monkeypatch.setattr("tokenspeed.runner.perform_request", fake_perform)
    item = connection(client, name="=DANGEROUS()", api_key="secret-key")
    started = client.post(
        "/api/runs",
        json={
            "connection_ids": [item["id"]],
            "preset": "custom",
            "prompt": "private-prompt-canary",
            "repetitions": 2,
        },
    ).json()
    for _ in range(50):
        run = client.get(f"/api/runs/{started['id']}").json()
        if run["status"] != "running":
            break
        time.sleep(0.01)
    assert run["status"] == "completed"
    assert run["summary"]["avg_tps"] == 50
    assert run["summary"]["output_tokens"] == 200
    exported = client.get(f"/api/runs/{run['id']}/export").text
    assert (
        "private-prompt" not in exported
        and "private-response" not in exported
        and "secret-key" not in exported
    )
    csv = client.get(f"/api/runs/{run['id']}/export?format=csv").text
    assert "'=DANGEROUS()" in csv
    assert client.get(f"/api/runs/{run['id']}/export?format=xml").status_code == 422
    assert run["config"]["prompt_sha256"]


def test_cancellation_stops_all_workers(client, monkeypatch):
    seen = []

    async def blocking(connection, api_key, config, emit):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            seen.append("cancelled")
            return {
                "id": config["request_id"],
                "connection_id": connection["id"],
                "connection_name": connection["name"],
                "model": "x",
                "protocol": "responses",
                "status": "cancelled",
            }

    monkeypatch.setattr("tokenspeed.runner.perform_request", blocking)
    item = connection(client)
    run = client.post(
        "/api/runs", json={"connection_ids": [item["id"]], "repetitions": 5, "concurrency": 2}
    ).json()
    time.sleep(0.03)
    assert client.delete(f"/api/connections/{item['id']}").status_code == 409
    client.post(f"/api/runs/{run['id']}/cancel")
    for _ in range(50):
        run = client.get(f"/api/runs/{run['id']}").json()
        if run["status"] != "running":
            break
        time.sleep(0.01)
    assert run["status"] == "cancelled"
    assert len(seen) == 2
    assert not client.app.state.runs.workers


def test_optional_engine_fails_explicitly_when_not_installed(client, monkeypatch):
    monkeypatch.setattr("tokenspeed.app.guidellm_status", lambda: {"installed": False})
    item = connection(client)
    assert (
        client.post(
            "/api/runs", json={"connection_ids": [item["id"]], "engine": "guidellm"}
        ).status_code
        == 503
    )


def test_otlp_malformed_and_observation_control(client):
    assert (
        client.post(
            "/otel/v1/logs", content=b"not-json", headers={"Content-Type": "application/json"}
        ).status_code
        == 400
    )
    assert client.post("/otel/v1/metrics", json={}).status_code == 404
    assert client.post("/api/agents/observation", json={"enabled": False}).json() == {
        "observing": False
    }
    assert client.post("/otel/v1/logs", json={"resourceLogs": []}).status_code == 200
    assert client.get("/api/agents").json()["sessions"] == []
    assert client.get("/api/agents/setup?agent=codex&auth_mode=subscription").status_code == 200


def test_schema_diagnostics_are_memory_only_and_respect_paused_observation(client):
    payload = {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [{"key": "service.name", "value": {"stringValue": "codex"}}]
                },
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "name": "responses_websocket.stream_request",
                                "traceId": "0123456789abcdef0123456789abcdef",
                                "spanId": "0123456789abcdef",
                                "startTimeUnixNano": "1793318400000000000",
                                "endTimeUnixNano": "1793318401000000000",
                                "attributes": [
                                    {
                                        "key": "request_id",
                                        "value": {"stringValue": "private-id-canary"},
                                    },
                                    {
                                        "key": "prompt",
                                        "value": {"stringValue": "private-prompt-canary"},
                                    },
                                ],
                            }
                        ]
                    }
                ],
            }
        ]
    }
    assert client.post("/otel/v1/traces", json=payload).status_code == 200
    result = client.get("/api/agents/diagnostics")
    schema = result.json()["telemetry_schema"]
    assert schema["records"] == 1
    assert schema["schemas"][0]["timing"]["span_duration_ms"] == 1000
    assert "traceId" in schema["schemas"][0]["record_fields"]
    assert "private-id-canary" not in result.text
    assert "private-prompt-canary" not in result.text
    assert client.get("/api/agents").json()["sessions"] == []
    assert b"responses_websocket.stream_request" not in client.app.state.store.path.read_bytes()
    client.post("/api/agents/observation", json={"enabled": False})
    assert client.post("/otel/v1/traces", json=payload).status_code == 200
    assert client.get("/api/agents/diagnostics").json()["telemetry_schema"]["records"] == 1


def test_recovery_marks_inflight_as_interrupted(tmp_path):
    from tokenspeed.storage import Store

    store = Store(tmp_path)
    store.put("run", {"id": "stale", "status": "running"})
    store.close()
    with TestClient(create_app(tmp_path)) as client:
        assert client.get("/api/runs/stale").json()["status"] == "interrupted"
