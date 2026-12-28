"""Shared local source identities and evidence from the current scan loop."""

from datetime import UTC, datetime

# Files left on disk can be read with the source client closed. Live-only
# telemetry (OTLP/proxy) is intentionally not evidence for these readers.
LOCAL_SOURCES = {
    "codex": "history",
    "workbuddy": "log",
    "qoder": "log",
    "cursor": "history",
    "opencode": "history",
    "zcode": "history",
    "kimi": "history",
    "minimax": "history",
    "claude": "history",
    "deepseek": "history",
    "lmstudio": "history",
    "antigravity": "history",
}
REQUEST_AGENTS = frozenset(LOCAL_SOURCES) - {"codex"}
TURN_AGENTS = REQUEST_AGENTS - {"workbuddy"}
DATABASE_REQUESTS = {(name, name + "_local") for name in TURN_AGENTS}


class ScanHealth:
    """A cached session, an installed app or a poll alone cannot confirm a listener."""

    def __init__(self):
        self.checked = None
        self.latest = None
        self.available = False

    def completed(self, events, *, available=True):
        self.checked = datetime.now(UTC)
        self.available = available
        if not available:
            self.latest = None
            return
        for event in events:
            raw = event.get("end_time") or event.get("last_seen") or event.get("timestamp")
            if not isinstance(raw, str):
                continue
            try:
                when = datetime.fromisoformat(raw)
                if when.tzinfo and (self.latest is None or when > self.latest):
                    self.latest = when.astimezone(UTC)
            except (ValueError, OverflowError):
                continue

    def annotate(self, agent, status, observing):
        # Allow for slow disks on the two-second poll, but fail closed on a stalled worker.
        fresh = (
            self.checked is not None and (datetime.now(UTC) - self.checked).total_seconds() <= 30
        )
        status.update(
            read_mode=LOCAL_SOURCES[agent],
            last_scan_at=self.checked.isoformat() if self.checked else None,
            last_record_at=self.latest.isoformat() if self.latest else None,
            listening=bool(
                observing
                and fresh
                and self.available
                and status["status"] == "watching"
                and (self.latest or status.get("active_sessions"))
            ),
        )
        return status
