"""Small, serialized SQLite document store and non-persistent credential access."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Any

import keyring


def default_data_dir() -> Path:
    override = os.environ.get("TOKENSPEED_DATA_DIR")
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "TokenSpeed"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "tokenspeed"


class Store:
    def __init__(self, directory: Path, *, local_port: int | None = None):
        self.local_port = local_port
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = directory / "tokenspeed.sqlite3"
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS documents "
            "(kind TEXT, id TEXT, body TEXT, PRIMARY KEY(kind, id))"
        )
        self.db.commit()
        self.path.chmod(0o600)
        self.session_keys: dict[str, str] = {}

    def _decode(self, kind: str, body: str) -> dict:
        item = json.loads(body)
        # Built-in channels live in this process. Never rewrite user URLs or saved run snapshots.
        if kind == "connection" and self.local_port:
            origin = f"http://127.0.0.1:{self.local_port}"
            if item.get("is_demo"):
                item["base_url"] = f"{origin}/mock/v1"
            elif item.get("source_kind") in {"codex_cli", "qoder_cli"}:
                source = item["source_kind"].removesuffix("_cli")
                item["base_url"] = f"{origin}/subscriptions/{source}/v1"
        return item

    def get(self, kind: str, item_id: str) -> dict | None:
        with self.lock:
            row = self.db.execute(
                "SELECT body FROM documents WHERE kind=? AND id=?", (kind, item_id)
            ).fetchone()
            return self._decode(kind, row[0]) if row else None

    def ids(self, kind: str) -> list[str]:
        with self.lock:
            return [
                row[0]
                for row in self.db.execute(
                    "SELECT id FROM documents WHERE kind=? ORDER BY rowid DESC", (kind,)
                )
            ]

    def list(self, kind: str) -> list[dict]:
        with self.lock:
            rows = self.db.execute(
                "SELECT body FROM documents WHERE kind=? ORDER BY rowid DESC", (kind,)
            ).fetchall()
        # Snapshot the rows under the SQLite lock. Decoding history can take
        # seconds on a busy machine and does not need the connection.
        return [self._decode(kind, row[0]) for row in rows]

    def put(self, kind: str, item: dict) -> None:
        self.put_many([(kind, item)])

    def put_many(self, items: list[tuple[str, dict]]) -> None:
        rows = [
            (kind, item["id"], json.dumps(item, ensure_ascii=False, allow_nan=False))
            for kind, item in items
        ]
        with self.lock, self.db:
            self.db.executemany(
                "INSERT INTO documents(kind,id,body) VALUES(?,?,?) "
                "ON CONFLICT(kind,id) DO UPDATE SET body=excluded.body",
                rows,
            )

    def delete(self, kind: str, item_id: str) -> None:
        with self.lock:
            self.db.execute("DELETE FROM documents WHERE kind=? AND id=?", (kind, item_id))
            self.db.commit()

    def credential(self, connection: dict) -> str | None:
        env_name = connection.get("api_key_env")
        if env_name and os.environ.get(env_name):
            return os.environ[env_name]
        if connection.get("secret_storage", "session") == "session":
            return self.session_keys.get(connection["id"])
        if connection.get("secret_storage") == "keychain":
            try:
                return keyring.get_password("TokenSpeed", connection["id"])
            except keyring.errors.KeyringError:
                return None
        return None

    def public_connection(self, connection: dict) -> dict:
        return {**connection, "has_api_key": bool(self.credential(connection))}

    def set_credential(self, connection: dict, value: str | None, clear: bool = False) -> None:
        """Move an existing stored key when the selected storage changes.

        Environment values are never copied into a persistent store implicitly.
        Keychain failures happen before mutating session state or configuration,
        so a failed save leaves the previous credential usable.
        """
        with self.lock:
            item_id = connection["id"]
            previous = self.get("connection", item_id) or {}
            old_mode = previous.get("secret_storage", "session")
            new_mode = connection.get("secret_storage", "session")
            stored_key = None
            if old_mode == "keychain":
                stored_key = keyring.get_password("TokenSpeed", item_id)
            else:
                stored_key = self.session_keys.get(item_id)
            replacement = value or (None if clear else stored_key)
            if new_mode == "keychain":
                if replacement:
                    keyring.set_password("TokenSpeed", item_id, replacement)
                elif stored_key and old_mode == "keychain":
                    keyring.delete_password("TokenSpeed", item_id)
                self.session_keys.pop(item_id, None)
            else:
                if stored_key and old_mode == "keychain":
                    keyring.delete_password("TokenSpeed", item_id)
                if replacement:
                    self.session_keys[item_id] = replacement
                else:
                    self.session_keys.pop(item_id, None)

    def close(self) -> None:
        with self.lock:
            self.db.close()


class EventBus:
    """Bounded subscriber queues; a slow webpage never blocks a request."""

    def __init__(self):
        self.subscribers: set[Any] = set()

    def publish(self, event: dict) -> None:
        for queue in tuple(self.subscribers):
            if queue.full():
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait({"type": "events.resync", "reason": "slow_subscriber"})
            else:
                queue.put_nowait(event)
