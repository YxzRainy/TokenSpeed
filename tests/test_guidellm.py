"""Contracts for the isolated optional engine, without installing torch."""

import asyncio
import json
import os
import sys

import pytest

from tokenspeed import guidellm_integration as integration
from tokenspeed.guidellm_worker import RequestSource, build_spec


def connection(protocol="chat_completions"):
    return {
        "id": "channel",
        "name": "本地",
        "base_url": "http://127.0.0.1:9999/v1",
        "model": "test-model",
        "protocol": protocol,
    }


def config():
    return {
        "prompt": "PRIVATE PROMPT",
        "max_tokens": 128,
        "repetitions": 5,
        "concurrency": 2,
        "duration_seconds": 10,
        "timeout_seconds": 5,
        "temperature": 0.2,
    }


def test_spec_disables_server_extensions_and_uses_separate_limits():
    spec = build_spec({"connection": connection(), "config": config(), "api_key": "SECRET KEY"})
    backend = spec["backend"]
    assert backend["target"] == "http://127.0.0.1:9999"
    assert backend["api_routes"] == {"/v1/chat/completions": "v1/chat/completions"}
    assert backend["validate_backend"] is False
    assert backend["verify"] is True
    assert backend["follow_redirects"] is False
    assert backend["extras"]["body"]["stream_options"]["continuous_usage_stats"] is None
    assert backend["extras"]["body"]["max_tokens"] == 128
    assert backend["extras"]["body"]["max_completion_tokens"] is None
    assert "max_tokens" not in backend
    assert spec["profile"]["streams"] == [2]
    assert spec["constraints"] == {"max_requests": {"count": 5}, "max_duration": {"seconds": 10.0}}


def test_responses_spec_preserves_route_prefix_and_does_not_download_tokenizer():
    target = connection("responses") | {
        "base_url": "https://provider.invalid/prefix/v1/responses?api-version=2026"
    }
    spec = build_spec({"connection": target, "config": config()})
    assert spec["backend"]["api_routes"]["/v1/responses"] == "prefix/v1/responses"
    assert spec["backend"]["extras"]["body"] == {
        "max_output_tokens": 128,
        "store": False,
        "temperature": 0.2,
    }
    assert spec["backend"]["extras"]["params"] == {"api-version": "2026"}
    assert "tokenizer" not in spec
    assert "PRIVATE" not in json.dumps(RequestSource("PRIVATE PROMPT", 5).info)


def test_anthropic_is_explicitly_unsupported():
    with pytest.raises(ValueError, match="Unsupported"):
        build_spec({"connection": connection("anthropic"), "config": config()})


def test_status_distinguishes_source_and_installed_environment(tmp_path, monkeypatch):
    monkeypatch.setattr(integration, "PROJECT_ROOT", tmp_path)
    status = integration.guidellm_status()
    assert status == {
        "available": False,
        "installed": False,
        "version": "0.8.1",
        "message": status["message"],
    }
    marker = tmp_path / "vendor/guidellm/src/guidellm/benchmark/benchmarker.py"
    marker.parent.mkdir(parents=True)
    marker.touch()
    status = integration.guidellm_status()
    assert status["available"] is True
    assert status["installed"] is False
    python = tmp_path / ".guidellm-venv/bin/python"
    python.parent.mkdir(parents=True)
    python.touch()
    monkeypatch.setattr(integration, "_probe_install", lambda _: True)
    assert integration.guidellm_status()["installed"] is True


def test_report_whitelist_excludes_config_request_text_and_error_strings():
    report = integration._safe_report(
        {
            "config": {"api_key": "SECRET KEY"},
            "requests": [{"text": "PRIVATE OUTPUT"}],
            "benchmarks": [
                {
                    "metrics": {
                        "output_tokens": {"mean": 23},
                        "text": "PRIVATE OUTPUT",
                        "bad": float("nan"),
                    },
                    "scheduler_metrics": {"requests_made": {"successful": 5}},
                    "config": {"prompt": "PRIVATE PROMPT"},
                }
            ],
        }
    )
    text = json.dumps(report, allow_nan=False)
    assert "SECRET" not in text and "PRIVATE" not in text
    assert report["benchmarks"][0]["metrics"]["output_tokens"]["mean"] == 23
    assert report["tokenizer"] == "none"
    assert report["benchmarks"][0]["metrics"]["bad"] is None


def fake_worker(monkeypatch, tmp_path, script):
    # The real worker uses this directory as its cwd. A clean source archive
    # does not include the optional submodule, even for the fake subprocess.
    (tmp_path / "vendor/guidellm").mkdir(parents=True)
    monkeypatch.setattr(integration, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(integration, "guidellm_status", lambda: {"installed": True})
    monkeypatch.setattr(
        integration, "_worker_command", lambda: [sys.executable, "-u", "-c", script]
    )


@pytest.mark.asyncio
async def test_worker_uses_stdin_not_arguments_and_sanitizes_output(monkeypatch, tmp_path):
    script = """
import json,os,sys
p=json.loads(sys.stdin.readline())
assert p['api_key']=='SECRET KEY'
assert p['config']['prompt']=='PRIVATE PROMPT'
assert 'PRIVATE' not in ' '.join(sys.argv)
assert '127.0.0.1' in os.environ['NO_PROXY']
print(json.dumps({'type':'progress','completed':3,'message':'SECRET KEY'}),flush=True)
print(json.dumps({'type':'result','status':'success','report':{'config':p,'benchmarks':[{'metrics':{'request_latency':{'mean':0.5}},'scheduler_metrics':{'requests_made':{'successful':5}}}]}}),flush=True)
"""
    fake_worker(monkeypatch, tmp_path, script)
    emitted = []

    async def emit(event):
        emitted.append(event)

    result = await integration.run_guidellm(connection(), "SECRET KEY", config(), emit)
    assert result["status"] == "success"
    assert result["report"]["benchmarks"][0]["metrics"]["request_latency"]["mean"] == 0.5
    assert "PRIVATE" not in json.dumps(result)
    assert "SECRET" not in json.dumps(emitted)
    assert any(event.get("completed") == 3 for event in emitted)


@pytest.mark.asyncio
async def test_worker_error_message_is_actionable_without_raw_stderr(monkeypatch, tmp_path):
    fake_worker(
        monkeypatch,
        tmp_path,
        "import sys,json; sys.stdin.readline(); print('SECRET KEY',file=sys.stderr); print(json.dumps({'type':'result','status':'error','error_code':'dependencies_missing','message':'PRIVATE PROMPT'})); sys.exit(1)",
    )

    async def emit(event):
        return None

    result = await integration.run_guidellm(connection(), None, config(), emit)
    assert result["status"] == "error"
    assert "install-guidellm.sh" in result["error"]
    assert "SECRET" not in json.dumps(result)
    assert "PRIVATE" not in json.dumps(result)


@pytest.mark.asyncio
async def test_missing_worker_result_is_an_error(monkeypatch, tmp_path):
    fake_worker(
        monkeypatch,
        tmp_path,
        "import sys; sys.stdin.readline(); print('third-party console noise')",
    )

    async def emit(event):
        return None

    assert (await integration.run_guidellm(connection(), None, config(), emit))["status"] == "error"


@pytest.mark.asyncio
async def test_uninstalled_optional_engine_returns_clear_error(monkeypatch):
    monkeypatch.setattr(integration, "guidellm_status", lambda: {"installed": False})

    async def emit(event):
        return None

    result = await integration.run_guidellm(connection(), None, config(), emit)
    assert result["status"] == "error"
    assert "尚未安装" in result["error"]


@pytest.mark.asyncio
async def test_cancelling_run_terminates_the_real_worker_process(monkeypatch, tmp_path):
    fake_worker(monkeypatch, tmp_path, "import sys,time; sys.stdin.readline(); time.sleep(30)")
    spawned = []
    real_spawn = asyncio.create_subprocess_exec

    async def capture(*args, **kwargs):
        process = await real_spawn(*args, **kwargs)
        spawned.append(process)
        return process

    monkeypatch.setattr(integration.asyncio, "create_subprocess_exec", capture)
    started = asyncio.Event()

    async def emit(event):
        started.set()

    task = asyncio.create_task(integration.run_guidellm(connection(), "SECRET KEY", config(), emit))
    await asyncio.wait_for(started.wait(), timeout=3)
    task.cancel()
    result = await asyncio.wait_for(task, timeout=5)
    assert result["status"] == "cancelled"
    assert spawned[0].returncode is not None
    if os.name == "posix":
        with pytest.raises(ProcessLookupError):
            os.kill(spawned[0].pid, 0)
