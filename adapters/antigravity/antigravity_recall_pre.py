"""Antigravity desktop pre-invocation adapter for the existing unified automatic recall."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
import sqlite3
import sys

from memory_core.host_ag import automatic_recall
from memory_core import policy
from antigravity_host import ROLE, original_journal, read_native_journal, user_text
from antigravity_opening import opening_once
from desktop_early import DESKTOP, desktop_conversation, idle_offer
from desktop_context import native_data_root
from runtime import SETTINGS, STATE
from memory_core.host_switch import check_journal

EVENT_LOG = STATE / "recall-events.log"


def report(status, *, conversation=None, step=None, error=None):
    # Record outcome only. Chat text and identifiers used by the host never leave the hook.
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    turn = ""
    if conversation is not None:
        digest = sha256(f"{conversation}:{step}".encode()).hexdigest()[:16]
        turn = " turn=" + digest
    reason = " error_type=" + type(error).__name__ if error is not None else ""
    marker = (f"{stamp} MEMORY_ALERT component=agy_desktop stage=recall"
              f" status={status}{turn}{reason}")
    try:
        with EVENT_LOG.open("a", encoding="utf-8", newline="\n") as log:
            log.write(marker + "\n")
    except OSError:
        print(marker, file=sys.stderr, flush=True)


def shared_recall(_conversation, text):
    return automatic_recall(ROLE, _conversation, text, STATE)


def before_model(event, recall=shared_recall, *, outcome=None):
    if event.get("hookEventName") != "PreInvocation" or type(event.get("invocationNum")) is not int:
        return {}
    if event["invocationNum"] < 0:
        return {}
    first = event["invocationNum"] == 0
    text = user_text(event.get("lastUserInput"))
    if not isinstance(text, str) or not text.strip():
        return {}
    skip_recall = text.lstrip().startswith(("/", "!")) or re.fullmatch(r"[1-9][0-9]?", text.strip())
    conversation = desktop_conversation(event)
    initial = event.get("initialNumSteps")
    if conversation is None or type(initial) is not int or not 0 < initial < 2**31:
        return {}
    path = original_journal(native_data_root(DESKTOP) / "brain", conversation)
    try:
        check_journal(SETTINGS, path)
    except ValueError as error:
        return {"injectSteps": [{"ephemeralMessage": str(error)}]}
    steps = read_native_journal(path)
    active = max((row for i, row in steps.items() if i < initial and row.get("type") == "USER_INPUT"),
                 key=lambda row: row["step_index"], default=None)
    if (active is None or active.get("source") != "USER_EXPLICIT" or active.get("status") != "DONE"
            or active.get("truncated_fields") or user_text(active.get("content")) != text):
        return {}
    from memory_core.common import digest

    try:
        idle = (idle_offer(STATE / "native-calls.sqlite", conversation, active, steps, initial, user_text, digest)
                if first and not skip_recall and SETTINGS.get("idle") is True else None)
    except (OSError, KeyError, TypeError, ValueError, sqlite3.Error) as error:
        print("Desktop idle review unavailable (" + type(error).__name__ + ").", file=sys.stderr)
        idle = None
    try:
        result = recall(conversation, text) if first and not skip_recall else None
    except (OSError, KeyError, TypeError, ValueError) as error:
        if outcome:
            outcome("failed", conversation=conversation, step=active["step_index"], error=error)
        result = None
    else:
        if outcome and first:
            outcome("injected" if result else "no_match", conversation=conversation, step=active["step_index"])
    opening = ""
    try:
        if "hot_read" in policy.resolve_role(ROLE)["capabilities"]:
            opening = opening_once(STATE, conversation, ROLE, policy.load_policy().get("language", "zh"),
                                   steps, initial, check_originals=first)
    except (OSError, KeyError, TypeError, ValueError, sqlite3.Error) as error:
        print(f"Antigravity opening unavailable ({type(error).__name__}).", file=sys.stderr)
    injected = ([idle] if idle else []) + [{"ephemeralMessage": value} for value in (opening, result) if value]
    return {"injectSteps": injected} if injected else {}


def main():
    try:
        result = before_model(json.load(sys.stdin.buffer), outcome=report)
    except (OSError, KeyError, TypeError, ValueError) as error:
        report("failed", error=error)
        result = {}
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
