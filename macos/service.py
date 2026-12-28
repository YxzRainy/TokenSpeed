"""Loopback-only service supervised by the native macOS window."""

import asyncio
import errno
import os
import socket
import sys
from pathlib import Path

import keyring
import uvicorn
from keyring.backends.macOS import Keyring

from tokenspeed import app as dashboard


async def serve():
    # Finder does not run the user's shell. Include standard CLI install locations.
    os.environ["PATH"] = os.pathsep.join(
        [
            os.environ.get("PATH", os.defpath),
            "/opt/homebrew/bin",
            "/usr/local/bin",
            str(Path.home() / ".local/bin"),
        ]
    )
    if getattr(sys, "frozen", False):
        dashboard.ROOT = Path(sys._MEIPASS)
    keyring.set_keyring(Keyring())
    with socket.socket() as sock:
        # Rapid relaunches should keep the same URL when only TIME_WAIT sockets remain.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", 8765))
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        config = uvicorn.Config(
            dashboard.create_app(local_port=port),
            host="127.0.0.1",
            port=port,
            http="h11",
            loop="asyncio",
            ws="none",
            access_log=False,
            log_level="error",
            timeout_graceful_shutdown=3,
        )
        server = uvicorn.Server(config)
        loop = asyncio.get_running_loop()

        # stdin is a private pipe from the launcher. EOF also covers an unexpected GUI exit.
        def parent_closed():
            if not os.read(0, 1):
                loop.remove_reader(0)
                server.should_exit = True

        loop.add_reader(0, parent_closed)
        running = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started and not running.done():
                await asyncio.sleep(0.03)
            if server.started and not server.should_exit:
                print(f"READY {port}", flush=True)
            await running
        finally:
            loop.remove_reader(0)


if __name__ == "__main__":
    asyncio.run(serve())
