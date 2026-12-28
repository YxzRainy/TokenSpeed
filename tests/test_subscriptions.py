import asyncio
import json
import time
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from tokenspeed.agents import AgentRegistry
from tokenspeed.app import create_app
from tokenspeed.storage import Store
from tokenspeed.subscriptions import (
    CODEX_MODEL,
    SUBSCRIPTION_TEST_PROMPT,
    SubscriptionRegistry,
    chat_prompt,
    cli_environment,
    command,
)


def test_bridge_command_disables_actions_and_does_not_inherit_api_keys(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "api-secret-canary")
    monkeypatch.setenv("CODEX_API_KEY", "other-secret-canary")
    monkeypatch.setenv("ACCESS_TOKEN", "oauth-secret-canary")
    args = command("/usr/bin/codex", CODEX_MODEL)
    assert "--ignore-user-config" in args and "--ignore-rules" in args
    assert "--ephemeral" in args
    assert args[args.index("--sandbox") + 1] == "read-only"
    for feature in ("shell_tool", "apps", "plugins", "hooks", "multi_agent", "computer_use"):
        assert args[args.index(feature) - 1] == "--disable"
    assert "OPENAI_API_KEY" not in cli_environment()
    assert "CODEX_API_KEY" not in cli_environment()
    assert "ACCESS_TOKEN" not in cli_environment()


@pytest.mark.parametrize(
    "extra",
    [
        {"max_tokens": 10},
        {"tools": []},
        {"temperature": 0},
        {"reasoning_effort": "high"},
        {"max_output_tokens": 20},
        {"stream_options": {"include_usage": "yes"}},
        {"n": 2},
        {"model": " --dangerously-bypass-approvals-and-sandbox"},
        {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": "x"}]}]},
    ],
)
def test_bridge_rejects_unsupported_parameters_instead_of_ignoring(extra):
    with pytest.raises(HTTPException) as caught:
        chat_prompt({"messages": [{"role": "user", "content": "hello"}], **extra})
    assert caught.value.status_code == 422


def test_conversation_is_data_not_a_shell_argument():
    dangerous = "$(touch /tmp/never-create-this-file); `whoami`"
    prompt, model, stream = chat_prompt(
        {"messages": [{"role": "user", "content": dangerous}], "stream": True}
    )
    assert json.loads(prompt)["conversation"][0]["content"] == dangerous
    assert model == CODEX_MODEL and stream
    assert dangerous not in command("codex", model)


async def test_launchd_probe_finds_cli_and_its_runtime_without_changing_parent_path(
    tmp_path, monkeypatch
):
    import os

    monkeypatch.setattr("tokenspeed.diagnostics.sys.platform", "darwin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    npm_bin = tmp_path / ".npm-global" / "bin"
    local_bin = tmp_path / ".local" / "bin"
    npm_bin.mkdir(parents=True)
    local_bin.mkdir(parents=True)
    codex = npm_bin / "codex"
    runtime = local_bin / "test-cli-runtime"
    codex.write_text("#!/usr/bin/env test-cli-runtime\n")
    runtime.write_text(
        "#!/bin/sh\n"
        'case "$2" in\n'
        "  --version) echo test-version;;\n"
        "  exec) echo --ignore-user-config;;\n"
        "  login) echo 'Logged in using ChatGPT';;\n"
        "esac\n"
    )
    codex.chmod(0o700)
    runtime.chmod(0o700)
    store = Store(tmp_path)
    try:
        status = await SubscriptionRegistry(store).codex_status(fresh=True)
        assert status["status"] == "available" and status["version"] == "test-version"
        assert os.environ["PATH"] == "/usr/bin:/bin"
    finally:
        store.close()


class FakeInput:
    def write(self, data):
        self.data = data

    async def drain(self):
        pass

    def close(self):
        pass


class FakeProcess:
    def __init__(self, events, eof=True):
        self.stdin = FakeInput()
        self.stdout = asyncio.StreamReader()
        for event in events:
            self.stdout.feed_data((json.dumps(event) + "\n").encode())
        if eof:
            self.stdout.feed_eof()
        self.returncode = None
        self.terminated = False

    async def wait(self):
        self.returncode = 0
        return 0

    def terminate(self):
        self.terminated = True
        self.stdout.feed_eof()

    def kill(self):
        self.terminate()


async def configured_registry(tmp_path, monkeypatch, process):
    store = Store(tmp_path)
    registry = SubscriptionRegistry(store)
    monkeypatch.setattr(registry, "codex_status", AsyncMock(return_value={"status": "available"}))
    monkeypatch.setattr("tokenspeed.subscriptions.shutil.which", lambda _, path: "/usr/bin/codex")
    monkeypatch.setattr(
        "tokenspeed.subscriptions.asyncio.create_subprocess_exec", AsyncMock(return_value=process)
    )
    return registry, store


async def test_complete_cli_reply_keeps_reported_usage(tmp_path, monkeypatch):
    process = FakeProcess(
        [
            {"type": "thread.started", "thread_id": "test"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "中文回答"}},
            {
                "type": "turn.completed",
                "usage": {"input_tokens": 12, "output_tokens": 5, "cached_input_tokens": 0},
            },
        ]
    )
    registry, store = await configured_registry(tmp_path, monkeypatch, process)
    try:
        text, usage = await registry.generate("private-prompt", CODEX_MODEL)
        assert text == "中文回答"
        assert usage == {"input_tokens": 12, "output_tokens": 5, "cached_input_tokens": 0}
        assert b"private-prompt" not in store.path.read_bytes()
    finally:
        store.close()


async def test_unexpected_tool_event_terminates_process(tmp_path, monkeypatch):
    process = FakeProcess(
        [
            {
                "type": "item.started",
                "item": {"type": "command_execution", "command": "private-command"},
            }
        ],
        eof=False,
    )
    registry, store = await configured_registry(tmp_path, monkeypatch, process)
    try:
        with pytest.raises(HTTPException) as caught:
            await registry.generate("prompt", CODEX_MODEL)
        assert caught.value.status_code == 502 and process.terminated
        assert "private-command" not in caught.value.detail
    finally:
        store.close()


async def test_cancelled_cli_request_reaps_process(tmp_path, monkeypatch):
    process = FakeProcess([], eof=False)
    registry, store = await configured_registry(tmp_path, monkeypatch, process)
    task = asyncio.create_task(registry.generate("prompt", CODEX_MODEL))
    try:
        for _ in range(30):
            if hasattr(process.stdin, "data"):
                break
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert process.terminated and process.returncode == 0
    finally:
        store.close()


def test_subscription_routes_require_internal_key_and_preserve_login(tmp_path, monkeypatch):
    with TestClient(create_app(tmp_path)) as client:
        registry = client.app.state.subscriptions
        monkeypatch.setattr(
            registry, "codex_status", AsyncMock(return_value={"status": "available"})
        )
        monkeypatch.setattr(
            registry,
            "generate",
            AsyncMock(return_value=("reply-canary", {"input_tokens": 10, "output_tokens": 3})),
        )
        assert client.get("/subscriptions/codex/v1/models").status_code == 401
        connection = client.post("/api/gateway/subscriptions/codex/connect").json()
        assert connection["source_kind"] == "codex_cli"
        assert registry.nonce not in client.get("/api/connections").text
        headers = {"Authorization": f"Bearer {registry.nonce}"}
        body = {"model": CODEX_MODEL, "messages": [{"role": "user", "content": "hello"}]}
        response = client.post(
            "/subscriptions/codex/v1/chat/completions", headers=headers, json=body
        )
        assert response.status_code == 200
        assert response.json()["usage"]["completion_tokens"] == 3
        stream = client.post(
            "/subscriptions/codex/v1/chat/completions",
            headers=headers,
            json={**body, "stream": True},
        )
        assert "data: [DONE]" in stream.text and "reply-canary" in stream.text
        assert stream.headers["x-tokenspeed-transport"] == "cli-buffered"
        guide = {"connection_ids": [connection["id"]], "engine": "guidellm"}
        assert client.post("/api/runs", json=guide).status_code == 422
        other = {"targets": [{"connection_id": connection["id"], "model": "another-model"}]}
        assert client.post("/api/runs", json=other).status_code == 422
        assert registry.generate.await_count == 2


def wait_for_run(client, run_id):
    for _ in range(200):
        run = client.get(f"/api/runs/{run_id}").json()
        if run["status"] != "running":
            return run
        time.sleep(0.01)
    pytest.fail("Run did not finish")


@pytest.mark.parametrize("source", ["codex", "qoder"])
def test_subscription_check_and_native_run(tmp_path, monkeypatch, source):
    with TestClient(create_app(tmp_path, client_probe=set)) as client:
        registry = client.app.state.subscriptions
        status = AsyncMock(return_value={"status": "available"})
        generate = AsyncMock(
            return_value=(
                "private-answer",
                {"input_tokens": 11, "output_tokens": 9, "cached_input_tokens": 2},
            )
        )
        if source == "codex":
            monkeypatch.setattr(registry, "codex_status", status)
            monkeypatch.setattr(registry, "generate", generate)
        else:
            monkeypatch.setattr("tokenspeed.subscriptions.qoder_status", status)
            monkeypatch.setattr("tokenspeed.subscriptions.generate_qoder", generate)
        channel = client.post(f"/api/gateway/subscriptions/{source}/connect").json()
        check = f"/api/connections/{channel['id']}/check"
        status.reset_mock()
        checked = client.post(check).json()
        assert checked["ok"] and checked["latency_ms"] >= 0
        assert checked["capabilities"]["login_verified"] == (source == "codex")
        assert not checked["capabilities"]["generation_verified"]
        if source == "codex":
            status.assert_awaited_once_with(fresh=True)
        status.return_value = {"status": "requires_login", "message": "请重新登录"}
        failed = client.post(check).json()
        assert not failed["ok"] and failed["message"] == "请重新登录"
        generate.assert_not_awaited()
        status.return_value = {"status": "available"}
        body = {
            "targets": [{"connection_id": channel["id"], "model": channel["model"]}],
            "preset": "custom",
            "prompt": "private-prompt",
            "max_tokens": 3,
            "temperature": 0.2,
        }
        started = client.post("/api/runs", json=body)
        assert started.status_code == 201
        run = wait_for_run(client, started.json()["id"])
        assert run["status"] == "completed" and run["summary"]["success"] == 1
        prompt, model = generate.await_args.args
        assert json.loads(prompt) == {
            "conversation": [{"role": "user", "content": "private-prompt"}]
        }
        assert model == channel["model"] and generate.await_count == 1
        (sample,) = run["results"]
        assert sample["timing_source"] == sample["transport"] == "cli_buffered"
        assert sample["ttft_ms"] is sample["first_text_ms"] is sample["last_generation_ms"] is None
        assert sample["stream_events"] == 0 and sample["cache_read_tokens"] == 2
        assert sample["avg_tps"] == pytest.approx(9000 / sample["duration_ms"])
        assert run["summary"]["output_tokens"] == 9 and run["summary"]["ttft_ms"] is None
        exported = client.get(f"/api/runs/{run['id']}/export?format=csv").text
        assert "cli_buffered" in exported
        for secret in ("private-answer", "private-prompt", registry.nonce):
            assert secret not in json.dumps(run) + exported


def test_mixed_run_keeps_http_timing_and_excludes_missing_cli_usage(tmp_path, monkeypatch):
    async def perform(connection, key, config, emit):
        return {
            "id": config["request_id"],
            "connection_id": connection["id"],
            "status": "success",
            "avg_tps": 42,
            "ttft_ms": 12,
            "output_tokens": 21,
        }

    with TestClient(create_app(tmp_path, client_probe=set)) as client:
        registry = client.app.state.subscriptions
        monkeypatch.setattr(
            registry, "codex_status", AsyncMock(return_value={"status": "available"})
        )
        monkeypatch.setattr(
            registry,
            "generate",
            AsyncMock(
                side_effect=[
                    ("answer", {"output_tokens": True}),
                    RuntimeError("private-client-error"),
                ]
            ),
        )
        monkeypatch.setattr("tokenspeed.runner.perform_request", perform)
        cli = client.post("/api/gateway/subscriptions/codex/connect").json()
        api = client.post("/api/demo").json()["connections"][0]
        body = {"connection_ids": [cli["id"], api["id"]], "repetitions": 2}
        run = wait_for_run(client, client.post("/api/runs", json=body).json()["id"])
        assert run["summary"]["total"] == 4 and run["summary"]["success"] == 3
        assert run["summary"]["avg_tps"] == 42 and run["summary"]["ttft_ms"] == 12
        assert run["summary"]["by_connection"][0]["avg_tps"] is None
        assert run["summary"]["error"] == 1 and "private-client-error" not in str(run)


async def test_subscription_run_cancel_stops_cli_and_emits_no_fake_progress(tmp_path, monkeypatch):
    started, stopped = asyncio.Event(), asyncio.Event()

    async def blocked(*_):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    app = create_app(tmp_path, client_probe=set)
    async with app.router.lifespan_context(app):
        manager = app.state.runs
        monkeypatch.setattr(app.state.subscriptions, "generate", blocked)
        events = []
        monkeypatch.setattr(app.state.bus, "publish", events.append)
        config = {"engine": "native", "concurrency": 1, "repetitions": 1, "timeout_seconds": 5}
        connection = {
            "id": "subscription-codex",
            "model": CODEX_MODEL,
            "name": "Codex",
            "protocol": "chat_completions",
            "source_kind": "codex_cli",
        }
        run = await manager.start(config, [connection], "hello")
        task = manager.tasks[run["id"]]
        await asyncio.wait_for(started.wait(), 2)
        await manager.cancel(run["id"])
        await asyncio.wait_for(task, 2)
        assert stopped.is_set()
        assert app.state.store.get("run", run["id"])["status"] == "cancelled"
        assert [e["type"] for e in events if e["type"].startswith("request.")] == [
            "request.started",
            "request.completed",
        ]


def test_built_in_channels_follow_server_port_without_rewriting_user_urls_or_history(tmp_path):
    old = "http://127.0.0.1:8765"
    new = "http://127.0.0.1:8766"
    store = Store(tmp_path)
    channels = [
        {"id": "demo-chat", "is_demo": True, "base_url": old + "/mock/v1"},
        {
            "id": "subscription-codex",
            "source_kind": "codex_cli",
            "base_url": old + "/subscriptions/codex/v1",
        },
        {"id": "my-api", "base_url": old + "/v1"},
    ]
    for channel in channels:
        store.put("connection", channel)
    store.put("run", {"id": "old-run", "status": "completed", "connection_snapshots": channels})
    store.close()
    with TestClient(create_app(tmp_path, local_port=8766, client_probe=set)) as client:
        items = client.get("/api/connections").json()
        assert {c["id"]: c["base_url"] for c in items} == {
            "demo-chat": new + "/mock/v1",
            "subscription-codex": new + "/subscriptions/codex/v1",
            "my-api": old + "/v1",
        }
        for c in items:
            assert client.app.state.store.get("connection", c["id"])["base_url"] == c["base_url"]
        assert client.get("/api/runs/old-run").json()["connection_snapshots"] == channels
    store = Store(tmp_path)
    assert store.get("connection", "subscription-codex") == channels[1]
    store.close()


def test_managed_subscription_key_is_renewed_without_persisting_it(tmp_path):
    store = Store(tmp_path)
    store.put(
        "connection",
        {"id": "subscription-codex", "source_kind": "codex_cli", "secret_storage": "session"},
    )
    first = SubscriptionRegistry(store)
    first_key = first.nonce
    second = SubscriptionRegistry(store)
    assert second.nonce != first_key
    assert store.session_keys["subscription-codex"] == second.nonce
    assert second.nonce.encode() not in store.path.read_bytes()
    store.close()


def subscription_test_registry(tmp_path, monkeypatch, generate):
    store = Store(tmp_path)
    registry = SubscriptionRegistry(store)
    monkeypatch.setattr(
        registry,
        "codex_status",
        AsyncMock(return_value={"status": "available", "version": "codex-cli 0.154.0"}),
    )
    monkeypatch.setattr(registry, "generate", generate)
    return registry, AgentRegistry(store), store


async def test_subscription_test_reports_monotonic_average_and_keeps_text_private(
    tmp_path, monkeypatch
):
    generate = AsyncMock(
        return_value=("output-private-canary", {"input_tokens": 12, "output_tokens": 80})
    )
    registry, agents, store = subscription_test_registry(tmp_path, monkeypatch, generate)
    clock = {"now": 1000.0}
    monkeypatch.setattr("tokenspeed.subscriptions.monotonic_ms", lambda: clock["now"])
    try:
        assert registry.test_snapshot() is None
        started = await registry.start_test(agents)
        assert started["status"] == "running" and started["avg_tps"] is None
        clock["now"] = 3000.0
        await registry.test_task
        result = registry.test_snapshot()
        assert result["status"] == "success"
        assert result["duration_ms"] == 2000 and result["avg_tps"] == 40
        assert result["input_tokens"] == 12 and result["output_tokens"] == 80
        assert result["client_version"] == "codex-cli 0.154.0"
        generate.assert_awaited_once_with(SUBSCRIPTION_TEST_PROMPT, CODEX_MODEL)
        session = agents.snapshot()["sessions"][0]
        assert session["id"] == f"subscription-test:{result['id']}"
        assert session["source"] == "subscription_test"
        assert session["avg_tps"] == 40
        assert session["calls"][0]["ttft_ms"] is None
        assert session["calls"][0]["transport"] == "cli_buffered"
        serialized = json.dumps(result).encode() + store.path.read_bytes()
        assert b"output-private-canary" not in serialized
        assert SUBSCRIPTION_TEST_PROMPT.encode() not in serialized
        assert registry.nonce.encode() not in serialized
    finally:
        await registry.close()
        store.close()


@pytest.mark.parametrize(
    "usage", [{}, {"output_tokens": None}, {"output_tokens": True}, {"output_tokens": -1}]
)
async def test_subscription_test_missing_usage_does_not_invent_speed(tmp_path, monkeypatch, usage):
    registry, agents, store = subscription_test_registry(
        tmp_path, monkeypatch, AsyncMock(return_value=("answer", usage))
    )
    try:
        await registry.start_test(agents)
        await registry.test_task
        result = registry.test_snapshot()
        assert result["status"] == "success"
        assert result["output_tokens"] is result["avg_tps"] is None
        assert agents.snapshot()["sessions"][0]["avg_tps"] is None
    finally:
        await registry.close()
        store.close()


async def test_subscription_test_failure_is_sanitized_and_can_be_retried(tmp_path, monkeypatch):
    generate = AsyncMock(side_effect=RuntimeError("secret-error-canary"))
    registry, agents, store = subscription_test_registry(tmp_path, monkeypatch, generate)
    try:
        await registry.start_test(agents)
        await registry.test_task
        result = registry.test_snapshot()
        assert result["status"] == "error" and result["error"]
        assert result["avg_tps"] is None
        assert "secret-error-canary" not in json.dumps(result)
        assert b"secret-error-canary" not in store.path.read_bytes()
        assert agents.snapshot()["sessions"][0]["calls"][0]["status"] == "error"
        generate.side_effect = None
        generate.return_value = ("answer", {"output_tokens": 5})
        await registry.start_test(agents)
        await registry.test_task
        assert registry.test_snapshot()["status"] == "success"
    finally:
        await registry.close()
        store.close()


async def test_subscription_test_running_elapsed_duplicate_and_cancellation(tmp_path, monkeypatch):
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def blocked(*_):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    registry, agents, store = subscription_test_registry(tmp_path, monkeypatch, blocked)
    clock = {"now": 1000.0}
    monkeypatch.setattr("tokenspeed.subscriptions.monotonic_ms", lambda: clock["now"])
    try:
        started = await registry.start_test(agents)
        await entered.wait()
        clock["now"] = 2500.0
        running = registry.test_snapshot()
        assert running["duration_ms"] == 1500 and running["avg_tps"] is None
        with pytest.raises(HTTPException) as caught:
            await registry.start_test(agents)
        assert caught.value.status_code == 409
        result = await registry.cancel_test(agents)
        assert result["id"] == started["id"] and result["status"] == "cancelled"
        assert result["duration_ms"] == 1500 and result["avg_tps"] is None
        assert cancelled.is_set() and registry.test_task.done()
        assert agents.snapshot()["sessions"][0]["calls"][0]["status"] == "cancelled"
    finally:
        await registry.close()
        store.close()


async def test_subscription_test_honors_paused_observation_and_shutdown(tmp_path, monkeypatch):
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def blocked(*_):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    registry, agents, store = subscription_test_registry(tmp_path, monkeypatch, blocked)
    agents.observing = False
    try:
        await registry.start_test(agents)
        await entered.wait()
        await registry.close()
        assert cancelled.is_set()
        assert registry.test_snapshot()["status"] == "cancelled"
        assert agents.snapshot()["sessions"] == []
    finally:
        await registry.close()
        store.close()


async def test_subscription_test_cancel_before_first_task_step(tmp_path, monkeypatch):
    generate = AsyncMock(return_value=("answer", {"output_tokens": 80}))
    registry, agents, store = subscription_test_registry(tmp_path, monkeypatch, generate)
    try:
        started = await registry.start_test(agents)
        result = await registry.cancel_test(agents)
        assert result["id"] == started["id"] and result["status"] == "cancelled"
        assert result["output_tokens"] is result["avg_tps"] is None
        generate.assert_not_awaited()
        assert agents.snapshot()["sessions"][0]["calls"][0]["status"] == "cancelled"
    finally:
        await registry.close()
        store.close()


def test_subscription_test_http_lifecycle_and_unavailable_login(tmp_path, monkeypatch):
    with TestClient(create_app(tmp_path)) as client:
        registry = client.app.state.subscriptions
        monkeypatch.setattr(
            registry, "codex_status", AsyncMock(return_value={"status": "requires_login"})
        )
        generate = AsyncMock()
        monkeypatch.setattr(registry, "generate", generate)
        assert client.get("/api/agents/subscription-test").json() == {"test": None}
        assert client.post("/api/agents/subscription-test").status_code == 422
        generate.assert_not_awaited()
        assert client.post("/api/agents/subscription-test/cancel").json() == {"test": None}

        async def blocked(*_):
            await asyncio.Event().wait()

        monkeypatch.setattr(registry, "generate", blocked)
        monkeypatch.setattr(
            registry,
            "codex_status",
            AsyncMock(return_value={"status": "available", "version": "test-cli"}),
        )
        started = client.post("/api/agents/subscription-test")
        assert started.status_code == 202 and started.json()["test"]["status"] == "running"
        assert client.post("/api/agents/subscription-test").status_code == 409
        assert client.get("/api/agents/subscription-test").json()["test"]["avg_tps"] is None
        result = client.post("/api/agents/subscription-test/cancel").json()["test"]
        assert result["id"] == started.json()["test"]["id"]
        assert result["status"] == "cancelled"
        assert client.get("/api/agents/subscription-test").json()["test"] == result
