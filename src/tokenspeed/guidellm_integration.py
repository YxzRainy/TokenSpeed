"""Isolated, optional GuideLLM integration; the main app never imports torch."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import signal
import subprocess
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

GUIDELLM_VERSION = "0.8.1"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
MAX_MESSAGE_BYTES = 4 * 1024 * 1024
ERROR_MESSAGES = {
    "dependencies_missing": "GuideLLM 环境不完整，请重新运行 scripts/install-guidellm.sh。",
    "invalid_config": "高级测试配置无效，请检查模型、接口地址和测试参数。",
    "execution_failed": "GuideLLM 执行失败，请确认上游支持流式 Chat Completions 或 Responses，以及当前模型参数。",
    "requests_failed": "GuideLLM 未取得成功请求，请检查密钥、模型、限流和上游协议支持。",
}


def _python_path() -> Path:
    return (
        PROJECT_ROOT
        / ".guidellm-venv"
        / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    )


def _probe_install(python: Path) -> bool:
    try:
        result = subprocess.run(
            [
                str(python),
                "-I",
                "-c",
                "import importlib.metadata, importlib.util; assert importlib.util.find_spec('guidellm'); print(importlib.metadata.version('guidellm'))",
            ],
            capture_output=True,
            timeout=3,
            check=False,
        )
        version = result.stdout.decode(errors="replace").strip()
        return result.returncode == 0 and version == GUIDELLM_VERSION
    except (OSError, subprocess.TimeoutExpired):
        return False


def guidellm_status() -> dict[str, Any]:
    """Check optional source and environment without importing the heavy engine."""
    available = (PROJECT_ROOT / "vendor/guidellm/src/guidellm/benchmark/benchmarker.py").is_file()
    python = _python_path()
    installed = available and python.is_file() and _probe_install(python)
    if not available:
        message = "尚未下载可选的 GuideLLM 源码。请按 README 中的高级引擎安装说明操作。"
    elif not installed:
        message = "GuideLLM 源码已就绪；运行 scripts/install-guidellm.sh 安装独立高级引擎。"
    else:
        message = "GuideLLM 0.8.1 独立引擎已安装；使用上游统计口径，不与原生测速混排。"
    return {
        "available": available,
        "installed": installed,
        "version": GUIDELLM_VERSION,
        "message": message,
    }


def _worker_command() -> list[str]:
    return [str(_python_path()), "-I", "-u", str(Path(__file__).with_name("guidellm_worker.py"))]


def _numeric_tree(value: Any, depth: int = 0) -> Any:
    """Allow only statistical values, discarding any raw config or text strings."""
    if depth > 20:
        return None
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, list):
        return [_numeric_tree(item, depth + 1) for item in value[:10000]]
    if isinstance(value, dict):
        return {
            str(key)[:128]: _numeric_tree(item, depth + 1)
            for key, item in list(value.items())[:2000]
        }
    return None


def _safe_report(raw: Any) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    benchmarks = raw.get("benchmarks") if isinstance(raw.get("benchmarks"), list) else []
    return {
        "version": GUIDELLM_VERSION,
        "method": "guidellm_original_statistics",
        "token_source": "provider_usage_only",
        "tokenizer": "none",
        "note": "原始 GuideLLM 统计；不下载 tokenizer，不以流块估算 token。时延口径与原生测速分别展示。",
        "benchmarks": [
            {
                "metrics": _numeric_tree(item.get("metrics", {})),
                "scheduler_metrics": _numeric_tree(item.get("scheduler_metrics", {})),
            }
            for item in benchmarks[:32]
            if isinstance(item, dict)
        ],
    }


async def _emit(emit: Callable[[dict[str, Any]], Awaitable[Any]], event: dict[str, Any]) -> None:
    with contextlib.suppress(Exception):
        await emit(event)


async def _stop_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None and os.name != "posix":
        return
    with contextlib.suppress(ProcessLookupError):
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGTERM)
        else:
            process.terminate()
    try:
        await asyncio.wait_for(process.wait(), timeout=2)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        await process.wait()
    finally:
        # A worker can exit before a spawned scheduler process.  The dedicated
        # session belongs exclusively to this run, so reap surviving descendants.
        if os.name == "posix":
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)


async def run_guidellm(
    connection: dict[str, Any],
    api_key: str | None,
    config: dict[str, Any],
    emit: Callable[[dict[str, Any]], Awaitable[Any]],
) -> dict[str, Any]:
    """Run the optional engine with credentials sent only over an anonymous pipe."""
    base = {
        "connection_id": connection["id"],
        "connection_name": connection["name"],
        "model": connection["model"],
        "engine": "guidellm",
    }
    if connection["protocol"] == "anthropic":
        return {
            **base,
            "status": "error",
            "report": {},
            "error": "高级压测暂不支持 Anthropic 原生协议，请使用原生测速。",
        }
    if not guidellm_status()["installed"]:
        return {
            **base,
            "status": "error",
            "report": {},
            "error": "高级引擎尚未安装，请运行 scripts/install-guidellm.sh。",
        }
    payload = {
        "connection": {
            key: connection[key]
            for key in (
                "id",
                "name",
                "base_url",
                "model",
                "protocol",
                "max_tokens_parameter",
                "send_temperature",
                "include_usage",
            )
            if key in connection
        },
        "api_key": api_key,
        "config": {
            key: config[key]
            for key in (
                "prompt",
                "max_tokens",
                "repetitions",
                "concurrency",
                "duration_seconds",
                "timeout_seconds",
                "temperature",
            )
            if key in config
        },
    }
    env = {key: value for key, value in os.environ.items() if not key.startswith("GUIDELLM__")}
    env.update(
        {
            "GUIDELLM__LOGGING": '{"console_log_level":null,"log_file_level":null}',
            "GUIDELLM__MAX_WORKER_PROCESSES": "1",
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "TOKENIZERS_PARALLELISM": "false",
        }
    )
    hostname = urlsplit(connection["base_url"]).hostname
    if hostname in {"localhost", "127.0.0.1", "::1"}:
        for proxy_key in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
        ):
            env.pop(proxy_key, None)
        no_proxy = env.get("NO_PROXY", env.get("no_proxy", ""))
        env["NO_PROXY"] = ",".join(filter(None, [no_proxy, hostname]))
        env["no_proxy"] = env["NO_PROXY"]
    process: asyncio.subprocess.Process | None = None
    report: dict[str, Any] = {}
    try:
        process = await asyncio.create_subprocess_exec(
            *_worker_command(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=os.name == "posix",
            env=env,
            cwd=str(PROJECT_ROOT / "vendor/guidellm"),
            limit=MAX_MESSAGE_BYTES,
        )
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
        await process.stdin.drain()
        process.stdin.close()
        await _emit(
            emit,
            {
                "type": "engine.progress",
                **base,
                "message": "高级引擎正在启动，随后执行受限并发测试。",
            },
        )
        timeout = (
            float(config.get("duration_seconds", 30))
            + float(config.get("timeout_seconds", 120))
            + 60
        )
        result_message: dict[str, Any] | None = None
        async with asyncio.timeout(timeout):
            while line := await process.stdout.readline():
                if len(line) > MAX_MESSAGE_BYTES:
                    raise ValueError("Worker result exceeds limit")
                try:
                    event = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "progress":
                    completed = event.get("completed")
                    if isinstance(completed, int) and 0 <= completed <= 1_000_000:
                        await _emit(
                            emit,
                            {
                                "type": "engine.progress",
                                **base,
                                "completed": completed,
                                "message": f"高级测试已处理 {completed} 个请求。",
                            },
                        )
                elif event.get("type") == "result":
                    result_message = event
            await process.wait()
        if result_message is None:
            raise ValueError("Missing worker result")
        report = _safe_report(result_message.get("report"))
        if process.returncode != 0 or result_message.get("status") != "success":
            code = result_message.get("error_code")
            return {
                **base,
                "status": "error",
                "report": report,
                "error": ERROR_MESSAGES.get(code, ERROR_MESSAGES["execution_failed"]),
            }
        return {**base, "status": "success", "report": report}
    except asyncio.CancelledError:
        if process is not None:
            await _stop_process(process)
        return {
            **base,
            "status": "cancelled",
            "report": report,
            "error": "高级测试已停止，工作进程已结束。",
        }
    except TimeoutError:
        if process is not None:
            await _stop_process(process)
        return {
            **base,
            "status": "error",
            "report": report,
            "error": "高级引擎超过运行时限，已结束工作进程。",
        }
    except (OSError, ValueError, BrokenPipeError, ConnectionResetError):
        if process is not None:
            await _stop_process(process)
        return {
            **base,
            "status": "error",
            "report": report,
            "error": ERROR_MESSAGES["execution_failed"],
        }
