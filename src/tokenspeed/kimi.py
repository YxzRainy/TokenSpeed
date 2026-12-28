"""Kimi desktop Work history. Match loop steps, never count standalone usage.record copies."""

import json
from pathlib import Path

from tokenspeed.desktop_sources import DesktopMonitor, count, digest, stamp, text_id
from tokenspeed.file_sources import model_id

ROOT = "Library/Application Support/kimi-desktop"
DAIMON = ROOT + "/daimon-share/daimon"
MAX_SCAN_BYTES = 4 * 1024 * 1024
MAX_LINE = 256 * 1024


class KimiMonitor(DesktopMonitor):
    agent, name, app_name, bundle = "kimi", "Kimi", "Kimi", "com.moonshot.kimichat"
    relative_database = DAIMON + "/agents/main/sessions/hosted-logical/conversations.sqlite"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.files = {}
        self.unsupported = False

    def read(self, db):
        rows = list(
            db.execute("""SELECT agent_id,conversation_key,kernel_records_path
            FROM conversations ORDER BY updated_at_ms DESC LIMIT 512""")
        )
        self.source_available = False
        events, budget = [], MAX_SCAN_BYTES
        states = dict(self.files)
        self.unsupported = False
        for row in self.select_sessions(rows):
            if budget <= 0:
                break
            value = row["kernel_records_path"]
            if not isinstance(value, str) or len(value) > 4096:
                continue
            path = Path(value)
            # Follow only explicitly indexed records within the client's local roots.
            if (
                path.name != "wire.jsonl"
                or not path.is_absolute()
                or not any(path.is_relative_to(self.home / root) for root in (ROOT, ".kimi"))
                or ".." in path.parts
                or any(p.is_symlink() for p in [path, *path.parents])
            ):
                self.unsupported = True
                continue
            if not path.is_file():
                continue
            self.source_available = True
            stat = path.stat()
            identity = (row["agent_id"], row["conversation_key"])
            session = digest(*identity)
            previous = states.get(identity, {})
            state = dict(previous)
            if state.get("inode") != stat.st_ino or stat.st_size < state.get("offset", 0):
                state = {"inode": stat.st_ino, "offset": 0, "counts": {}, "protocol": None}
            state["counts"] = dict(state.get("counts", {}))
            with path.open("rb") as stream:
                stream.seek(state["offset"])
                while budget > 0:
                    position = stream.tell()
                    line = stream.readline(min(MAX_LINE + 1, budget))
                    budget -= len(line)
                    if not line:
                        break
                    if not line.endswith(b"\n"):
                        # Incomplete writes are retried; oversized lines are discarded
                        # without interpreting a later fragment as a record.
                        if len(line) > MAX_LINE or state.get("discarding"):
                            state["discarding"] = True
                            state["offset"] = stream.tell()
                            continue
                        state["offset"] = position
                        break
                    state["offset"] = stream.tell()
                    if state.pop("discarding", False):
                        continue
                    try:
                        record = json.loads(line)
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if not isinstance(record, dict):
                        continue
                    if record.get("type") == "metadata":
                        state.pop("turn", None)
                        state["protocol"] = record.get("protocol_version")
                        continue
                    if state.get("protocol") != "1.4":
                        self.unsupported = True
                        continue
                    if record.get("type") not in {"turn.prompt", "turn.steer"}:
                        events.extend(self._step(session, state, record))
                        continue
                    for field in ("turn", "native", "key"):
                        state.pop(field, None)
                    origin = record.get("origin")
                    if not isinstance(origin, dict):
                        continue
                    kind = origin.get("kind")
                    visible = (
                        kind == "user"
                        or kind in {"skill_activation", "plugin_command"}
                        and origin.get("trigger") == "user-slash"
                        or kind == "shell_command"
                        and origin.get("phase") == "input"
                    )
                    time = record.get("time")
                    if not visible or not stamp(time):
                        continue
                    ordinal = state["counts"].get(time, 0)
                    state["counts"][time] = ordinal + 1
                    # Counts are metadata only. Bound retained identities per file.
                    if len(state["counts"]) > 8192:
                        state["counts"].pop(next(iter(state["counts"])))
                    turn = digest(time, ordinal)
                    state.update(turn=turn, prompt=time)
                    events.append(self.boundary(session, turn, time))
            states[identity] = state
            if state.get("protocol") != "1.4":
                self.unsupported = True
        self.files = dict(list(states.items())[-512:])
        return events

    def _step(self, session, state, record):
        """Join a loop request and its terminal usage within the same input."""
        turn = state.get("turn")
        when = record.get("time")
        if not turn or not stamp(when):
            return
        if record.get("type") == "llm.request":
            if record.get("kind") == "loop" and record.get("turnStep") == state.get("key"):
                if state.get("key") and when >= state["begin"]:
                    state["model"] = model_id(record.get("model"))
                    state["sent"] = when
            return
        event = record.get("event")
        if record.get("type") != "context.append_loop_event" or not isinstance(event, dict):
            return
        native = event.get("turnId")
        step = count(event.get("step"))
        if (not text_id(native) and count(native) is None) or step is None:
            return
        key = f"{native}.{step}"
        if event.get("type") == "step.begin":
            if state.get("native", native) != native or when < state["prompt"]:
                state.pop("turn", None)
                return
            state.update(native=native, key=key, begin=when, model=None, sent=None)
            return
        if event.get("type") != "step.end" or key != state.get("key"):
            return
        state.pop("key")
        sent = state.get("sent")
        if sent is None or when < sent:
            return
        usage = event.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        raw, read, write, output = (
            count(usage.get(k))
            for k in ("inputOther", "inputCacheRead", "inputCacheCreation", "output")
        )
        known = None not in (raw, read, write, output) and any((raw, read, write, output))
        duration = when - sent
        ttft = count(event.get("llmFirstTokenLatencyMs"))
        reason = event.get("finishReason")
        status = {"error": "error", "cancelled": "cancelled"}.get(reason, "success")
        yield dict(
            self.base(session, turn),
            id="kimi-request:" + digest(session, turn, key),
            kind="request",
            timestamp=stamp(sent),
            end_time=stamp(when),
            status=status,
            model=state["model"],
            input_tokens=raw + read + write if known else None,
            output_tokens=output if known else None,
            cache_read_tokens=read if known else None,
            cache_creation_tokens=write if known else None,
            token_source="usage" if known else None,
            duration_ms=duration if duration > 0 else None,
            ttft_ms=ttft if ttft is not None and ttft <= duration else None,
            duration_scope="request" if duration > 0 else None,
            timing_source="kimi_local",
        )
        if reason in {"end_turn", "error", "cancelled"}:
            state.pop("turn")
            yield self.boundary(
                session,
                turn,
                state["prompt"],
                status="completed" if reason == "end_turn" else reason,
            )

    def snapshot(self, observing=True):
        state = super().snapshot(observing)
        if state["status"] in {"waiting", "watching"}:
            state["message"] = (
                "已按 Kimi 桌面版的本地回合和模型步骤记录用量，耗时按已观测的调用计算。"
                if self.usage_available
                else "已读取 Kimi 桌面版本地回合，等待匹配的模型用量。"
                if self.received
                else "已检测到 Kimi，尚无可读取的本地 Work 对话。普通云端聊天目前无法逐轮监测。"
            )
            if self.unsupported:
                state.update(
                    status="unavailable",
                    message="检测到 Kimi 本地历史，但记录路径或格式暂不受支持。",
                )
        return state
