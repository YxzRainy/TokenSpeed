"""The streaming loop remains live while persistence is slow or workers fail."""

import asyncio
import threading

from tokenspeed.runner import RunManager
from tokenspeed.storage import EventBus, Store

CONFIG = {"engine": "native", "concurrency": 2, "repetitions": 2}
CONNECTIONS = [{"id": "local", "name": "local", "model": "local", "protocol": "chat_completions"}]


def result(connection, config):
    return {
        "id": config["request_id"],
        "connection_id": connection["id"],
        "status": "success",
        "output_tokens": 100,
        "avg_tps": 50,
        "duration_ms": 2000,
    }


async def test_slow_persistence_keeps_event_loop_live_and_preserves_all_results(
    tmp_path, monkeypatch
):
    store = Store(tmp_path)
    manager = RunManager(store, EventBus())
    allow_requests = asyncio.Event()
    write_entered, release_write, write_finished = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    original_put = store.put

    async def perform(connection, key, config, emit):
        await allow_requests.wait()
        await asyncio.sleep(0.001)
        return result(connection, config)

    monkeypatch.setattr("tokenspeed.runner.perform_request", perform)
    run = await manager.start(CONFIG, CONNECTIONS, "private")
    task = manager.tasks[run["id"]]

    def slow_put(kind, item):
        write_entered.set()
        release_write.wait(timeout=2)
        original_put(kind, item)
        write_finished.set()

    monkeypatch.setattr(store, "put", slow_put)
    allow_requests.set()
    try:
        assert await asyncio.to_thread(write_entered.wait, 1)
        await asyncio.sleep(0.01)
        assert not write_finished.is_set(), "the database wait must not block the event loop"
    finally:
        release_write.set()
        await asyncio.wait_for(task, 3)
    stored = store.get("run", run["id"])
    assert stored["status"] == "completed"
    assert len(stored["results"]) == 2
    assert stored["summary"]["output_tokens"] == 200
    assert not manager.tasks and not manager.workers
    store.close()


async def test_unexpected_worker_failure_cancels_and_reaps_siblings(tmp_path, monkeypatch):
    store = Store(tmp_path)
    manager = RunManager(store, EventBus())
    sibling_started = asyncio.Event()
    cancelled = []
    calls = 0

    async def perform(connection, key, config, emit):
        nonlocal calls
        calls += 1
        if calls == 1:
            await sibling_started.wait()
            raise RuntimeError("private-error-canary")
        sibling_started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(config["request_id"])
            raise

    monkeypatch.setattr("tokenspeed.runner.perform_request", perform)
    run = await manager.start({**CONFIG, "repetitions": 8}, CONNECTIONS, "private-prompt-canary")
    task = manager.tasks[run["id"]]
    await asyncio.wait_for(task, 2)
    stored = store.get("run", run["id"])
    assert stored["status"] == "failed"
    assert cancelled
    assert not manager.tasks and not manager.workers
    assert "private" not in str(stored)
    store.close()
