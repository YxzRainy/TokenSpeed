"""Qoder uses official CLI login and reports only verified text/usage fields."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from tokenspeed.qoder_bridge import (
    QODER_MODEL,
    REQUIRED_FLAGS,
    generate_qoder,
    parse_qoder_result,
    qoder_command,
    qoder_environment,
    qoder_status,
)


def result(**kwargs):
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "中文回答",
        "usage": {"input_tokens": 9, "output_tokens": 4, "cache_read_input_tokens": 0},
        **kwargs,
    }


def test_text_command_disables_tools_mcp_settings_and_transcripts(monkeypatch):
    monkeypatch.setenv("QODER_PERSONAL_ACCESS_TOKEN", "private-pat-canary")
    monkeypatch.setenv("OPENAI_API_KEY", "private-api-canary")
    monkeypatch.setenv("QODER_CONFIG_DIR", "/tmp/qoder-existing-login")
    args = qoder_command("/usr/bin/qoder", QODER_MODEL)
    assert args[args.index("--tools") + 1] == ""
    assert args[args.index("--setting-sources") + 1] == ""
    assert "--strict-mcp-config" in args and "--no-session-persistence" in args
    assert args[args.index("--max-turns") + 1] == "1"
    assert "--model" not in args
    env = qoder_environment()
    assert "QODER_PERSONAL_ACCESS_TOKEN" not in env
    assert "OPENAI_API_KEY" not in env
    assert env["QODER_CONFIG_DIR"] == "/tmp/qoder-existing-login"
    assert qoder_command("qoder", "performance")[-2:] == ["--model", "performance"]
    with pytest.raises(HTTPException):
        qoder_command("qoder", "--tools=all")


def test_official_result_shape_usage_does_not_double_count_model_snapshots():
    raw = result(modelUsage={"x": {"inputTokens": 999, "outputTokens": 999}})
    answer, usage = parse_qoder_result(json.dumps(raw).encode())
    assert answer == "中文回答"
    assert usage == {"input_tokens": 9, "output_tokens": 4, "cached_input_tokens": 0}
    assert parse_qoder_result(json.dumps(result(usage=None)).encode())[1] == {}
    assert parse_qoder_result(json.dumps(result(usage={"output_tokens": True})).encode())[1] == {}


@pytest.mark.parametrize(
    "raw",
    [
        b"private-auth-failure-canary",
        b"[]",
        json.dumps(result(is_error=True, errors=["private-auth-canary"])).encode(),
        json.dumps(result(subtype="error_max_turns", result="private-error-canary")).encode(),
        json.dumps({"result": "unverified-without-terminal-event"}).encode(),
    ],
)
def test_malformed_or_error_results_do_not_echo_client_output(raw):
    with pytest.raises(HTTPException) as caught:
        parse_qoder_result(raw)
    assert caught.value.status_code == 502
    assert "canary" not in caught.value.detail


class FakeInput:
    def write(self, data):
        self.data = data

    async def drain(self):
        pass

    def close(self):
        pass


class FakeProcess:
    def __init__(self, payload=None, eof=True, code=0):
        self.stdin = FakeInput()
        self.stdout = asyncio.StreamReader()
        if payload is not None:
            self.stdout.feed_data(payload)
        if eof:
            self.stdout.feed_eof()
        self.returncode = None
        self.code = code
        self.terminated = False
        self.killed = False

    async def wait(self):
        self.returncode = self.code
        return self.code

    def terminate(self):
        self.terminated = True
        self.stdout.feed_eof()

    def kill(self):
        self.killed = True
        self.terminate()


def mock_process(monkeypatch, process):
    monkeypatch.setattr("tokenspeed.qoder_bridge.shutil.which", lambda _, path: "/usr/bin/qoder")
    create = AsyncMock(return_value=process)
    monkeypatch.setattr("tokenspeed.qoder_bridge.asyncio.create_subprocess_exec", create)
    return create


async def test_generation_uses_stdin_and_disposable_working_directory(monkeypatch):
    process = FakeProcess(json.dumps(result()).encode())
    create = mock_process(monkeypatch, process)
    prompt = "private-prompt-canary $(touch /tmp/not-created)"
    answer, usage = await generate_qoder(prompt, QODER_MODEL)
    assert answer == "中文回答" and usage["output_tokens"] == 4
    assert prompt.encode() == process.stdin.data
    assert prompt not in create.call_args.args
    assert not Path(create.call_args.kwargs["cwd"]).exists()


async def test_nonzero_exit_is_sanitized(monkeypatch):
    process = FakeProcess(b"private-auth-canary", code=1)
    mock_process(monkeypatch, process)
    with pytest.raises(HTTPException) as caught:
        await generate_qoder("prompt")
    assert caught.value.status_code == 502
    assert "private" not in caught.value.detail


async def test_output_size_limit_terminates_and_reaps(monkeypatch):
    process = FakeProcess(b"x" * 1000)
    mock_process(monkeypatch, process)
    monkeypatch.setattr("tokenspeed.qoder_bridge.MAX_OUTPUT_BYTES", 20)
    with pytest.raises(HTTPException) as caught:
        await generate_qoder("prompt")
    assert caught.value.status_code == 502
    assert process.terminated and process.returncode == 0


async def test_timeout_terminates_and_reaps(monkeypatch):
    process = FakeProcess(eof=False)
    mock_process(monkeypatch, process)
    monkeypatch.setattr("tokenspeed.qoder_bridge.TIMEOUT_SECONDS", 0.01)
    with pytest.raises(HTTPException) as caught:
        await generate_qoder("prompt")
    assert caught.value.status_code == 504
    assert process.terminated and process.returncode == 0


async def test_cancellation_reaps_child(monkeypatch):
    process = FakeProcess(eof=False)
    mock_process(monkeypatch, process)
    task = asyncio.create_task(generate_qoder("prompt"))
    while not hasattr(process.stdin, "data"):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert process.terminated and process.returncode == 0


async def test_status_missing_cli_does_not_read_auth(monkeypatch):
    monkeypatch.setattr("tokenspeed.qoder_bridge.shutil.which", lambda _, path: None)
    assert (await qoder_status())["status"] == "not_installed"
    with pytest.raises(HTTPException) as caught:
        await generate_qoder("prompt")
    assert caught.value.status_code == 503


async def test_status_probes_help_without_inference_or_secret_output(monkeypatch):
    monkeypatch.setattr("tokenspeed.qoder_bridge.shutil.which", lambda _, path: "/usr/bin/qoder")
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return type("Run", (), {"stdout": " ".join(REQUIRED_FLAGS), "returncode": 0})()

    monkeypatch.setattr("tokenspeed.qoder_bridge.subprocess.run", run)
    status = await qoder_status()
    assert status["status"] == "available"
    assert calls == [["/usr/bin/qoder", "--version"], ["/usr/bin/qoder", "--help"]]
