"""Read the latest per-turn Codex settings and per-request stream evidence."""

import re
import sqlite3
from collections import OrderedDict
from collections.abc import Iterable
from contextlib import closing
from datetime import UTC, datetime
from heapq import nlargest
from pathlib import Path

REASONING_EFFORTS = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
    "persistent",
)
SERVICE_TIERS = ("priority", "fast", "default", "ultrafast")


def speed_tier(value: str | None) -> str:
    """Only explicit client selections qualify for an individual speed view."""
    if value in ("priority", "fast"):
        return "fast"
    if value == "default":
        return "standard"
    return "ultrafast" if value == "ultrafast" else "unknown"


MAX_TRACKED_TURNS = 1024
MAX_FEEDBACK_ROWS = 512
_TURN = re.compile(r'\bturn[._]id="?([0-9a-f-]{36})(?=["}\s]|$)')
_THREAD = re.compile(r'\bthread[._]id="?([0-9a-f-]{36})(?=["}\s]|$)')
_EFFORT = re.compile(r'\bcodex\.turn\.reasoning_effort="?([a-z]+)(?=["}\s]|$)')
_REQUEST = re.compile(r'\bcodex\.request\.reasoning_effort="?([a-z]+)(?=["}\s]|$)')
_FIELDS = (
    "reasoning_effort",
    "request_effort",
    "request_effort_at",
    "service_tier",
    "service_tier_at",
    "service_tier_source",
    "service_tier_mixed",
)

# Only use the response handler's request scope. Tool and approval loggers
# can repeat that scope long after the original request. Extract the selected
# tier inside SQLite, never the unrelated feature.fast_mode switch.
_LOGS = """
    WITH entries AS (
        SELECT id, target, {clock} AS logged_at, feedback_log_body AS body,
               instr(feedback_log_body, 'tags_json=') AS pos
        FROM logs
        WHERE thread_id = ? AND id > ? AND id <= ?
          AND length(CAST(feedback_log_body AS BLOB)) <= 65536
          AND ((target = 'feedback_tags' AND instr(feedback_log_body, 'tags_json=') BETWEEN 1 AND 4096)
            OR (target = 'codex_core::stream_events_utils'
              AND instr(feedback_log_body, 'receiving_stream:handle_responses{{') > 0
              AND instr(feedback_log_body, 'codex.request.reasoning_effort=') BETWEEN 1 AND 4048))
        ORDER BY id DESC LIMIT ?
    ), parts AS (
        SELECT id, target, logged_at,
               CASE WHEN target = 'feedback_tags' THEN substr(body, 1, pos - 1)
                    ELSE substr(body, 1, instr(body, 'codex.request.reasoning_effort=') + 48) END AS prefix,
               CASE WHEN target = 'feedback_tags' THEN substr(body, pos + 10) END AS payload
        FROM entries
    )
    SELECT target, logged_at, prefix,
           CASE WHEN json_valid(payload) THEN json_extract(payload, '$.service_tier') END
    FROM parts ORDER BY id DESC
"""


def _log_time(value: object) -> str | None:
    if type(value) not in (int, float) or not 0 < value < 253402300799:
        return None
    return datetime.fromtimestamp(value, UTC).isoformat(timespec="microseconds")


class CodexTurnSettings:
    """Supplement proven boundaries. Diagnostic rows cannot create turns or calls."""

    def __init__(self, path: Path):
        self.path = path
        self._edges: OrderedDict[tuple[str, str], dict] = OrderedDict()
        self._offsets: dict[str, int] = {}
        self._identity = None

    def restore(self, boundaries: Iterable[dict]) -> None:
        """Remember proven recent IDs without opening Codex files while paused."""
        roots = (
            event
            for event in boundaries
            if event["agent"] == "codex"
            and event["kind"] == "conversation_boundary"
            and event.get("is_root")
        )
        for event in reversed(nlargest(256, roots, key=lambda e: e["timestamp"])):
            self._remember(event.copy())

    def _remember(self, event: dict) -> tuple[str, str]:
        key = event["session_id"], event["turn_id"]
        previous = self._edges.get(key)
        if previous is None:
            # The first log entry can precede rollout backfill.
            self._offsets.pop(key[0], None)
        else:
            if previous.get("service_tier_mixed") or (
                previous.get("service_tier")
                and event.get("service_tier")
                and speed_tier(previous["service_tier"]) != speed_tier(event["service_tier"])
            ):
                event["service_tier_mixed"] = True
            for field in _FIELDS:
                if (
                    field.startswith("service_tier")
                    and event.get("service_tier_source") == "turn_context"
                ):
                    continue
                if not event.get(field) and previous.get(field):
                    event[field] = previous[field]
        self._edges[key] = event.copy()
        self._edges.move_to_end(key)
        return key

    def _read(self, sessions: set[str]):
        try:
            if (
                not sessions
                or self.path.parent.is_symlink()
                or self.path.is_symlink()
                or not self.path.is_file()
            ):
                return
            stat = self.path.stat()
            identity = stat.st_dev, stat.st_ino
            with closing(
                sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=0.05)
            ) as db:
                newest = db.execute("SELECT max(id) FROM logs").fetchone()[0]
                if not isinstance(newest, int):
                    return
                if self._identity != identity:
                    self._offsets.clear()
                    self._identity = identity
                columns = {row[1] for row in db.execute("PRAGMA table_info(logs)")}
                clock = "ts" if "ts" in columns else "NULL"
                if {"ts", "ts_nanos"} <= columns:
                    clock = "ts + coalesce(ts_nanos, 0) / 1e9"
                query = _LOGS.format(clock=clock)
                for session in sessions:
                    after = self._offsets.get(session, 0)
                    if newest == after:
                        continue
                    if newest < after:
                        after = 0
                    rows = db.execute(query, (session, after, newest, MAX_FEEDBACK_ROWS))
                    for target, stamp, prefix, tier in rows:
                        if not isinstance(prefix, str):
                            continue
                        turns = set(_TURN.findall(prefix))
                        if len(turns) != 1 or set(_THREAD.findall(prefix)) - {session}:
                            continue
                        key = session, turns.pop()
                        if key not in self._edges:
                            continue
                        if target == "feedback_tags":
                            if tier in SERVICE_TIERS:
                                yield key, "service_tier", tier, _log_time(stamp)
                            effort = _EFFORT.search(prefix)
                            if effort and effort[1] in REASONING_EFFORTS:
                                yield key, "reasoning_effort", effort[1], None
                        else:
                            handler = prefix.partition("receiving_stream:handle_responses{")[2]
                            matches = set(_REQUEST.findall(handler.partition("}")[0]))
                            if len(matches) == 1:
                                effort = matches.pop()
                                if effort in REASONING_EFFORTS:
                                    yield key, "request_effort", effort, _log_time(stamp)
                    self._offsets[session] = newest
        except (sqlite3.Error, OSError, ValueError, OverflowError):
            # The optional desktop log can rotate independently of the rollouts.
            return

    def enrich(self, events: list[dict]) -> None:
        batch = {}
        for event in events:
            if event["kind"] == "conversation_boundary" and event["is_root"]:
                key = self._remember(event)
                batch.setdefault(key, []).append(event)
        while len(self._edges) > MAX_TRACKED_TURNS:
            self._edges.popitem(last=False)

        # Keep following new records even after the first match. Each field has
        # its own clock; receiving a tier is not evidence of a reasoning request.
        sessions = {session for session, _ in self._edges}
        self._offsets = {s: n for s, n in self._offsets.items() if s in sessions}
        changed = set()
        seen = set()
        for key, field, value, stamp in self._read(sessions):
            edge = self._edges[key]
            # A single turn can span a change in service tier. Preserve the
            # latest selection for inspection, but don't label the whole turn
            # with it. Check even older tags from the same SQLite batch.
            if (
                field == "service_tier"
                and edge.get(field)
                and not edge.get("service_tier_mixed")
                and speed_tier(edge[field]) != speed_tier(value)
            ):
                edge["service_tier_mixed"] = True
                changed.add(key)
            if (key, field) in seen:
                continue
            seen.add((key, field))
            if field == "reasoning_effort" and edge.get(field):
                continue
            if field == "service_tier" and edge.get("service_tier_source") == "turn_context":
                continue
            if (stamp or "") < (edge.get(field + "_at") or ""):
                continue
            patch = {field: value}
            if stamp:
                patch[field + "_at"] = stamp
            if field == "service_tier":
                patch["service_tier_source"] = "feedback_tags"
            if any(edge.get(k) != v for k, v in patch.items()):
                edge.update(patch)
                changed.add(key)

        for key in changed:
            edge = self._edges[key]
            if key not in batch:
                # Preserve the boundary ID, clock and status on late updates.
                events.append(edge.copy())
            else:
                for event in batch[key]:
                    event.update({field: edge[field] for field in _FIELDS if edge.get(field)})
