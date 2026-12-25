"""Codex SessionStart and UserPromptSubmit hooks."""

import json
import logging
from pathlib import Path
import sqlite3
import sys

from runtime import ROLE, STATE, SETTINGS
from memory_core.host_switch import check_codex
from memory_core import hot, policy
from memory_core.hindsight_client import auto_recall
from memory_core.native import index, transcript, uuid_text


PROMPTS = json.loads(Path(__file__).with_name("prompts.json").read_bytes())


def additional(event, text):
    if not text:
        return {}
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def previous_user_message(event):
    if not event.get("turn_id") or not event.get("transcript_path"):
        return ""
    try:
        thread = uuid_text(event["session_id"])
        current = uuid_text(event["turn_id"])
        settings = json.loads((STATE / "settings.json").read_bytes())
        path, cwd = index(Path(settings["codex"]), thread)
        if not Path(event["transcript_path"]).samefile(path) or not Path(event["cwd"]).samefile(cwd):
            return ""
        with path.open("rb") as stream:
            session = uuid_text(json.loads(stream.readline())["payload"].get("session_id", thread))
        turns = transcript(path, cwd, thread, session)
        if turns and turns[-1].id == current:
            if turns[-1].invalid or not turns[-1].user_initiated:
                return ""
            turns = turns[:-1]
        elif any(turn.id == current for turn in turns) or (turns and not turns[-1].complete):
            return ""
        prior = next((turn for turn in reversed(turns) if turn.user_initiated), None)
        if prior and prior.complete and prior.context and not prior.invalid and prior.user:
            return (prior.user[-1] or {}).get("content", "")
    except (KeyError, OSError, TypeError, ValueError, sqlite3.Error):
        pass
    return ""


def dispatch(event):
    kind = event.get("hook_event_name")
    session_id = event.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return {}

    try:
        check_codex(SETTINGS, session_id)
    except ValueError as error:
        return additional(kind, str(error))

    if kind in ("SessionStart", "UserPromptSubmit"):
        from turn_signal import observe
        observe(event)
    if kind == "SessionStart":
        if "hot_read" in policy.resolve_role(ROLE)["capabilities"]:
            return additional(kind, PROMPTS["opening"] + hot.opening_text(ROLE))
        return {}

    if kind != "UserPromptSubmit" or not isinstance(event.get("prompt"), str):
        return {}

    try:
        recalled = auto_recall(ROLE, event["prompt"], session_key=f"codex:{session_id}", previous_message=previous_user_message(event),
                               event_host="codex", event_binding=STATE)
    except Exception:
        print("Memory Core recall unavailable for this turn.", file=sys.stderr)
        return {}
    return additional(kind, recalled + PROMPTS["recall_data"]) if recalled else {}


def main():
    event = json.loads(sys.stdin.buffer.read())
    logging.disable(logging.CRITICAL)
    output = dispatch(event)
    sys.stdout.buffer.write((json.dumps(output, ensure_ascii=False) + "\n").encode("utf-8"))


if __name__ == "__main__":
    main()
