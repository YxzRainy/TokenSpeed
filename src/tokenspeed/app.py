"""Local HTTP API and bundled frontend for TokenSpeed."""

import asyncio
import csv
import gzip
import io
import json
import os
import re
import time
import uuid
from collections import Counter
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import keyring.errors
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from tokenspeed import __version__
from tokenspeed.agents import AgentRegistry, utc_now
from tokenspeed.client_processes import running_clients
from tokenspeed.cloud_usage import cloud_estimates
from tokenspeed.codex_conversations import CodexConversationMonitor
from tokenspeed.codex_trace import CodexTraceCorrelator
from tokenspeed.conversations import ConversationRegistry
from tokenspeed.cursor import CursorMonitor
from tokenspeed.demo import demo_connections
from tokenspeed.demo import router as demo_router
from tokenspeed.desktop_sources import (
    AntigravityMonitor,
    OpenCodeMonitor,
    ZCodeMonitor,
)
from tokenspeed.diagnostics import installed_clients
from tokenspeed.discovery import discover_models
from tokenspeed.file_sources import (
    ClaudeMonitor,
    DeepSeekMonitor,
    LMStudioMonitor,
)
from tokenspeed.gateway import GatewayRegistry
from tokenspeed.gateway import router as gateway_router
from tokenspeed.guidellm_integration import guidellm_status
from tokenspeed.kimi import KimiMonitor
from tokenspeed.local_sources import LOCAL_SOURCES, REQUEST_AGENTS, ScanHealth
from tokenspeed.minimax import MiniMaxMonitor
from tokenspeed.models import (
    PRESETS,
    ConnectionInput,
    ModelDiscoveryInput,
    ObservationInput,
    RunInput,
)
from tokenspeed.proxy import router as proxy_router
from tokenspeed.proxy import target_url
from tokenspeed.qoder import QoderMonitor
from tokenspeed.runner import RunManager
from tokenspeed.setup_guides import build_setup
from tokenspeed.storage import EventBus, Store, default_data_dir
from tokenspeed.subscriptions import SubscriptionRegistry, is_subscription
from tokenspeed.subscriptions import router as subscription_router
from tokenspeed.telemetry import TelemetrySchemaDiagnostics, decode_otlp, normalize_otlp
from tokenspeed.workbuddy import WorkBuddyMonitor

ROOT = Path(__file__).resolve().parents[2]
PROCESS_POLL_SECONDS = 2.0


class _EventStreamResponse(StreamingResponse):
    """Release the reserved slot even if sending the headers or first event is cancelled."""

    def __init__(self, content, release: Callable[[], None]):
        super().__init__(
            content, media_type="text/event-stream", headers={"X-Accel-Buffering": "no"}
        )
        self._release = release

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._release()


def create_app(
    data_dir: Path | None = None,
    *,
    local_port: int | None = None,
    workbuddy_home: Path | None = None,
    codex_home: Path | None = None,
    qoder_home: Path | None = None,
    cursor_home: Path | None = None,
    opencode_home: Path | None = None,
    zcode_home: Path | None = None,
    kimi_home: Path | None = None,
    minimax_home: Path | None = None,
    claude_home: Path | None = None,
    lmstudio_home: Path | None = None,
    deepseek_home: Path | None = None,
    antigravity_home: Path | None = None,
    client_probe: Callable[[], set[str] | None] = running_clients,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        store = Store(data_dir or default_data_dir(), local_port=local_port)
        bus = EventBus()
        app.state.store = store
        app.state.bus = bus
        app.state.agents = AgentRegistry(store)
        app.state.gateway = GatewayRegistry(store, bus)
        app.state.subscriptions = SubscriptionRegistry(store)
        app.state.runs = RunManager(store, bus, app.state.subscriptions)
        app.state.telemetry_schema = TelemetrySchemaDiagnostics()
        app.state.codex_traces = CodexTraceCorrelator()
        app.state.codex_conversations = CodexConversationMonitor(
            home=codex_home, enabled=data_dir is None or codex_home is not None
        )
        app.state.observer_tasks = set()
        app.state.local_status = {}
        app.state.scan_health = {name: ScanHealth() for name in LOCAL_SOURCES}
        monitors = {"codex": app.state.codex_conversations}
        for name, factory, home in (
            ("workbuddy", WorkBuddyMonitor, workbuddy_home),
            ("qoder", QoderMonitor, qoder_home),
            ("cursor", CursorMonitor, cursor_home),
            ("opencode", OpenCodeMonitor, opencode_home),
            ("zcode", ZCodeMonitor, zcode_home),
            ("kimi", KimiMonitor, kimi_home),
            ("minimax", MiniMaxMonitor, minimax_home),
            ("claude", ClaudeMonitor, claude_home),
            ("deepseek", DeepSeekMonitor, deepseek_home),
            ("lmstudio", LMStudioMonitor, lmstudio_home),
            ("antigravity", AntigravityMonitor, antigravity_home),
        ):
            monitors[name] = factory(home=home, enabled=data_dir is None or home is not None)
            setattr(app.state, name, monitors[name])
        enabled = {name for name, reader in monitors.items() if getattr(reader, "enabled", True)}
        local_stop = asyncio.Event()
        wake_probe = asyncio.Event()
        gates = {name: asyncio.Event() for name in enabled}
        app.state.running = set()

        def update_running(running: set[str] | None):
            if running == app.state.running:
                return
            app.state.running = running
            for name, gate in gates.items():
                if running and name in running:
                    gate.set()
                else:
                    gate.clear()
                    # Preserve the last record for diagnostics, but require a
                    # successful new scan before restoring a green indicator.
                    app.state.scan_health[name].available = False
            bus.publish({"type": "agent.updated"})

        def observation_changed():
            update_running(set())
            wake_probe.set()

        app.state.observation_changed = observation_changed

        async def probe_clients():
            if enabled and app.state.agents.observing:
                result = await asyncio.to_thread(client_probe)
                if app.state.agents.observing:
                    update_running(None if result is None else enabled.intersection(result))

        async def watch_processes():
            while not local_stop.is_set():
                try:
                    await asyncio.wait_for(wake_probe.wait(), timeout=PROCESS_POLL_SECONDS)
                except TimeoutError:
                    pass
                wake_probe.clear()
                if not local_stop.is_set():
                    await probe_clients()

        def ingest_local_events(name: str, events: list[dict], manual=False) -> bool | None:
            with store.lock:
                if (
                    not app.state.agents.observing
                    or (not manual and not gates[name].is_set())
                    or local_stop.is_set()
                ):
                    return None
                if name != "codex":
                    app.state.agents.ingest(events)
                changed = app.state.conversations.ingest(events)
                return name != "codex" or bool(changed)

        def record_scan(name, monitor, events, status):
            health = app.state.scan_health[name]
            previous = app.state.local_status.get(name, {})
            available = health.available
            app.state.local_status[name] = status
            health.completed(
                events,
                available=getattr(monitor, "source_available", True),
            )
            return available != health.available or any(
                previous.get(key) != status.get(key) for key in ("status", "active_sessions")
            )

        # Some command-line clients run under a generic Node executable.
        # A user may explicitly read a closed client's history once without
        # enabling continuous scans or inspecting process arguments.
        importing = set()

        async def import_history(name):
            if name not in enabled or name == "codex":
                raise HTTPException(422, "该来源不可手动读取。")
            if not app.state.agents.observing or gates[name].is_set() or name in importing:
                raise HTTPException(409, "已暂停、正在监听或正在读取该来源。")
            importing.add(name)
            try:
                monitor = monitors[name]
                events = []
                # Keep manual imports bounded even across rotated logs.
                for _ in range(12 if name == "workbuddy" else 1):
                    if not app.state.agents.observing or gates[name].is_set():
                        break
                    events.extend(await asyncio.to_thread(monitor.scan))
                    if name == "workbuddy" and not getattr(monitor, "backfilling", False):
                        break
                if name == "workbuddy":
                    events = list({event["id"]: event for event in events}.values())
                for offset in range(0, len(events), 256):
                    if (
                        await asyncio.to_thread(
                            ingest_local_events, name, events[offset : offset + 256], True
                        )
                        is None
                    ):
                        raise HTTPException(409, "已暂停读取。")
                status = await asyncio.to_thread(monitor.snapshot, observing=True)
                if not gates[name].is_set() and app.state.agents.observing:
                    record_scan(name, monitor, events, status)
                    app.state.scan_health[name].available = False
                bus.publish({"type": "agent.updated"})
                return {
                    "status": status["status"],
                    "message": status["message"],
                    "records": len(events),
                }
            finally:
                importing.discard(name)

        app.state.import_history = import_history

        async def watch_local_client(name: str):
            await history_ready.wait()
            monitor = monitors[name]
            gate = gates[name]
            health = app.state.scan_health[name]
            pending: list[dict] = []
            scans = 0
            while not local_stop.is_set():
                await gate.wait()
                if local_stop.is_set():
                    break
                delay = 2.0
                try:
                    if not pending:
                        pending = await asyncio.to_thread(monitor.scan)
                    # Keep an uncommitted batch when paused during a scan.
                    if not gate.is_set() or local_stop.is_set():
                        continue
                    # Release the shared store between batches. A single desktop
                    # database can replay thousands of calls after a restart.
                    changed = False
                    for offset in range(0, len(pending), 256):
                        result = await asyncio.to_thread(
                            ingest_local_events, name, pending[offset : offset + 256]
                        )
                        if result is None:
                            pending = pending[offset:]
                            break
                        changed |= result
                    if not gate.is_set() or local_stop.is_set():
                        continue
                    status = await asyncio.to_thread(monitor.snapshot, observing=True)
                    if not gate.is_set():
                        continue
                    if record_scan(name, monitor, pending, status) or changed:
                        bus.publish({"type": "agent.updated"})
                    pending = []
                    scans += 1
                    if name == "codex":
                        delay = 0.05 if scans < 32 else 0.2 if monitor.backfilling else 0.5
                    elif name == "workbuddy" and getattr(monitor, "backfilling", False):
                        delay = 0.2
                except Exception:
                    # Never surface raw log lines or filesystem errors to clients.
                    health.available = False
                    app.state.local_status[name] = {
                        "status": "unavailable",
                        "message": "本地记录暂不可读，正在等待重试。",
                    }
                    bus.publish({"type": "agent.updated"})
                try:
                    await asyncio.wait_for(local_stop.wait(), timeout=delay)
                except TimeoutError:
                    pass

        history_ready = asyncio.Event()

        def warm_overview():
            # Build all indices before starting the writers. No reader can see
            # an empty or half-built history while SQLite is being decoded.
            registry = ConversationRegistry(store)
            # A large rollout can take many scans to reach an already known start.
            if app.state.codex_conversations.enabled:
                app.state.codex_conversations.settings.restore(registry.boundaries.values())
            app.state.agents.overview()
            registry.dashboard_snapshot(compact=True)
            registry.sessions()
            return registry

        async def load_history():
            while not local_stop.is_set():
                try:
                    app.state.conversations = await asyncio.to_thread(warm_overview)
                except Exception:
                    app.state.history_error = True
                    try:
                        await asyncio.wait_for(local_stop.wait(), timeout=5)
                    except TimeoutError:
                        continue
                    break
                app.state.history_error = False
                history_ready.set()
                bus.publish({"type": "agent.updated"})
                return
            history_ready.set()

        app.state.history_error = False
        app.state.history_ready = history_ready
        if data_dir is not None:
            # Embedded users can access app.state.conversations on entry.
            app.state.conversations = await asyncio.to_thread(warm_overview)
            history_ready.set()
        local_tasks = [
            *([] if history_ready.is_set() else [asyncio.create_task(load_history())]),
            asyncio.create_task(watch_processes()),
            *(asyncio.create_task(watch_local_client(name)) for name in enabled),
        ]
        wake_probe.set()
        if origin := os.environ.get("TOKENSPEED_DEMO_ORIGIN"):
            for connection in demo_connections(origin):
                store.put("connection", connection)
        for run in store.list("run"):
            if run["status"] == "running":
                run["status"] = "interrupted"
                run["error"] = "上次服务退出时测试尚未完成，已保留已完成样本。"
                store.put("run", run)
        try:
            yield
        finally:
            local_stop.set()
            wake_probe.set()
            for gate in gates.values():
                gate.set()
            await asyncio.gather(*local_tasks)
            await app.state.runs.close()
            await app.state.subscriptions.close()
            if app.state.observer_tasks:
                await asyncio.gather(*list(app.state.observer_tasks), return_exceptions=True)
            store.close()

    app = FastAPI(title="TokenSpeed", version=__version__, lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        # Pydantic includes the rejected input (sometimes the whole request) by
        # default. Keep field-level feedback without echoing keys or prompts.
        return JSONResponse(
            status_code=422,
            content={
                "detail": [
                    {key: error[key] for key in ("loc", "type", "msg") if key in error}
                    for error in exc.errors()
                ]
            },
        )

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        host = request.url.hostname
        if host not in {"127.0.0.1", "localhost", "::1", "testserver"}:
            return JSONResponse({"detail": "仅允许本机访问"}, status_code=403)
        origin = request.headers.get("origin")
        if origin and request.method not in {"GET", "HEAD", "OPTIONS"}:
            parsed = urlsplit(origin)
            if parsed.scheme not in {"http", "https"} or parsed.hostname not in {
                "127.0.0.1",
                "localhost",
                "::1",
                "testserver",
            }:
                return JSONResponse({"detail": "拒绝跨站请求"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith(("/api", "/otel")):
            response.headers["Cache-Control"] = "no-store"
        elif response.headers.get("content-type", "").startswith("text/html"):
            # The entry HTML points to the currently deployed, hashed Vite assets.
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response

    async def find_connection(item_id: str) -> dict:
        connection = await asyncio.to_thread(app.state.store.get, "connection", item_id)
        if not connection:
            raise HTTPException(404, "渠道不存在")
        return connection

    def prevent_active_edit(item_id: str):
        for run in app.state.runs.active.values():
            if run["status"] == "running" and any(
                c["id"] == item_id for c in run["connection_snapshots"]
            ):
                raise HTTPException(409, "该渠道正在测试，请完成或停止测试后再编辑")

    @app.get("/api/health")
    async def health():
        return {
            "status": "ok",
            "version": __version__,
            "guidellm": await asyncio.to_thread(guidellm_status),
            "observing": app.state.agents.observing,
        }

    @app.get("/api/presets")
    async def presets():
        return PRESETS

    @app.get("/api/connections")
    async def connections():
        def snapshot():
            return [
                app.state.store.public_connection(c) for c in app.state.store.list("connection")
            ]

        return await asyncio.to_thread(snapshot)

    def save_connection(body: ConnectionInput, item_id: str | None = None):
        item = body.model_dump(exclude={"api_key", "clear_api_key"})
        item["id"] = item_id or uuid.uuid4().hex
        item["updated_at"] = utc_now()
        try:
            with app.state.store.lock:
                app.state.store.set_credential(item, body.api_key, body.clear_api_key)
                app.state.store.put("connection", item)
        except keyring.errors.KeyringError:
            raise HTTPException(422, "系统钥匙串不可用，请改为仅当前会话保存密钥") from None
        return app.state.store.public_connection(item)

    @app.post("/api/connections", status_code=201)
    async def add_connection(body: ConnectionInput):
        return await asyncio.to_thread(save_connection, body)

    @app.post("/api/models/discover")
    async def model_discovery(body: ModelDiscoveryInput):
        saved = await find_connection(body.connection_id) if body.connection_id else None
        key = body.api_key or None
        if not key and body.api_key_env:
            key = os.environ.get(body.api_key_env)
            if not key:
                raise HTTPException(422, "密钥环境变量在 TokenSpeed 进程中不可用")
        if not key and saved:
            if body.base_url != saved["base_url"] or body.protocol != saved["protocol"]:
                raise HTTPException(422, "地址或协议变更后，请重新填写密钥再获取模型")
            key = await asyncio.to_thread(app.state.store.credential, saved)
        return await discover_models(body.model_dump(), key)

    @app.put("/api/connections/{item_id}")
    async def edit_connection(item_id: str, body: ConnectionInput):
        previous = await find_connection(item_id)
        if is_subscription(previous):
            raise HTTPException(
                422, "订阅桥接渠道由网关管理；如需更新，请在网关中重新连接本机客户端"
            )
        prevent_active_edit(item_id)
        return await asyncio.to_thread(save_connection, body, item_id)

    @app.delete("/api/connections/{item_id}", status_code=204)
    async def delete_connection(item_id: str):
        connection = await find_connection(item_id)
        prevent_active_edit(item_id)
        try:
            await asyncio.to_thread(app.state.store.set_credential, connection, None, True)
        except keyring.errors.KeyringError:
            raise HTTPException(422, "无法移除钥匙串中的密钥，请检查系统钥匙串后重试") from None
        await asyncio.to_thread(app.state.store.delete, "connection", item_id)
        return Response(status_code=204)

    @app.post("/api/connections/{item_id}/check")
    async def check_connection(item_id: str):
        connection = await find_connection(item_id)
        if is_subscription(connection):
            return await app.state.subscriptions.check(connection)
        key = await asyncio.to_thread(app.state.store.credential, connection)
        headers = (
            {"anthropic-version": "2023-06-01"} if connection["protocol"] == "anthropic" else {}
        )
        if key:
            headers.update(
                {"x-api-key": key}
                if connection["protocol"] == "anthropic"
                else {"Authorization": f"Bearer {key}"}
            )
        started = time.monotonic_ns()
        try:
            async with httpx.AsyncClient(
                timeout=10,
                verify=True,
                follow_redirects=False,
                trust_env=urlsplit(connection["base_url"]).hostname
                not in {"127.0.0.1", "localhost", "::1"},
            ) as client:
                response = await client.get(
                    target_url(connection["base_url"], "v1/models"), headers=headers
                )
            ok = 200 <= response.status_code < 300
            return {
                "ok": ok,
                "status_code": response.status_code,
                "latency_ms": round((time.monotonic_ns() - started) / 1e6, 2),
                "message": "连接正常（只检查模型列表，未生成内容）"
                if ok
                else f"模型列表返回 HTTP {response.status_code}；部分渠道不提供此接口，可直接测速验证。",
                "capabilities": {"models_endpoint": ok, "generation_verified": False},
            }
        except httpx.HTTPError:
            return {
                "ok": False,
                "message": "连接失败，请检查地址、密钥与网络",
                "capabilities": {"generation_verified": False},
            }

    @app.post("/api/demo")
    async def add_demo(request: Request):
        origin = str(request.base_url).rstrip("/")
        result = []
        for item in demo_connections(origin):
            item["updated_at"] = utc_now()
            await asyncio.to_thread(app.state.store.put, "connection", item)
            result.append(await asyncio.to_thread(app.state.store.public_connection, item))
        return {
            "connections": result,
            "message": "已添加本机模拟接口，数据不代表真实模型性能，不调用外部 API。",
        }

    @app.get("/api/runs")
    async def list_runs():
        return await asyncio.to_thread(app.state.store.list, "run")

    @app.post("/api/runs", status_code=201)
    async def start_run(body: RunInput):
        if len(app.state.runs.tasks) >= 4:
            raise HTTPException(409, "已有 4 组测试运行中，请等待完成")
        selected = []
        requested = (
            [(target.connection_id, target.model) for target in body.targets]
            if body.targets
            else [(item_id, None) for item_id in body.connection_ids]
        )
        for item_id, model in requested:
            connection = await find_connection(item_id)
            if is_subscription(connection):
                if body.engine != "native":
                    raise HTTPException(422, "本机订阅仅支持标准测速，请取消 GuideLLM 压测")
                if model is not None and model != connection["model"]:
                    raise HTTPException(422, "本机订阅仅支持该渠道的默认模型")
                if "repetitions" not in body.model_fields_set:
                    body.repetitions = 1
            snapshot = await asyncio.to_thread(app.state.store.public_connection, connection)
            if model is not None:
                snapshot["model"] = model
            selected.append(snapshot)
        prompt = (
            body.prompt
            if body.prompt is not None
            else next(p["prompt"] for p in PRESETS if p["id"] == body.preset)
        )
        if not prompt.strip():
            raise HTTPException(422, "请输入自定义提示词")
        if body.engine == "guidellm":
            if not (await asyncio.to_thread(guidellm_status))["installed"]:
                raise HTTPException(
                    503, "高级引擎尚未安装。请运行 ./scripts/install-guidellm.sh 后重试。"
                )
            if any(c["protocol"] == "anthropic" for c in selected):
                raise HTTPException(422, "GuideLLM 仅支持 OpenAI 格式；Anthropic 请使用标准测速")
        return await app.state.runs.start(body.model_dump(), selected, prompt)

    @app.get("/api/runs/{run_id}")
    async def get_run(run_id: str):
        run = await asyncio.to_thread(app.state.store.get, "run", run_id)
        if not run:
            raise HTTPException(404, "测试记录不存在")
        return run

    @app.post("/api/runs/{run_id}/cancel")
    async def cancel_run(run_id: str):
        run = await app.state.runs.cancel(run_id)
        if not run:
            raise HTTPException(404, "测试记录不存在")
        return run

    @app.get("/api/runs/{run_id}/export")
    async def export_run(run_id: str, format: str = "json"):
        run = await get_run(run_id)
        if format == "json":
            return Response(
                json.dumps(run, ensure_ascii=False, indent=2),
                media_type="application/json",
                headers={
                    "Content-Disposition": f'attachment; filename="tokenspeed-{run_id[:8]}.json"'
                },
            )
        if format != "csv":
            raise HTTPException(422, "仅支持 JSON 或 CSV")
        if run["engine"] == "guidellm":
            raise HTTPException(422, "高级引擎保留原生指标，请导出 JSON 查看完整报告")
        output = io.StringIO()
        fields = [
            "connection_name",
            "model",
            "protocol",
            "status",
            "duration_ms",
            "ttft_ms",
            "first_text_ms",
            "input_tokens",
            "output_tokens",
            "reasoning_tokens",
            "avg_tps",
            "token_source",
            "timing_source",
            "text_chars",
            "error",
            "started_at",
        ]
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for result in run["results"]:
            sanitized = {
                k: (
                    "'" + v
                    if isinstance(v, str) and v.startswith(("=", "+", "-", "@", "\t", "\r"))
                    else v
                )
                for k, v in result.items()
            }
            writer.writerow(sanitized)
        return Response(
            "\ufeff" + output.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="tokenspeed-{run_id[:8]}.csv"'},
        )

    # HTTP/1 tabs share a small connection pool. Keep two slots free for page
    # loads and API calls, and one stream available to a visibility-aware tab
    # even when older versions stay open in the background.
    event_streams: Counter[tuple[str, str]] = Counter()

    @app.get("/api/events")
    async def events(request: Request, foreground: bool = False):
        browser = (request.headers.get("host", ""), request.headers.get("user-agent", ""))
        limit = 4 if foreground else 3
        if request.scope["http_version"].startswith("1.") and event_streams[browser] >= limit:
            # 204 stops EventSource from immediately reconnecting. The dashboard
            # can keep polling and try to subscribe again later.
            return Response(status_code=204)
        queue: asyncio.Queue = asyncio.Queue(maxsize=128)
        event_streams[browser] += 1
        app.state.bus.subscribers.add(queue)

        async def stream():
            yield 'data: {"type":"connected"}\n\n'
            while not await request.is_disconnected():
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=15)
                    yield "data: " + json.dumps(item, ensure_ascii=False) + "\n\n"
                except TimeoutError:
                    yield ": heartbeat\n\n"

        def release():
            app.state.bus.subscribers.discard(queue)
            event_streams[browser] -= 1
            if not event_streams[browser]:
                del event_streams[browser]

        return _EventStreamResponse(stream(), release)

    async def wait_for_history():
        if not app.state.history_ready.is_set():
            try:
                await asyncio.wait_for(app.state.history_ready.wait(), timeout=30)
            except TimeoutError:
                raise HTTPException(503, "本机历史暂未就绪，请稍后重试。") from None

    @app.get("/api/agents")
    async def agents(compact: bool = False, progress: bool = False):
        if progress and not app.state.history_ready.is_set():
            return JSONResponse(
                {
                    "loading_history": True,
                    "history_error": app.state.history_error,
                    "observing": app.state.agents.observing,
                    "sessions": [],
                    "diagnostics": {"codex_conversations": local_client_status("codex")},
                    **{name: local_client_status(name) for name in REQUEST_AGENTS},
                },
                status_code=202,
            )
        await wait_for_history()
        registry = app.state.agents
        snapshot = await asyncio.to_thread(registry.overview if compact else registry.snapshot)
        if not compact:
            snapshot["diagnostics"]["clients"] = await asyncio.to_thread(installed_clients)
        snapshot["diagnostics"]["telemetry_schema"] = app.state.telemetry_schema.snapshot()
        snapshot["diagnostics"]["native_trace"] = app.state.codex_traces.diagnostics()
        for name in REQUEST_AGENTS:
            snapshot[name] = local_client_status(name)
        snapshot.update(
            await asyncio.to_thread(app.state.conversations.dashboard_snapshot, compact=compact)
        )
        snapshot["cloud_estimates"] = await asyncio.to_thread(
            cloud_estimates, app.state.store.path.parent
        )
        snapshot["codex_model_catalog"] = []
        local_sessions = await asyncio.to_thread(app.state.conversations.sessions)
        if snapshot["observing"] and "codex" in (app.state.running or ()):
            snapshot["codex_session_titles"] = await asyncio.to_thread(
                app.state.codex_conversations.session_titles,
                {session["id"] for session in local_sessions if session["agent"] == "codex"},
            )
            snapshot["chatgpt_today"] = await asyncio.to_thread(
                app.state.codex_conversations.chatgpt_activity,
                date.fromisoformat(snapshot["codex_today"]["date"]),
            )
            snapshot["codex_model_catalog"] = await asyncio.to_thread(
                app.state.codex_conversations.model_catalog
            )
        sessions = {session["id"]: session for session in snapshot["sessions"]}
        for session in local_sessions:
            if session["id"] not in sessions:
                sessions[session["id"]] = session
            else:
                existing = sessions[session["id"]]
                existing["turn_count"] = session["turn_count"]
                existing["last_seen"] = max(existing.get("last_seen") or "", session["last_seen"])
                # Telemetry may still name an earlier model in the same chat.
                if session["agent"] == existing["agent"] == "codex" and session.get("model"):
                    existing["model"] = session["model"]
        for activity in snapshot["workbuddy"].get("active_sessions", []):
            sid = activity["session_id"]
            if sid not in sessions:
                sessions[sid] = {
                    "id": sid,
                    "agent": "workbuddy",
                    "source": "workbuddy_local",
                    "calls": [],
                    "tools": [],
                    "turns": [],
                    "request_count": 0,
                    "turn_count": 0,
                    "capabilities": ["客户端运行状态"],
                    "started_at": activity["last_seen"],
                    "last_seen": activity["last_seen"],
                }
            else:
                sessions[sid]["last_seen"] = max(
                    sessions[sid].get("last_seen") or "", activity["last_seen"]
                )
        for conversation in snapshot["conversations"]:
            session_id = conversation["session_id"]
            if session_id not in sessions:
                sessions[session_id] = {
                    "id": session_id,
                    "agent": conversation["agent"],
                    "source": conversation["source"],
                    "capabilities": ["对话用量"],
                    "calls": [],
                    "tools": [],
                    "turns": [],
                    "request_count": 0,
                    "started_at": conversation["started_at"],
                    "last_seen": conversation["last_seen"],
                    "model": " / ".join(conversation["models"]),
                }
            if conversation["last_seen"] > (sessions[session_id].get("last_seen") or ""):
                sessions[session_id]["last_seen"] = conversation["last_seen"]
        snapshot["sessions"] = list(sessions.values())
        snapshot["diagnostics"]["codex_conversations"] = local_client_status("codex")
        # This snapshot already consists of JSON primitives. Large histories
        # otherwise traverse every response twice on the event loop.
        return await asyncio.to_thread(JSONResponse, snapshot)

    def local_client_status(name: str):
        # Status requests only read the last worker snapshot. A page refresh
        # neither starts a scan nor reopens a closed client's files.
        observing = app.state.agents.observing
        running = None if app.state.running is None else name in app.state.running
        status = dict(app.state.local_status.get(name, {}))
        if not observing:
            status.update(status="paused", message="已暂停所有本机客户端的采集。")
        elif running is None:
            status.update(status="unknown", message="无法确认客户端进程，已停止采集。")
        elif not running:
            status.update(status="stopped", message="未检测到运行中的客户端，启动后会自动采集。")
        elif not status:
            status.update(status="waiting", message="已检测到客户端，正在检查本机记录。")
        status["running"] = running if observing else None
        health = app.state.scan_health[name]
        health.annotate(name, status, observing and bool(running))
        if status["status"] == "watching" and not status["listening"]:
            status.update(status="waiting", message="客户端正在运行，等待确认本机记录。")
        if name == "workbuddy" and not status["listening"]:
            status["active_sessions"] = []
        return status

    @app.get("/api/agents/session")
    async def session_details(session_id: str):
        if not 1 <= len(session_id) <= 200:
            raise HTTPException(422, "会话查询参数无效")
        snapshot = await asyncio.to_thread(app.state.agents.snapshot, session_id=session_id)
        if not snapshot["sessions"]:
            raise HTTPException(404, "未找到该会话")
        return await asyncio.to_thread(JSONResponse, snapshot["sessions"][0])

    @app.get("/api/agents/conversations")
    async def conversations(
        agent: str,
        session_id: str | None = None,
        limit: int = 50,
        before: str | None = None,
        model: str | None = None,
        compact: bool = False,
        turn_id: str | None = None,
    ):
        if turn_id is not None and (not session_id or not 1 <= len(turn_id) <= 200):
            raise HTTPException(422, "回合查询参数无效")
        if agent not in LOCAL_SOURCES:
            raise HTTPException(422, "平台无效")
        if not 1 <= limit <= 200 or session_id is not None and not 1 <= len(session_id) <= 200:
            raise HTTPException(422, "会话查询参数无效")
        if model is not None and (agent != "codex" or not 1 <= len(model) <= 200):
            raise HTTPException(422, "模型查询参数无效")
        if session_id is None and model is None and agent != "minimax":
            raise HTTPException(422, "会话查询参数无效")
        await wait_for_history()
        items = await asyncio.to_thread(
            app.state.conversations.snapshot,
            agent=agent,
            session_id=session_id,
            limit=limit + 1,
            before=before,
            model=model,
            compact=compact,
            turn_id=turn_id,
        )
        return await asyncio.to_thread(
            JSONResponse,
            {
                "conversations": items[:limit],
                "next_cursor": items[limit - 1]["id"] if len(items) > limit else None,
            },
        )

    @app.post("/api/agents/observation")
    async def observe(body: ObservationInput):
        if app.state.agents.observing != body.enabled:
            app.state.codex_traces.clear()
            app.state.agents.observing = body.enabled
            app.state.observation_changed()
        app.state.bus.publish({"type": "agent.updated"})
        return {"observing": body.enabled}

    @app.get("/api/agents/diagnostics")
    async def diagnostics():
        return {
            **app.state.agents.diagnostics(),
            "clients": await asyncio.to_thread(installed_clients),
            "telemetry_schema": app.state.telemetry_schema.snapshot(),
            "native_trace": app.state.codex_traces.diagnostics(),
            **{name: local_client_status(name) for name in REQUEST_AGENTS},
            "codex_conversations": local_client_status("codex"),
        }

    @app.get("/api/agents/setup")
    async def setup(
        request: Request,
        agent: str = "codex",
        connection_id: str | None = None,
        surface: str = "cli",
        auth_mode: str = "api",
    ):
        if (
            agent not in {"codex", "claude"}
            or surface not in {"cli", "desktop"}
            or auth_mode not in {"api", "subscription"}
        ):
            raise HTTPException(422, "接入选项无效")
        connection = await find_connection(connection_id) if connection_id else None
        return build_setup(agent, connection, str(request.base_url).rstrip("/"), surface, auth_mode)

    @app.post("/api/agents/{agent}/history")
    async def read_local_history(agent: str):
        await wait_for_history()
        return await app.state.import_history(agent)

    @app.post("/otel/v1/{signal}")
    async def otlp(signal: str, request: Request):
        if signal not in {"logs", "traces"}:
            raise HTTPException(404, "仅接收 OTLP logs 与 traces")
        body = await request.body()
        if len(body) > 4 * 1024 * 1024:
            raise HTTPException(413, "遥测数据超过 4 MiB")
        content_type = request.headers.get("content-type", "application/json")
        content_encoding = request.headers.get("content-encoding")

        def parse():
            raw = body
            if content_encoding == "gzip":
                # Bound decompression and do CPU parsing away from the stream loop.
                with gzip.GzipFile(fileobj=io.BytesIO(raw)) as compressed:
                    raw = compressed.read(4 * 1024 * 1024 + 1)
                if len(raw) > 4 * 1024 * 1024:
                    raise HTTPException(413, "解压后的遥测数据过大")
            payload = decode_otlp(raw, content_type, signal)
            if app.state.agents.observing:
                app.state.telemetry_schema.observe(payload, signal)
                trace_calls = app.state.codex_traces.observe(payload, signal)
            else:
                trace_calls = []
            return normalize_otlp(payload, signal), trace_calls

        try:
            normalized, trace_calls = await asyncio.to_thread(parse)
        except (ValueError, TypeError, OSError) as exc:
            raise HTTPException(400, "遥测数据格式无效") from exc
        await asyncio.to_thread(app.state.agents.ingest, normalized)
        await asyncio.to_thread(app.state.agents.ingest_trace_calls, trace_calls)
        app.state.bus.publish({"type": "agent.updated"})
        if "protobuf" in request.headers.get("content-type", ""):
            return Response(b"", media_type="application/x-protobuf")
        return {}

    app.include_router(proxy_router)
    app.include_router(gateway_router)
    app.include_router(subscription_router)
    app.include_router(demo_router)

    @app.get("/api/agents/{agent}")
    async def agent_status(agent: str):
        if agent not in LOCAL_SOURCES:
            raise HTTPException(404, "未知客户端")
        return local_client_status(agent)

    dist = ROOT / "frontend" / "dist"
    if (dist / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

    @app.get("/{path:path}")
    async def frontend(path: str):
        if re.match(r"^(api|otel|proxy|mock)(/|$)", path):
            raise HTTPException(404, "接口不存在")
        if (dist / "index.html").exists():
            candidate = (dist / path).resolve()
            if candidate.is_relative_to(dist.resolve()) and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(dist / "index.html")
        return HTMLResponse(
            "<html lang='zh-CN'><title>TokenSpeed</title><body style='background:#111510;color:#d7fda6;font-family:system-ui;padding:60px'><h1>TokenSpeed</h1><p>后端已启动。请在项目中运行 <code>./start.sh</code> 构建并打开网页。</p><a href='/docs' style='color:inherit'>查看 API</a></body></html>"
        )

    return app
