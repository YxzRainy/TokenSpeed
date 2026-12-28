"""Personal, local subscription bridges; authentication remains in the official client."""

import asyncio
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import time
import uuid
from tempfile import TemporaryDirectory

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from tokenspeed.agents import utc_now
from tokenspeed.diagnostics import client_path
from tokenspeed.engine import Emitter, StreamMeter
from tokenspeed.qoder_bridge import QODER_MODEL, generate_qoder, qoder_status

router = APIRouter()
CODEX_CONNECTION = "subscription-codex"
CODEX_MODEL = "codex-default"
CODEX_DOCS = "https://learn.chatgpt.com/docs/non-interactive-mode"
SUBSCRIPTION_TEST_PROMPT = (
    "请直接写一篇约1200字的中文文章，题目为《从清晨到夜晚，观察一座城市》。"
    "按一天的时间顺序展开，使用完整自然段，包含街道、交通、工作、饮食和夜色的具体描写。"
    "只输出文章正文，不要解释任务，不要提出问题，不要使用工具、读取文件或执行任何操作。"
)
DISABLED_FEATURES = (
    "shell_tool",
    "apps",
    "plugins",
    "hooks",
    "browser_use",
    "computer_use",
    "in_app_browser",
    "image_generation",
    "multi_agent",
    "code_mode",
    "code_mode_host",
    "view_image",
    "workspace_dependencies",
    "sleep_tool",
    "skill_search",
    "shell_snapshot",
)


def is_subscription(connection: dict) -> bool:
    return connection.get("source_kind") in {"codex_cli", "qoder_cli"}


def cli_environment() -> dict[str, str]:
    allowed = {
        "HOME",
        "USER",
        "LOGNAME",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "CODEX_HOME",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    }
    return {
        **{key: value for key, value in os.environ.items() if key in allowed},
        "PATH": client_path(),
        "TERM": "dumb",
    }


def monotonic_ms() -> float:
    return time.perf_counter() * 1000


def command(executable: str, model: str) -> list[str]:
    args = [
        executable,
        "exec",
        "--ignore-user-config",
        "--ignore-rules",
        "--ephemeral",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--json",
        "--color",
        "never",
        "--enable",
        "skip_host_skill_discovery",
        "-c",
        'approval_policy="never"',
        "-c",
        'web_search="disabled"',
        "-c",
        "agents.enabled=false",
        "-c",
        "tools.view_image=false",
        "-c",
        "project_doc_max_bytes=0",
        "-c",
        "suppress_unstable_features_warning=true",
        "-c",
        'model_reasoning_effort="low"',
        "-c",
        'developer_instructions="Answer only the supplied text conversation. Do not use tools, access files, or perform actions. Return only the answer text."',
    ]
    for feature in DISABLED_FEATURES:
        args.extend(("--disable", feature))
    if model != CODEX_MODEL:
        args.extend(("--model", model))
    return [*args, "-"]


def chat_prompt(body: object) -> tuple[str, str, bool]:
    if not isinstance(body, dict):
        raise HTTPException(422, "请求必须是 JSON 对象")
    if set(body) - {"messages", "model", "stream", "stream_options", "n"} or body.get("n", 1) != 1:
        raise HTTPException(
            422,
            "订阅 CLI 桥接仅支持纯文本 messages、model、stream；采样、输出上限和工具参数请使用 API 渠道",
        )
    model = body.get("model", CODEX_MODEL)
    if not isinstance(model, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}", model.strip()
    ):
        raise HTTPException(422, "模型 ID 无效")
    streaming = body.get("stream", False)
    if not isinstance(streaming, bool):
        raise HTTPException(422, "stream 必须是布尔值")
    options = body.get("stream_options")
    if options is not None and (
        not isinstance(options, dict)
        or set(options) - {"include_usage"}
        or "include_usage" in options
        and not isinstance(options["include_usage"], bool)
    ):
        raise HTTPException(422, "stream_options 仅支持布尔类型的 include_usage")
    messages = body.get("messages")
    if not isinstance(messages, list) or not 1 <= len(messages) <= 200:
        raise HTTPException(422, "messages 需要包含 1–200 条文本消息")
    clean = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in {
            "system",
            "developer",
            "user",
            "assistant",
        }:
            raise HTTPException(422, "仅支持 system、developer、user、assistant 文本消息")
        text = message.get("content")
        if isinstance(text, list):
            if any(
                not isinstance(part, dict)
                or part.get("type") != "text"
                or not isinstance(part.get("text"), str)
                for part in text
            ):
                raise HTTPException(422, "订阅 CLI 桥接当前仅支持文本")
            text = "\n".join(part["text"] for part in text)
        if not isinstance(text, str):
            raise HTTPException(422, "消息内容必须是文本")
        clean.append({"role": message["role"], "content": text})
    prompt = json.dumps({"conversation": clean}, ensure_ascii=False)
    if len(prompt) > 100000:
        raise HTTPException(413, "文本请求超过 100000 字符")
    return prompt, model.strip(), streaming


class SubscriptionRegistry:
    def __init__(self, store):
        self.store = store
        self.nonce = secrets.token_urlsafe(40)
        self.semaphore = asyncio.Semaphore(2)
        self.cached_status: dict | None = None
        self.status_time = 0.0
        self.tasks: set[asyncio.Task] = set()
        self.test_job: dict | None = None
        self.test_started = 0.0
        self.test_task: asyncio.Task | None = None
        self.test_lock = asyncio.Lock()
        for connection in store.list("connection"):
            if is_subscription(connection):
                store.session_keys[connection["id"]] = self.nonce

    async def close(self):
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def test_snapshot(self) -> dict | None:
        if self.test_job is None:
            return None
        result = dict(self.test_job)
        if result["status"] == "running":
            result["duration_ms"] = round(max(0, monotonic_ms() - self.test_started), 3)
        return result

    async def start_test(self, agents) -> dict:
        async with self.test_lock:
            if self.test_job and self.test_job["status"] == "running":
                raise HTTPException(409, "本机订阅测速正在进行")
            info = await self.codex_status(fresh=True)
            if info["status"] != "available":
                raise HTTPException(422, info.get("message") or "请先登录本机 Codex")
            self.test_started = monotonic_ms()
            self.test_job = {
                "id": uuid.uuid4().hex,
                "source": "codex",
                "status": "running",
                "model": CODEX_MODEL,
                "started_at": utc_now(),
                "duration_ms": 0,
                "output_tokens": None,
                "input_tokens": None,
                "avg_tps": None,
                "client_version": info.get("version"),
                "error": None,
            }
            self.test_task = asyncio.create_task(self._run_test(agents))
            self.tasks.add(self.test_task)
            self.test_task.add_done_callback(self.tasks.discard)
            return self.test_snapshot()

    async def _run_test(self, agents):
        job = self.test_job
        try:
            _, usage = await self.generate(SUBSCRIPTION_TEST_PROMPT, CODEX_MODEL)
            counts = {
                field: value
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0
                else None
                for field in ("input_tokens", "output_tokens")
                for value in [usage.get(field)]
            }
            job.update(status="success", **counts)
        except asyncio.CancelledError:
            job["status"] = "cancelled"
        except Exception:
            job.update(status="error", error="订阅测速失败，请检查本机登录和剩余额度后重试")
        await self._finish_test(job, agents)

    async def _finish_test(self, job, agents):
        job["duration_ms"] = round(max(0, monotonic_ms() - self.test_started), 3)
        if (
            job["status"] == "success"
            and job["output_tokens"] is not None
            and job["duration_ms"] > 0
        ):
            job["avg_tps"] = round(job["output_tokens"] * 1000 / job["duration_ms"], 3)
        event = {
            "id": f"subscription-test-result:{job['id']}",
            "session_id": f"subscription-test:{job['id']}",
            "request_id": job["id"],
            "kind": "request",
            "agent": "codex",
            "source": "subscription_test",
            "connection_id": CODEX_CONNECTION,
            "connection_name": "Codex · 订阅测速",
            "protocol": "cli",
            "transport": "cli_buffered",
            "timing_source": "cli_buffered",
            "duration_scope": "request",
            "timestamp": job["started_at"],
            "end_time": utc_now(),
            **{
                field: job[field]
                for field in (
                    "model",
                    "client_version",
                    "status",
                    "duration_ms",
                    "input_tokens",
                    "output_tokens",
                )
            },
        }
        await asyncio.to_thread(agents.ingest, [event])

    async def cancel_test(self, agents) -> dict | None:
        async with self.test_lock:
            task = self.test_task
            if task and self.test_job and self.test_job["status"] == "running":
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                if self.test_job["status"] == "running":
                    # Cancellation can arrive before the coroutine's first step.
                    self.test_job["status"] = "cancelled"
                    await self._finish_test(self.test_job, agents)
            return self.test_snapshot()

    async def codex_status(self, fresh: bool = False) -> dict:
        if not fresh and self.cached_status and time.monotonic() - self.status_time < 30:
            return self.cached_status
        environment = cli_environment()
        executable = shutil.which("codex", path=environment["PATH"])
        info = {
            "id": "codex",
            "name": "Codex",
            "status": "not_installed",
            "message": "安装 Codex CLI 后可连接本机订阅登录",
            "docs_url": CODEX_DOCS,
        }
        if executable:

            def probe():
                kwargs = {
                    "capture_output": True,
                    "text": True,
                    "timeout": 5,
                    "env": environment,
                }
                version = subprocess.run([executable, "--version"], **kwargs).stdout.strip()[:100]
                help_text = subprocess.run([executable, "exec", "--help"], **kwargs).stdout
                login = subprocess.run([executable, "login", "status"], **kwargs)
                signed_in = "logged in using chatgpt" in (login.stdout + login.stderr).lower()
                return version, "--ignore-user-config" in help_text, signed_in

            try:
                version, compatible, signed_in = await asyncio.to_thread(probe)
                info.update(
                    version=version,
                    status="available"
                    if signed_in and compatible
                    else "requires_login"
                    if compatible
                    else "unverified",
                    message="复用本机 ChatGPT 登录；纯文本回答完成后返回，非原生逐块流"
                    if signed_in and compatible
                    else "先在本机终端运行 codex login"
                    if compatible
                    else "需要支持 --ignore-user-config 的 Codex CLI 版本",
                )
            except (OSError, TimeoutError, subprocess.TimeoutExpired):
                info.update(status="unverified", message="无法确认本机 Codex CLI 状态")
        saved = self.store.get("connection", CODEX_CONNECTION)
        if saved and saved.get("source_kind") == "codex_cli":
            info["connection_id"] = CODEX_CONNECTION
        self.cached_status, self.status_time = info, time.monotonic()
        return info

    async def probe(self, source: str) -> dict:
        return await qoder_status() if source == "qoder" else await self.codex_status(fresh=True)

    async def check(self, connection: dict) -> dict:
        # /models is a fixed alias even after logout. Probe the client without generating.
        started = monotonic_ms()
        source = connection["source_kind"].removesuffix("_cli")
        info = await self.probe(source)
        ok = info["status"] == "available"
        message = info.get("message") or "无法确认本机客户端状态"
        if ok:
            message = (
                "Codex 已登录。检查未生成内容，可通过测速验证模型调用。"
                if source == "codex"
                else "Qoder 客户端可用。登录和模型权限需通过测速验证。"
            )
        return {
            "ok": ok,
            "latency_ms": round(monotonic_ms() - started, 2),
            "message": message,
            "capabilities": {
                "login_verified": ok and source == "codex",
                "generation_verified": False,
            },
        }

    async def generate_text(self, source: str, prompt: str, model: str) -> tuple[str, dict]:
        if source == "qoder":
            async with self.semaphore:
                return await generate_qoder(prompt, model)
        return await self.generate(prompt, model)

    async def measure(self, connection: dict, config: dict, emit: Emitter) -> dict:
        """Run through the same isolated CLI as the gateway, without a loopback SSE stream."""
        request_id = config["request_id"]
        identity = {
            "connection_id": connection["id"],
            "connection_name": connection["name"],
            "model": connection["model"],
            "started_at": utc_now(),
            "transport": "cli_buffered",
        }
        await emit({"type": "request.started", "request_id": request_id, **identity})
        meter = StreamMeter(connection["protocol"])
        status, error = "success", None
        try:
            prompt, model, _ = chat_prompt(
                {
                    "model": connection["model"],
                    "messages": [{"role": "user", "content": config["prompt"]}],
                }
            )
            async with asyncio.timeout(config["timeout_seconds"]):
                answer, counts = await self.generate_text(
                    connection["source_kind"].removesuffix("_cli"), prompt, model
                )
            if not answer:
                raise HTTPException(502, "本机客户端未返回文本回答")
            meter.feed_cli(answer, counts)
        except asyncio.CancelledError:
            status, error = "cancelled", "测试已停止"
        except TimeoutError:
            status, error = "error", "请求超时"
        except HTTPException as exc:
            status, error = "error", exc.detail
        except Exception:
            status, error = "error", "订阅测速失败，请检查本机登录和剩余额度后重试"
        result = {
            **meter.finish(status, error),
            **identity,
            "id": request_id,
            "protocol": connection["protocol"],
            "source": "native",
            "timing_source": "cli_buffered",
        }
        await emit({"type": "request.completed", "request_id": request_id, "measurement": result})
        return result

    async def generate(self, prompt: str, model: str) -> tuple[str, dict]:
        status = await self.codex_status()
        if status["status"] != "available":
            raise HTTPException(503, status["message"])
        environment = cli_environment()
        executable = shutil.which("codex", path=environment["PATH"])
        if not executable:
            raise HTTPException(503, "本机未安装 Codex CLI")
        async with self.semaphore:
            with TemporaryDirectory(prefix="tokenspeed-chat-") as directory:
                process = await asyncio.create_subprocess_exec(
                    *command(executable, model),
                    cwd=directory,
                    env=environment,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    limit=2 * 1024 * 1024,
                )
                try:
                    async with asyncio.timeout(180):
                        process.stdin.write(prompt.encode())
                        await process.stdin.drain()
                        process.stdin.close()
                        answer, usage, received, completed = "", {}, 0, False
                        async for line in process.stdout:
                            received += len(line)
                            if received > 8 * 1024 * 1024:
                                raise HTTPException(502, "Codex 返回内容超过本地桥接上限")
                            try:
                                event = json.loads(line)
                            except (ValueError, UnicodeError):
                                continue
                            if not isinstance(event, dict):
                                continue
                            if event.get("type") in {"turn.failed", "error"}:
                                raise HTTPException(
                                    502, "Codex 调用失败，请检查本机登录、模型权限及剩余额度"
                                )
                            item = event.get("item") or {}
                            if event.get("type") in {
                                "item.started",
                                "item.completed",
                            } and isinstance(item, dict):
                                kind = item.get("type")
                                if kind not in {"agent_message", "reasoning", "todo_list", "error"}:
                                    raise HTTPException(
                                        502, "本地桥接仅支持文本，本次客户端尝试调用工具，已停止"
                                    )
                                if (
                                    event.get("type") == "item.completed"
                                    and kind == "agent_message"
                                    and item.get("phase") != "commentary"
                                    and isinstance(item.get("text"), str)
                                ):
                                    answer = item["text"]
                            if event.get("type") == "turn.completed":
                                completed = True
                                raw = event.get("usage") or {}
                                if isinstance(raw, dict):
                                    usage = {
                                        key: value
                                        for key, value in raw.items()
                                        if key
                                        in {"input_tokens", "cached_input_tokens", "output_tokens"}
                                        and isinstance(value, int)
                                        and not isinstance(value, bool)
                                        and value >= 0
                                    }
                        if await process.wait() != 0 or not completed or not answer:
                            raise HTTPException(502, "Codex 未返回完整文本回答")
                        return answer, usage
                except TimeoutError:
                    raise HTTPException(504, "Codex 本地桥接调用超时") from None
                except (ValueError, BrokenPipeError, ConnectionResetError):
                    raise HTTPException(502, "Codex 本地桥接连接中断") from None
                finally:
                    if process.returncode is None:
                        process.terminate()
                        try:
                            await asyncio.wait_for(process.wait(), 3)
                        except TimeoutError:
                            process.kill()
                            await process.wait()


@router.get("/api/agents/subscription-test")
async def subscription_test_status(request: Request):
    return {"test": request.app.state.subscriptions.test_snapshot()}


@router.post("/api/agents/subscription-test", status_code=202)
async def subscription_test_start(request: Request):
    result = await request.app.state.subscriptions.start_test(request.app.state.agents)
    return {"test": result}


@router.post("/api/agents/subscription-test/cancel")
async def subscription_test_cancel(request: Request):
    result = await request.app.state.subscriptions.cancel_test(request.app.state.agents)
    return {"test": result}


@router.get("/api/gateway/sources")
async def sources(request: Request):
    registry = request.app.state.subscriptions
    codex, qoder = await asyncio.gather(registry.codex_status(), qoder_status())
    saved_qoder = registry.store.get("connection", "subscription-qoder")
    if saved_qoder and saved_qoder.get("source_kind") == "qoder_cli":
        qoder["connection_id"] = saved_qoder["id"]
    return {
        "sources": [
            {
                "id": "api",
                "name": "API 接口",
                "status": "available",
                "message": "使用已保存的 API 渠道创建访问 Token",
            },
            codex,
            {
                "id": "workbuddy",
                "name": "WorkBuddy",
                "status": "unverified",
                "message": "尚未验证可复用 WorkBuddy 桌面订阅登录；可先接入你提供的兼容 API 地址",
                "docs_url": "https://www.workbuddy.ai/docs/cli/iam",
            },
            qoder,
        ]
    }


@router.post("/api/gateway/subscriptions/codex/connect")
@router.post("/api/gateway/subscriptions/qoder/connect")
async def connect_codex(request: Request):
    registry = request.app.state.subscriptions
    source = "qoder" if "/qoder/" in request.url.path else "codex"
    info = await registry.probe(source)
    if info["status"] != "available":
        raise HTTPException(422, info["message"])
    item = {
        "id": "subscription-" + source,
        "name": ("Qoder" if source == "qoder" else "Codex") + " · 本机订阅",
        "model": QODER_MODEL if source == "qoder" else CODEX_MODEL,
        "base_url": str(request.base_url).rstrip("/") + f"/subscriptions/{source}/v1",
        "protocol": "chat_completions",
        "secret_storage": "session",
        "api_key_env": "",
        "send_temperature": False,
        "max_tokens_parameter": "max_tokens",
        "source_kind": source + "_cli",
        "transport": "cli_buffered",
        "updated_at": utc_now(),
    }
    await asyncio.to_thread(registry.store.put, "connection", item)
    registry.store.session_keys[item["id"]] = registry.nonce
    registry.cached_status = None
    return {**item, "has_api_key": True}


def internal_auth(request: Request):
    supplied = request.headers.get("authorization", "").removeprefix("Bearer ")
    if not hmac.compare_digest(supplied.encode(), request.app.state.subscriptions.nonce.encode()):
        raise HTTPException(401, "需要有效的本机桥接凭据")


@router.get("/subscriptions/codex/v1/models")
@router.get("/subscriptions/qoder/v1/models")
async def codex_models(request: Request):
    internal_auth(request)
    source = "qoder" if "/qoder/" in request.url.path else "codex"
    return {
        "object": "list",
        "data": [
            {
                "id": QODER_MODEL if source == "qoder" else CODEX_MODEL,
                "object": "model",
                "owned_by": f"local-{source}-subscription",
            }
        ],
    }


@router.post("/subscriptions/codex/v1/chat/completions")
@router.post("/subscriptions/qoder/v1/chat/completions")
async def codex_chat(request: Request):
    internal_auth(request)
    try:
        raw = await request.body()
        if len(raw) > 1024 * 1024:
            raise HTTPException(413, "文本请求超过 1 MiB")
        body = json.loads(raw)
    except (ValueError, UnicodeError):
        raise HTTPException(422, "请求不是有效 JSON") from None
    source = "qoder" if "/qoder/" in request.url.path else "codex"
    if source == "qoder" and isinstance(body, dict) and "model" not in body:
        body["model"] = QODER_MODEL
    prompt, model, streaming = chat_prompt(body)
    registry = request.app.state.subscriptions

    task = asyncio.create_task(registry.generate_text(source, prompt, model))
    registry.tasks.add(task)
    try:
        while not task.done():
            done, _ = await asyncio.wait({task}, timeout=0.25)
            if not done and await request.is_disconnected():
                raise HTTPException(499, "调用方已断开连接")
        answer, counts = await task
    finally:
        registry.tasks.discard(task)
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    identifier, created = "chatcmpl-" + uuid.uuid4().hex, int(time.time())
    usage = {}
    if "input_tokens" in counts:
        usage["prompt_tokens"] = counts["input_tokens"]
    if "output_tokens" in counts:
        usage["completion_tokens"] = counts["output_tokens"]
    if "input_tokens" in counts and "output_tokens" in counts:
        usage["total_tokens"] = counts["input_tokens"] + counts["output_tokens"]
    if "cached_input_tokens" in counts:
        usage["prompt_tokens_details"] = {"cached_tokens": counts["cached_input_tokens"]}
    if not streaming:
        return {
            "id": identifier,
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": answer},
                    "finish_reason": "stop",
                }
            ],
            "usage": usage,
        }

    async def events():
        common = {
            "id": identifier,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
        }
        for payload in (
            {
                **common,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": answer},
                        "finish_reason": None,
                    }
                ],
            },
            {**common, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {**common, "choices": [], "usage": usage},
        ):
            yield "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        events(), media_type="text/event-stream", headers={"x-tokenspeed-transport": "cli-buffered"}
    )
