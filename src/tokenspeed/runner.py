"""Manage finite runs without putting storage latency on the streaming event loop."""

import asyncio
import hashlib
import uuid
from copy import deepcopy

from tokenspeed.agents import utc_now
from tokenspeed.engine import perform_request
from tokenspeed.guidellm_integration import run_guidellm
from tokenspeed.stats import run_summary
from tokenspeed.subscriptions import SubscriptionRegistry, is_subscription


class RunManager:
    def __init__(self, store, bus, subscriptions: SubscriptionRegistry | None = None):
        self.store = store
        self.bus = bus
        self.subscriptions = subscriptions
        self.tasks: dict[str, asyncio.Task] = {}
        self.workers: dict[str, list[asyncio.Task]] = {}
        self.cancelled: set[str] = set()
        self.active: dict[str, dict] = {}
        self.write_locks: dict[str, asyncio.Lock] = {}

    async def start(self, config: dict, connections: list[dict], prompt: str) -> dict:
        run_id = uuid.uuid4().hex
        saved_config = {k: v for k, v in config.items() if k != "prompt"}
        saved_config["prompt_sha256"] = hashlib.sha256(prompt.encode()).hexdigest()
        run = {
            "id": run_id,
            "created_at": utc_now(),
            "status": "running",
            "engine": config["engine"],
            "config": saved_config,
            "connection_snapshots": connections,
            "results": [],
            "guidellm_reports": [],
        }
        run["summary"] = run_summary(run)
        await asyncio.to_thread(self.store.put, "run", deepcopy(run))
        self.active[run_id] = run
        self.write_locks[run_id] = asyncio.Lock()
        self.workers[run_id] = []
        self.tasks[run_id] = asyncio.create_task(self._execute(run_id, config, connections, prompt))
        return deepcopy(run)

    async def save(self, run: dict) -> None:
        async with self.write_locks[run["id"]]:
            run["summary"] = run_summary(run)
            snapshot = deepcopy(run)
            write = asyncio.create_task(asyncio.to_thread(self.store.put, "run", snapshot))
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError:
                # A thread cannot be cancelled. Finish this write before a later
                # terminal-state write, so an old running snapshot cannot win.
                await write
                raise
            self.bus.publish({"type": "run.updated", "run_id": run["id"], "run": snapshot})

    async def _execute(self, run_id, config, connections, prompt):
        run = self.active[run_id]

        async def emit(event):
            # Only transient events receive text_delta; saved results contain counts.
            self.bus.publish({**event, "run_id": run_id})

        try:
            if config["engine"] == "guidellm":
                for connection in connections:
                    if run_id in self.cancelled:
                        break
                    key = await asyncio.to_thread(self.store.credential, connection)
                    if run_id in self.cancelled:
                        break
                    task = asyncio.create_task(
                        run_guidellm(connection, key, {**config, "prompt": prompt}, emit)
                    )
                    self.workers[run_id].append(task)
                    report = await task
                    run["guidellm_reports"].append(report)
                    await self.save(run)
            else:
                semaphore = asyncio.Semaphore(config["concurrency"])

                async def one(connection, repeat):
                    measurement_id = uuid.uuid4().hex
                    try:
                        async with semaphore:
                            request = {**config, "prompt": prompt, "request_id": measurement_id}
                            if is_subscription(connection):
                                if self.subscriptions is None:
                                    raise RuntimeError("Subscription registry unavailable")
                                result = await self.subscriptions.measure(connection, request, emit)
                            else:
                                key = await asyncio.to_thread(self.store.credential, connection)
                                result = await perform_request(connection, key, request, emit)
                    except asyncio.CancelledError:
                        result = {
                            "id": measurement_id,
                            "connection_id": connection["id"],
                            "connection_name": connection["name"],
                            "protocol": connection["protocol"],
                            "model": connection["model"],
                            "status": "cancelled",
                            "source": "native",
                            "started_at": utc_now(),
                            "duration_ms": None,
                            "ttft_ms": None,
                            "first_text_ms": None,
                            "output_tokens": None,
                            "avg_tps": None,
                            "token_source": "missing",
                            "error": None,
                        }
                    result["repeat"] = repeat + 1
                    run["results"].append(result)
                    await self.save(run)

                # Round-robin targets keeps every channel represented early.
                tasks = [
                    asyncio.create_task(one(c, repeat))
                    for repeat in range(config["repetitions"])
                    for c in connections
                ]
                self.workers[run_id] = tasks
                if run_id in self.cancelled:
                    for task in tasks:
                        task.cancel()
                await asyncio.gather(*tasks)
            run["finished_at"] = utc_now()
            if run_id in self.cancelled:
                run["status"] = "cancelled"
            elif run["engine"] == "guidellm":
                run["status"] = (
                    "completed"
                    if all(r["status"] == "success" for r in run["guidellm_reports"])
                    else "failed"
                )
            else:
                run["status"] = (
                    "completed"
                    if any(r["status"] == "success" for r in run["results"])
                    else "failed"
                )
            await self.save(run)
        except asyncio.CancelledError:
            run["status"] = "cancelled"
            await self.save(run)
        except Exception:
            run["status"] = "failed"
            run["error"] = "执行失败，请检查接口配置及服务日志。"
            await self.save(run)
        finally:
            pending = [t for t in self.workers.get(run_id, []) if not t.done()]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            # Pending workers can append final cancellation measurements while
            # cleaning up. Persist the final complete snapshot after all stop.
            if pending:
                await self.save(run)
            self.tasks.pop(run_id, None)
            self.workers.pop(run_id, None)
            self.cancelled.discard(run_id)
            self.active.pop(run_id, None)
            self.write_locks.pop(run_id, None)

    async def cancel(self, run_id: str) -> dict | None:
        run = self.active.get(run_id)
        if run is None:
            return await asyncio.to_thread(self.store.get, "run", run_id)
        if run["status"] == "running":
            self.cancelled.add(run_id)
            for task in self.workers.get(run_id, []):
                task.cancel()
        return deepcopy(run)

    async def close(self):
        for run_id in list(self.tasks):
            await self.cancel(run_id)
        if self.tasks:
            await asyncio.gather(*list(self.tasks.values()), return_exceptions=True)
