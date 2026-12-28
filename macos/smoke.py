"""Test the shipped service in an empty home with no developer tools on PATH."""

import errno
import json
import re
import selectors
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

bundle = Path(sys.argv[1]).resolve()
helper = bundle / "Contents/MacOS/TokenSpeedService"
opener = build_opener(ProxyHandler({}))


def check(home, occupied):
    env = {"HOME": home, "LANG": "en_US.UTF-8", "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
    proc = subprocess.Popen(
        [helper], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, cwd=home
    )
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            assert selector.select(timeout=60), "No startup response"
            ready = proc.stdout.readline().decode()
        assert ready.startswith("READY "), ready
        port = int(ready.split()[1])
        if occupied:
            assert port != 8765
        origin = f"http://127.0.0.1:{port}"

        def request(path, payload=None):
            data = None if payload is None else json.dumps(payload).encode()
            req = Request(origin + path, data=data, headers={"Content-Type": "application/json"})
            with opener.open(req, timeout=15) as reply:
                return reply.read()

        assert json.loads(request("/api/health"))["status"] == "ok"
        assets = re.findall(r'(?:src|href)="(/assets/[^"]+)"', request("/").decode())
        assert assets and all(request(path) for path in assets)
        for _ in range(300):
            agents = json.loads(request("/api/agents?compact=true&progress=true"))
            if not agents.get("loading_history"):
                break
            time.sleep(0.1)
        assert not agents.get("loading_history") and not agents.get("history_error")
        assert not agents["diagnostics"]["codex_conversations"].get("installed")
        # An existing client can legitimately POST fresh OTLP events to the default port.
        # The random-port run below must be empty, including telemetry.
        assert all(port == 8765 and s["source"] == "otel" for s in agents["sessions"])
        assert (Path(home) / "Library/Application Support/TokenSpeed/tokenspeed.sqlite3").is_file()
        channels = json.loads(request("/api/demo", {}))["connections"]
        assert len(channels) == 3 and all(
            c["is_demo"] and c["base_url"] == origin + "/mock/v1" for c in channels
        )
        run = json.loads(
            request(
                "/api/runs",
                {
                    "connection_ids": [c["id"] for c in channels],
                    "repetitions": 1,
                    "concurrency": 1,
                    "preset": "chinese",
                    "max_tokens": 256,
                },
            )
        )
        path = "/api/runs/" + run["id"]
        for _ in range(200):
            run = json.loads(request(path))
            if run["status"] != "running":
                break
            time.sleep(0.15)
        assert run["summary"]["success"] == 3, run["status"]
        assert json.loads(request(path + "/export?format=json"))
        assert request(path + "/export?format=csv")
        print(f"OK · localhost:{port} · assets, agents, 3 mock protocols, JSON and CSV")
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=12)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=10)
            raise
    assert proc.returncode == 0, proc.returncode
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", port)) != 0, "Server still running"


with tempfile.TemporaryDirectory() as folder:
    check(folder, False)
with socket.socket() as blocker, tempfile.TemporaryDirectory() as folder:
    blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        blocker.bind(("127.0.0.1", 8765))
        blocker.listen()
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
    check(folder, blocker.getsockname()[1] == 8765)
