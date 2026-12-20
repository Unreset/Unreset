"""Read trusted Antigravity turn boundaries without changing native data."""
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys
from uuid import UUID

from desktop_context import conversation_database, native_data_root
from memory_core.common import digest
from memory_core.review_turns import finish_turn, open_turns


def read_rows(desktop, conversation):
    from antigravity_host import original_journal, read_native_journal
    return read_native_journal(original_journal(native_data_root(desktop) / "brain", conversation))


def last_user_step(rows):
    return max((idx for idx, row in rows.items() if row.get("type") == "USER_INPUT"
                and row.get("status") == "DONE"), default=-1)


def final_model_reply(row):
    return (row.get("type") == "PLANNER_RESPONSE" and row.get("source") == "MODEL"
            and row.get("status") == "DONE" and not row.get("tool_calls")
            and isinstance(row.get("content"), str) and bool(row["content"].strip())
            and not row.get("truncated_fields"))


def begin_acp(ledger, cli, conversation):
    if not isinstance(conversation, str) or str(UUID(conversation)) != conversation:
        return None
    root = native_data_root(cli)
    journal = root / "brain" / conversation / ".system_generated/logs/transcript_full.jsonl"
    if not journal.exists():
        return ledger, cli, conversation, -1
    return ledger, cli, conversation, last_user_step(read_rows(cli, conversation))


def finish_acp(binding, outcome):
    if binding is None:
        return
    ledger, cli, conversation, previous = binding
    rows = read_rows(cli, conversation)
    user_steps = [idx for idx, row in rows.items() if idx > previous and row.get("type") == "USER_INPUT"]
    if len(user_steps) != 1 or last_user_step(rows) != user_steps[0]:
        return
    thread = f"antigravity:{conversation}"
    turn = f"{thread}:{user_steps[0]}"
    if outcome == "normal":
        stop = witnessed_stop(ledger, turn)
        if (stop and stop[1] in ("unknown", "interrupted")) or not final_model_reply(rows[max(rows)]):
            outcome = "unknown"
    finish_turn(ledger, thread, turn, outcome)


def acp_result_outcome(reply):
    result = reply.get("result")
    reason = result.get("stopReason") if isinstance(result, dict) and "error" not in reply else None
    return {"end_turn": "normal", "cancelled": "interrupted"}.get(reason, "unknown")


def observe_stop(ledger, roots, event):
    """Capture an exact Stop event. The platform can still honor other Stop hooks."""
    from antigravity_host import user_text

    conversation = event.get("conversationId")
    if (event.get("hookEventName") != "Stop" or not isinstance(conversation, str)
            or str(UUID(conversation)) != conversation):
        return
    thread = f"antigravity:{conversation}"
    candidates = dict.fromkeys(turn for _, turn in open_turns(ledger, thread))
    if not candidates:
        return
    artifact = Path(event.get("artifactDirectoryPath", "")).resolve()
    matching = [root for root in roots if root.is_dir()
                and native_data_root(root) / "brain" / conversation == artifact]
    if len(matching) != 1:
        return
    native = matching[0]
    rows = read_rows(native, conversation)
    step = last_user_step(rows)
    turn = f"{thread}:{step}"
    text = user_text(event.get("lastUserInput"))
    recorded = rows.get(step, {})
    if (turn not in candidates or not isinstance(text, str) or not text
            or recorded.get("truncated_fields") or user_text(recorded.get("content")) != text):
        return
    database = conversation_database(conversation, native)
    if database is None:
        return
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.4)) as db:
        db.execute("BEGIN")
        if db.execute("SELECT cascade_id FROM trajectory_meta").fetchall() != [(conversation,)]:
            return
        recorded_tail = db.execute("""SELECT max(idx), max(CASE WHEN step_type=14 AND status=3
            THEN idx END) FROM steps""").fetchone()
        if recorded_tail != (max(rows), step):
            return
    reason = event.get("terminationReason")
    interrupted = reason in ("USER_CANCELED", "ERROR")
    grants = ledger.with_name("native-calls.sqlite")
    if not grants.is_file():
        return
    with closing(sqlite3.connect(grants, timeout=1)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS mc21_native_stops(
            terminal_turn TEXT PRIMARY KEY, last_step INTEGER NOT NULL, proof TEXT NOT NULL)""")
        last = max(rows)
        if (reason == "NO_TOOL_CALL" and event.get("fullyIdle") is True
                and event.get("continuationActive") is False):
            proof = digest(json.dumps(rows[last], sort_keys=True, ensure_ascii=False).encode())
        else:
            proof = "interrupted" if interrupted else "unknown"
        db.execute("INSERT OR REPLACE INTO mc21_native_stops VALUES(?,?,?)", (turn, last, proof))
    if interrupted:
        finish_turn(ledger, thread, turn, "interrupted")
        return
    reconcile_desktop_pending(ledger, native, thread=thread)


def witnessed_stop(ledger, turn):
    grants = ledger.with_name("native-calls.sqlite")
    if not grants.is_file():
        return None
    with closing(sqlite3.connect(grants.as_uri() + "?mode=ro", uri=True, timeout=0.4)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='mc21_native_stops'").fetchone():
            return None
        return db.execute("SELECT last_step,proof FROM mc21_native_stops WHERE terminal_turn=?", (turn,)).fetchone()


def desktop_outcome(desktop, thread, turn, stop=None):
    if not thread.startswith("antigravity:") or not turn.startswith(thread + ":"):
        return "unknown"
    conversation = thread.split(":", 1)[1]
    suffix = turn[len(thread) + 1:]
    if str(UUID(conversation)) != conversation or not suffix.isascii() or not suffix.isdecimal():
        return "unknown"
    user_step = int(suffix)
    root = native_data_root(desktop)
    summary_path = root / "conversation_summaries.db"
    if summary_path.resolve() != summary_path or not summary_path.is_file():
        return "unknown"
    with closing(sqlite3.connect(summary_path.as_uri() + "?mode=ro", uri=True, timeout=0.4)) as db:
        summary = db.execute("""SELECT step_count,status,not_fully_idle,killed,last_user_input_step_index
            FROM conversation_summaries WHERE conversation_id=?""", (conversation,)).fetchone()
    rows = read_rows(desktop, conversation)
    db_path = conversation_database(conversation, desktop)
    if db_path is None:
        return "unknown"
    settled = False
    following_input = False
    if summary:
        count, status, busy, killed, recorded_user = summary
        settled = (status == "CASCADE_RUN_STATUS_IDLE" and not busy and recorded_user == user_step
                   and count > user_step + 1 and last_user_step(rows) == user_step and max(rows) + 1 == count)
    if not settled and stop and stop[1] not in ("unknown", "interrupted"):
        # A subsequent exact user input directly after the Stop snapshot also
        # establishes the old boundary. A continued model invocation inserts steps.
        next_input = rows.get(stop[0] + 1, {})
        if (next_input.get("type") == "USER_INPUT"
                and next_input.get("status") == "DONE" and not next_input.get("truncated_fields")
                and datetime.fromisoformat(next_input["created_at"]).utcoffset() is not None):
            count, killed, settled = stop[0] + 1, False, True
            following_input = True
    if not settled:
        return "unknown"
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=0.4)) as db:
        db.execute("BEGIN")
        if db.execute("SELECT cascade_id FROM trajectory_meta").fetchall() != [(conversation,)]:
            return "unknown"
        if last_user_step(rows) == user_step and db.execute("SELECT max(idx) FROM steps").fetchone() != (count - 1,):
            return "unknown"
        if following_input and db.execute("SELECT step_type,status FROM steps WHERE idx=?", (count,)).fetchone() != (14, 3):
            return "unknown"
        last = db.execute("SELECT step_type,status FROM steps WHERE idx=?", (count - 1,)).fetchone()
    tail = rows[count - 1]
    if killed or (last in ((15, 6), (132, 6)) and tail.get("status") == "CANCELED"):
        return "interrupted"
    proof = (count - 1, digest(json.dumps(tail, sort_keys=True, ensure_ascii=False).encode()))
    if stop == proof and last == (15, 3) and final_model_reply(tail):
        return "normal"
    return "unknown"


def reconcile_desktop_pending(ledger, desktop, *, thread=None):
    for current_thread, turn in open_turns(ledger, thread):
        try:
            outcome = desktop_outcome(desktop, current_thread, turn, witnessed_stop(ledger, turn))
            if outcome != "unknown":
                finish_turn(ledger, current_thread, turn, outcome)
        except (IndexError, KeyError, OSError, TypeError, ValueError, sqlite3.Error):
            # Writing may still be in progress. Let a later host sample retry.
            continue


def read_stop(ledger, roots):
    try:
        observe_stop(ledger, roots, json.load(sys.stdin.buffer))
    except (IndexError, KeyError, OSError, TypeError, ValueError, sqlite3.Error) as error:
        print(f"Antigravity Stop observation unavailable ({type(error).__name__}).", file=sys.stderr)
    print("{}")


if __name__ == "__main__":
    from runtime import SETTINGS, STATE
    from memory_core.host_ag_private import cli_data_path, is_boundary

    ledger = STATE / "receipts.sqlite"
    desktop = Path(SETTINGS["desktop"])
    cli = cli_data_path(SETTINGS)
    roots = (desktop,) if cli is None else (desktop, cli)
    if sys.argv[1:] == ["stop"]:
        read_stop(ledger, roots)
    elif len(sys.argv[1:]) == 1 and is_boundary(sys.argv[1]) and cli is not None:
        request = json.load(sys.stdin.buffer)
        sid = request["session"]
        if request["event"] == "begin":
            binding = begin_acp(ledger, cli, sid)
            print(json.dumps({"previous": None if binding is None else binding[-1]}))
        else:
            previous = request.get("previous")
            if (request["event"] == "finish" and type(previous) is int and -1 <= previous < 2**31
                    and isinstance(sid, str) and str(UUID(sid)) == sid):
                outcome = {"end_turn": "normal", "cancelled": "interrupted"}.get(request.get("stopReason"), "unknown")
                if request.get("transport") == "eof":
                    outcome = "interrupted"
                finish_acp((ledger, cli, sid, previous), outcome)
            print("{}")
    else:
        for root in roots:
            reconcile_desktop_pending(ledger, root)
