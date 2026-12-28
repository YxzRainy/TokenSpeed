"""Real loopback HTTP tests: buffers, background tasks and disconnects included."""

import threading
import time
from socket import socket

import httpx
import pytest
import uvicorn

from tokenspeed.app import create_app


@pytest.fixture
def live_app(tmp_path):
    with socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    app = create_app(tmp_path)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10, trust_env=False) as client:
        yield client, app
    server.should_exit = True
    thread.join(timeout=10)
    assert not thread.is_alive()


def wait_run(client, run_id):
    for _ in range(200):
        result = client.get(f"/api/runs/{run_id}").json()
        if result["status"] != "running":
            return result
        time.sleep(0.03)
    pytest.fail("run did not finish")


def test_three_protocols_use_real_http_and_aggregate(live_app):
    client, _ = live_app
    demo = client.post("/api/demo").json()["connections"]
    run = client.post(
        "/api/runs",
        json={"connection_ids": [c["id"] for c in demo], "repetitions": 1, "concurrency": 3},
    ).json()
    result = wait_run(client, run["id"])
    assert result["status"] == "completed", result
    assert result["summary"]["success"] == 3
    assert result["summary"]["output_tokens"] == 360
    for m in result["results"]:
        assert m["output_tokens"] == 120
        assert m["avg_tps"] == pytest.approx(120000 / m["duration_ms"], rel=0.001)
        assert m["ttft_ms"] > 200  # the heartbeat is sent at time zero
        assert m["text_chars"] > 60
    assert "最终用量" not in client.get(f"/api/runs/{run['id']}/export").text


def test_proxy_forwards_before_completion_and_stop_observing_preserves_stream(live_app):
    client, app = live_app
    demo = client.post("/api/demo").json()["connections"]
    connection = next(c for c in demo if c["protocol"] == "chat_completions")
    endpoint = f"/proxy/{connection['id']}/v1/chat/completions"
    payload = {
        "model": "tokenspeed-demo",
        "stream": True,
        "messages": [{"role": "user", "content": "private"}],
    }
    started = time.monotonic()
    with client.stream("POST", endpoint, json=payload) as response:
        assert response.status_code == 200
        chunks = response.iter_bytes()
        first = next(chunks)
        assert b"synthetic" in first
        assert time.monotonic() - started < 0.7
        client.post("/api/agents/observation", json={"enabled": False})
        remainder = b"".join(chunks)
    assert b"[DONE]" in remainder
    assert client.get("/api/agents").json()["sessions"] == []
    client.post("/api/agents/observation", json={"enabled": True})
    # Delay persistence deliberately; transfer must complete independently of it.
    original = app.state.agents.ingest

    def slow_ingest(events):
        time.sleep(0.5)
        original(events)

    app.state.agents.ingest = slow_ingest
    started = time.monotonic()
    with client.stream(
        "POST",
        endpoint,
        json=payload,
        headers={"User-Agent": "codex-test", "x-tokenspeed-session-id": "session-live"},
    ) as response:
        assert b"[DONE]" in b"".join(response.iter_bytes())
    assert time.monotonic() - started < 1.4
    for _ in range(60):
        sessions = client.get("/api/agents").json()["sessions"]
        if sessions:
            break
        time.sleep(0.03)
    assert sessions[0]["id"] == "session-live"
    call = sessions[0]["calls"][0]
    assert call["output_tokens"] == 120
    assert call["duration_ms"] < 1300  # excludes the deliberate .5s storage delay
    assert call["avg_tps"] > 80
    assert not sessions[0]["turns"]


def test_installed_guidellm_runs_both_protocols_without_tokenizer(live_app):
    """Exercise the real pinned engine when its optional environment is installed."""
    from tokenspeed.guidellm_integration import guidellm_status

    if not guidellm_status()["installed"]:
        pytest.skip("optional GuideLLM environment is not installed")
    client, _ = live_app
    channels = client.post("/api/demo").json()["connections"]
    ids = [c["id"] for c in channels if c["protocol"] in {"chat_completions", "responses"}]
    response = client.post(
        "/api/runs",
        json={
            "connection_ids": ids,
            "engine": "guidellm",
            "repetitions": 1,
            "concurrency": 1,
            "duration_seconds": 10,
            "timeout_seconds": 15,
            "max_tokens": 128,
        },
    )
    assert response.status_code == 201, response.text
    run = response.json()
    deadline = time.monotonic() + 90
    while run["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.15)
        run = client.get(f"/api/runs/{run['id']}").json()
    assert run["status"] == "completed", run.get("guidellm_reports")
    assert len(run["guidellm_reports"]) == 2
    for result in run["guidellm_reports"]:
        assert result["status"] == "success", result
        assert result["report"]["tokenizer"] == "none"
        metrics = result["report"]["benchmarks"][0]["metrics"]
        assert metrics["request_totals"]["successful"] == 1
        assert metrics["output_token_count"]["successful"]["total_sum"] == 120
        assert "这是一个" not in str(result)
    assert client.get(f"/api/runs/{run['id']}/export?format=json").status_code == 200
    assert client.get(f"/api/runs/{run['id']}/export?format=csv").status_code == 422
