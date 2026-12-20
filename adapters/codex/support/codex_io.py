"""Public Codex host I/O. Read indexed branches and native usage events in place."""
from contextlib import closing
from pathlib import Path
import re
import sqlite3
from .common import json_object, require
from .native import comparable_path, _rollout_name, _history_rows, index

ITEM_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _read_item(item, event, thread, turn, role):
    parts, item_id = item.get("content"), item.get("id", "")
    kind = "text" if role == "user" else "Text"
    if (not isinstance(parts, list) or not isinstance(item_id, str) or not ITEM_ID.fullmatch(item_id)
            or type(event.get("completed_at_ms")) is not int):
        return None, True
    fragments, attachments, partial = [], [], False
    for part in parts:
        if isinstance(part, dict) and part.get("type") == kind and isinstance(part.get("text"), str):
            fragments.append(part["text"])
        elif isinstance(part, dict) and part.get("type") in ("image", "local_image", "audio", "file"):
            attachments.append(part["type"])
        else:
            partial = True
    text = "".join(fragments)
    if not text.strip() and not attachments:
        return None, True
    row = dict(content=text, role=role, platform_message_id=item_id, timestamp=event["completed_at_ms"] / 1000,
               message_uid=f"codex:{thread}:{turn}:{item_id}")
    if attachments:
        row.update(attachment_count=len(attachments), attachment_types=attachments)
    return row, partial or bool(attachments)


def message(item, event, thread, turn, role):
    row, _ = _read_item(item, event, thread, turn, role)
    return row


def transcript(path, cwd, thread, session):
    """Only typed original messages count. A rollback invalidates the earlier view."""
    from .native import Turn, uuid_text, USER_TURN_TRIGGERS
    turns, seen, turn = [], set(), None
    for row in _history_rows(path, cwd, thread, session):
        event, kind = row["payload"], row["type"]
        label = event.get("type")
        require(kind != "session_meta" and label not in {"thread_rolled_back", "conversation_rollback", "turn_diff_rollback"},
                "edited or rolled-back history needs reconciliation")
        if kind == "event_msg" and label == "task_started":
            attribution = event.get("turn_attribution", {})
            turn_id = uuid_text(event["turn_id"])
            require(turn_id not in seen, "duplicate native turn")
            seen.add(turn_id)
            user_initiated = (
                turn_id == event.get("root_turn_id") == attribution.get("turn_id") == attribution.get("root_turn_id")
                and attribution.get("turn_trigger") in USER_TURN_TRIGGERS
                and not attribution.get("parent_turn_id") and not attribution.get("initiating_agent_path")
            )
            turn = Turn(turn_id, user_initiated)
            turns.append(turn)
        if turn is None or turn.complete:
            continue
        if kind == "turn_context":
            turn.context = (turn.id == event.get("turn_id") and Path(event["cwd"]).samefile(cwd))
        if kind == "event_msg" and event.get("turn_id") == turn.id:
            if label == "task_complete":
                turn.complete = True
            if label == "turn_aborted":
                turn.invalid = True
            if label == "item_completed" and event.get("thread_id") == thread:
                item = event["item"]
                if item["type"] == "UserMessage":
                    turn.items.append(("user", *_read_item(item, event, thread, turn.id, "user")))
                if item["type"] == "AgentMessage" and item.get("phase") == "final_answer":
                    turn.items.append(("assistant", *_read_item(item, event, thread, turn.id, "assistant")))
        if kind == "response_item" and label == "function_call":
            turn.calls.append(event)
    return turns


def read_native_trace(database, *, after, limit=128, thread=None, since=0):
    from .context80 import TRACE, OBSERVATION, Sample, TracePage, native_id
    """Read a native trace page and a cursor that includes rejected records."""
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as connection:
        scope = " AND thread_id = ? AND ts >= ?" if thread is not None else ""
        parameters = (after, TRACE, TRACE, thread, since, limit) if scope else (after, TRACE, TRACE, limit)
        rows = connection.execute("""SELECT id, process_uuid, thread_id, feedback_log_body FROM logs
            WHERE id > ? AND thread_id IS NOT NULL AND process_uuid IS NOT NULL
            AND level = 'TRACE' AND module_path = ? AND target = ?
            AND feedback_log_body LIKE '%post sampling token usage%'""" + scope + " ORDER BY id LIMIT ?",
                                  parameters).fetchall()
    samples = []
    for row, process, thread, body in rows:
        match = OBSERVATION.search(body)
        if process and native_id(thread) and match and native_id(match[1]):
            samples.append(Sample(row, process, thread, match[1], int(match[2]), int(match[3]),
                                  bool(re.search(r"(?:^|\s)needs_follow_up=false(?:\s|$)", body))))
    return TracePage(tuple(samples), rows[-1][0] if rows else after)
