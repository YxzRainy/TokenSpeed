"""Read only MiniMax Code v2 turn boundaries and per-response counters."""

from tokenspeed.desktop_sources import (
    MAX_ROWS,
    MAX_SESSIONS,
    DesktopMonitor,
    count,
    digest,
    stamp,
    text_id,
)


class MiniMaxMonitor(DesktopMonitor):
    agent, name, app_name, bundle = (
        "minimax",
        "MiniMax Code",
        "MiniMax Code",
        "com.minimax.agent.cn",
    )
    relative_database = ".minimax/v2/sqlite/runtime-state.sqlite"

    def read(self, db):
        # Snapshot both tables together. Never load input_json, messages, titles,
        # workspace paths or account settings. Child tasks aren't new user turns.
        db.execute("BEGIN")
        sessions = list(
            db.execute(
                """SELECT session_id FROM local_runtime_sessions
                WHERE session_kind='conversation' AND visibility='visible'
                  AND parent_session_id IS NULL
                ORDER BY updated_at_ms DESC LIMIT ?""",
                (MAX_SESSIONS,),
            )
        )
        events = []
        selected = [row[0] for row in self.select_sessions(sessions) if text_id(row[0])]
        self.settled = len(sessions) == len(selected)
        if not selected:
            return events
        marks = ",".join("?" for _ in selected)
        turns = {}
        for row in db.execute(
            f"""SELECT session_id,turn_id,status,accepted_at_ms,completed_at_ms
            FROM local_runtime_turn_ingress WHERE session_id IN ({marks}) AND source='turn'
            ORDER BY accepted_at_ms DESC LIMIT ?""",
            (*selected, MAX_ROWS),
        ):
            sid, tid, state, start, end = row
            if not text_id(tid) or not stamp(start):
                continue
            status = {
                "completed": "completed",
                "aborted": "cancelled",
                "failed": "error",
                "accepted": "running",
            }.get(state)
            if not status:
                continue
            complete = status != "running" and stamp(end) and end >= start
            turns[sid, tid] = (start, end if complete else None, status)
            events.append(
                self.boundary(
                    sid, tid, start, "started" if complete or status == "running" else None, status
                )
            )
            if complete:
                events.append(self.boundary(sid, tid, end, "completed", status))

        for sid in selected:
            records = db.execute(
                """SELECT id,turn_id,model,ts,input_tokens,output_tokens,reasoning_tokens,
                   cache_read_tokens,cache_write_tokens,
                   CASE WHEN length(raw)<=65536 AND json_valid(raw)
                       THEN json_extract(raw, '$.totalTokens') END AS reported
                FROM local_runtime_token_usage WHERE session_id=?
                ORDER BY ts DESC,id DESC LIMIT ?""",
                (sid, MAX_ROWS + 1),
            ).fetchall()
            # Only the oldest retained turn can straddle the bounded read.
            cutoff = records[MAX_ROWS - 1]["ts"] if len(records) > MAX_ROWS else None
            for row in records[:MAX_ROWS]:
                tid, ts = row["turn_id"], row["ts"]
                turn = turns.get((sid, tid))
                if not turn or not stamp(ts):
                    continue
                start, end, status = turn
                if ts < start or (end is not None and ts > end):
                    continue
                inp, out, read, write = (
                    count(row[k])
                    for k in (
                        "input_tokens",
                        "output_tokens",
                        "cache_read_tokens",
                        "cache_write_tokens",
                    )
                )
                total = count(row["reported"])
                # In pi-agent input excludes cache. Reconcile the provider total
                # before counting it, without adding reasoning to output twice.
                if None not in (inp, out, read, write) and total:
                    if inp + read + write + out == total:
                        inp += read + write
                    elif inp + out != total or read + write > inp:
                        inp = None
                else:
                    inp = None
                    if not out:
                        out = None
                events.append(
                    dict(
                        self.base(sid, tid),
                        id="minimax-request:" + digest(sid, tid, row["id"]),
                        kind="request",
                        model=text_id(row["model"]),
                        status="success",
                        timestamp=stamp(ts),
                        end_time=stamp(ts),
                        input_tokens=inp,
                        output_tokens=out,
                        cache_read_tokens=read if inp is not None else None,
                        cache_creation_tokens=write if inp is not None else None,
                        reasoning_tokens=count(row["reasoning_tokens"])
                        if out is not None
                        else None,
                        token_source="usage" if out is not None else None,
                        history_partial=(cutoff is not None and start <= cutoff)
                        or status in {"error", "cancelled"},
                        # ts is a receipt timestamp. It cannot measure the request.
                        duration_ms=None,
                        duration_scope=None,
                    )
                )
        return events
