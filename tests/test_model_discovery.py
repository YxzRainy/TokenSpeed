"""Model catalogue privacy, protocol contracts, and per-run model overrides."""

import time

import httpx
import pytest
from fastapi.testclient import TestClient

from tokenspeed.app import create_app
from tokenspeed.discovery import MAX_PAGE_BYTES

ASYNC_CLIENT = httpx.AsyncClient


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path)) as result:
        yield result


def mock_catalogue(monkeypatch, handler):
    def make_client(**kwargs):
        return ASYNC_CLIENT(**kwargs, transport=httpx.MockTransport(handler))

    monkeypatch.setattr("tokenspeed.discovery.httpx.AsyncClient", make_client)


def saved_connection(client, **kwargs):
    response = client.post(
        "/api/connections",
        json={
            "name": "Catalogue test",
            "base_url": "https://models.example/v1",
            "model": "default-model",
            "api_key": "private-model-key-canary",
            **kwargs,
        },
    )
    assert response.status_code == 201
    return response.json()


def discover(client, **kwargs):
    return client.post(
        "/api/models/discover",
        json={"base_url": "https://models.example/v1", "protocol": "responses", **kwargs},
    )


@pytest.mark.parametrize("protocol", ["responses", "chat_completions", "anthropic"])
def test_discovery_uses_native_auth_normalizes_endpoint_and_deduplicates(
    client, monkeypatch, protocol
):
    calls = []
    endpoint = {
        "responses": "responses",
        "chat_completions": "chat/completions",
        "anthropic": "messages",
    }[protocol]

    def upstream(request):
        calls.append(request)
        assert request.method == "GET"
        assert request.url.path == "/v1/models"
        if protocol == "anthropic":
            assert request.headers["x-api-key"] == "temporary-key-canary"
            assert request.headers["anthropic-version"] == "2023-06-01"
            assert request.url.params["limit"] == "200"
        else:
            assert request.headers["Authorization"] == "Bearer temporary-key-canary"
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "model-a", "display_name": "A"},
                    {"id": "model-a"},
                    {"id": "model-b"},
                    {"no_id": "ignored"},
                    {"id": ""},
                    {"id": 42},
                ],
                "has_more": False,
            },
        )

    mock_catalogue(monkeypatch, upstream)
    response = discover(
        client,
        base_url=f"https://models.example/v1/{endpoint}",
        protocol=protocol,
        api_key="temporary-key-canary",
    )
    assert response.status_code == 200
    assert response.json() == {
        "models": [{"id": "model-a", "name": "A"}, {"id": "model-b"}],
        "count": 2,
        "truncated": False,
    }
    assert len(calls) == 1
    assert "temporary-key-canary" not in response.text
    assert b"temporary-key-canary" not in client.app.state.store.path.read_bytes()
    assert not client.app.state.store.list("connection")


def test_saved_key_is_reused_without_modification_and_not_sent_to_new_destination(
    client, monkeypatch
):
    item = saved_connection(client, protocol="responses")
    calls = []

    def upstream(request):
        calls.append(request)
        assert request.headers["authorization"] == "Bearer private-model-key-canary"
        return httpx.Response(200, json={"data": [{"id": "available-model"}]})

    mock_catalogue(monkeypatch, upstream)
    response = discover(client, connection_id=item["id"])
    assert response.status_code == 200
    assert client.app.state.store.credential(item) == "private-model-key-canary"
    assert (
        discover(client, connection_id=item["id"], base_url="https://other.example/v1").status_code
        == 422
    )
    assert discover(client, connection_id="does-not-exist").status_code == 404
    assert len(calls) == 1


def test_explicit_key_overrides_saved_key_for_edited_destination(client, monkeypatch):
    item = saved_connection(client, protocol="responses")

    def upstream(request):
        assert request.url.host == "other.example"
        assert request.headers["authorization"] == "Bearer replacement-key"
        return httpx.Response(200, json={"data": []})

    mock_catalogue(monkeypatch, upstream)
    assert (
        discover(
            client,
            connection_id=item["id"],
            base_url="https://other.example/v1",
            api_key="replacement-key",
        ).status_code
        == 200
    )
    assert client.app.state.store.credential(item) == "private-model-key-canary"


def test_environment_key_and_missing_environment(client, monkeypatch):
    monkeypatch.setenv("TOKENSPEED_TEST_CATALOGUE_KEY", "env-key-canary")

    def upstream(request):
        assert request.headers["authorization"] == "Bearer env-key-canary"
        return httpx.Response(200, json={"data": []})

    mock_catalogue(monkeypatch, upstream)
    assert discover(client, api_key_env="TOKENSPEED_TEST_CATALOGUE_KEY").status_code == 200
    assert discover(client, api_key_env="TOKENSPEED_MISSING_ENV_KEY").status_code == 422
    assert discover(client, api_key_env="not a valid variable").status_code == 422


@pytest.mark.parametrize("status", [401, 404, 429, 500, 302])
def test_error_body_and_credentials_never_returned(client, monkeypatch, status):
    mock_catalogue(
        monkeypatch,
        lambda request: httpx.Response(
            status,
            text="private-upstream-error-canary temporary-key-canary",
            headers={"Location": "https://other.example/"},
        ),
    )
    response = discover(client, api_key="temporary-key-canary")
    assert response.status_code == 502
    assert str(status) in response.text
    assert "private-upstream" not in response.text
    assert "temporary-key" not in response.text


@pytest.mark.parametrize("content", [b"<html>private-error-canary</html>", b"null", b'{"data":{}}'])
def test_malformed_catalogue_gives_safe_error(client, monkeypatch, content):
    mock_catalogue(monkeypatch, lambda request: httpx.Response(200, content=content))
    response = discover(client)
    assert response.status_code == 502
    assert "private-error-canary" not in response.text


def test_response_size_and_timeout_are_bounded(client, monkeypatch):
    mock_catalogue(
        monkeypatch, lambda request: httpx.Response(200, content=b"x" * (MAX_PAGE_BYTES + 1))
    )
    assert discover(client).status_code == 502

    def timeout(request):
        raise httpx.ReadTimeout("private-timeout-canary", request=request)

    mock_catalogue(monkeypatch, timeout)
    response = discover(client)
    assert response.status_code == 504
    assert "private-timeout-canary" not in response.text


def test_anthropic_pagination_and_repeated_cursor_are_bounded(client, monkeypatch):
    pages = []

    def upstream(request):
        pages.append(request.url.params.get("after_id"))
        if len(pages) == 1:
            return httpx.Response(
                200, json={"data": [{"id": "first"}], "has_more": True, "last_id": "first"}
            )
        return httpx.Response(
            200, json={"data": [{"id": "second"}], "has_more": True, "last_id": "first"}
        )

    mock_catalogue(monkeypatch, upstream)
    result = discover(client, protocol="anthropic").json()
    assert pages == [None, "first"]
    assert result == {"models": [{"id": "first"}, {"id": "second"}], "count": 2, "truncated": True}


def test_catalogue_count_is_bounded(client, monkeypatch):
    mock_catalogue(
        monkeypatch,
        lambda request: httpx.Response(
            200, json={"data": [{"id": f"model-{i}"} for i in range(1200)]}
        ),
    )
    result = discover(client).json()
    assert result["count"] == 1000
    assert len(result["models"]) == 1000
    assert result["truncated"] is True


def test_multi_model_targets_dispatch_and_preserve_saved_default(client, monkeypatch):
    observed = []

    async def perform(connection, api_key, config, emit):
        assert api_key == "private-model-key-canary"
        observed.append(connection["model"])
        return {
            "id": config["request_id"],
            "connection_id": connection["id"],
            "connection_name": connection["name"],
            "model": connection["model"],
            "protocol": connection["protocol"],
            "status": "success",
            "duration_ms": 2000 if connection["model"] == "model-a" else 4000,
            "ttft_ms": 100,
            "output_tokens": 100,
            "avg_tps": 50 if connection["model"] == "model-a" else 25,
        }

    monkeypatch.setattr("tokenspeed.runner.perform_request", perform)
    item = saved_connection(client)
    targets = [
        {"connection_id": item["id"], "model": model} for model in ["model-a", "model-a", "model-b"]
    ]
    response = client.post("/api/runs", json={"targets": targets, "repetitions": 2})
    assert response.status_code == 201
    run = response.json()
    for _ in range(100):
        run = client.get(f"/api/runs/{run['id']}").json()
        if run["status"] != "running":
            break
        time.sleep(0.01)
    assert run["status"] == "completed"
    assert sorted(observed) == ["model-a", "model-a", "model-b", "model-b"]
    assert len(run["connection_snapshots"]) == 2
    assert run["summary"]["total"] == 4
    assert {row["model"]: row["avg_tps"] for row in run["summary"]["by_connection"]} == {
        "model-a": 50,
        "model-b": 25,
    }
    assert client.app.state.store.get("connection", item["id"])["model"] == "default-model"
    assert "private-model-key-canary" not in client.get(f"/api/runs/{run['id']}/export").text
    assert b"private-model-key-canary" not in client.app.state.store.path.read_bytes()


def test_targets_validation_rejects_empty_mixed_unknown_and_too_many(client):
    item = saved_connection(client)
    target = {"connection_id": item["id"], "model": "a"}
    for body in (
        {},
        {"connection_ids": []},
        {"targets": []},
        {"targets": [target], "connection_ids": [item["id"]]},
        {"targets": [{**target, "model": " "}]},
        {"targets": [target] * 21},
    ):
        assert client.post("/api/runs", json=body).status_code == 422
    assert (
        client.post(
            "/api/runs", json={"targets": [{"connection_id": "unknown", "model": "a"}]}
        ).status_code
        == 404
    )


def test_demo_catalogue_labels_all_synthetic_profiles(client):
    result = client.get("/mock/v1/models").json()
    assert {item["id"] for item in result["data"]} == {
        "tokenspeed-demo",
        "tokenspeed-demo-fast",
        "tokenspeed-demo-slow",
    }
    assert all("本地模拟" in item["display_name"] for item in result["data"])


@pytest.mark.parametrize("route", ["/api/models/discover", "/api/connections"])
@pytest.mark.parametrize("key", [{"secret": "invalid-key-canary"}, "invalid-key-canary" * 300])
def test_validation_never_echoes_rejected_credentials(client, route, key):
    response = client.post(
        route,
        json={
            "name": "Test",
            "base_url": "https://models.example/v1",
            "model": "model-a",
            "api_key": key,
        },
    )
    assert response.status_code == 422
    assert "invalid-key-canary" not in response.text
    assert response.json()["detail"]
    assert all(set(error) == {"loc", "type", "msg"} for error in response.json()["detail"])
    assert response.json()["detail"][0]["loc"] == ["body", "api_key"]


def test_root_validation_never_echoes_private_prompt_or_context(client):
    response = client.post(
        "/api/runs",
        json={"targets": [], "preset": "custom", "prompt": "private-root-prompt-canary"},
    )
    assert response.status_code == 422
    assert "private-root-prompt-canary" not in response.text
    assert all(set(error) == {"loc", "type", "msg"} for error in response.json()["detail"])
    assert response.json()["detail"][0]["loc"] == ["body"]


@pytest.mark.parametrize("source", ["explicit", "environment", "saved"])
@pytest.mark.parametrize(
    "key", ["private-key-canary中文", "private-key-canary\ninvalid", "private-key-canary\x7f"]
)
def test_non_ascii_and_control_keys_fail_before_upstream_without_echo(
    client, monkeypatch, source, key
):
    def upstream(request):
        pytest.fail("Invalid credentials must be rejected before contacting upstream")

    mock_catalogue(monkeypatch, upstream)
    fields = {}
    if source == "explicit":
        fields["api_key"] = key
    elif source == "environment":
        monkeypatch.setenv("TOKENSPEED_INVALID_HEADER_KEY", key)
        fields["api_key_env"] = "TOKENSPEED_INVALID_HEADER_KEY"
    else:
        item = saved_connection(client, protocol="responses", api_key=key)
        fields["connection_id"] = item["id"]
    response = discover(client, **fields)
    assert response.status_code == 422
    assert response.json()["detail"] == "API Key 格式无效，请检查是否包含中文或控制字符"
    assert "private-key-canary" not in response.text
