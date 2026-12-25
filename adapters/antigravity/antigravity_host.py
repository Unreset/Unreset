"""Join a native Antigravity hook to direct Memory Control MCP dispatch."""

import argparse
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
import json
from pathlib import Path
import secrets
import re
import sqlite3
import sys
import time
from uuid import UUID

from memory_core import hot, mcp_common, policy
from memory_core.common import canonical, digest, require
from memory_core.mc_unified import call as mc_call
from memory_core.native import Snapshot
from memory_core.targets import hot_path
from memory_core.host_ag import prepare_arguments
from memory_core.host_ag_private import cli_configured, early_adapter, registered_session, checkpoint_prefix
from desktop_early import attach_desktop_call, bind_desktop_prepare, take_desktop_call
from desktop_context import conversation_database, native_data_root, nested, number, select_fields, varint
from runtime import ROLE, SETTINGS
from memory_core.host_switch import check_journal, OLD_CHAT


HOST = "antigravity"
PROOF = "_antigravity_call"
SCOPED_READS = {"recall", "search_history", "get_fact", "get_observation"}
OPERATIONS = {"status", "prepare", "source", "submit"} | mcp_common.WRITE_TOOLS | SCOPED_READS
TTL = 30


def cli_early():
    return early_adapter(SETTINGS)


def profile_paths(*, validate_files=True):
    memory = hot.regular_directory(policy.resolve_role(ROLE, "hot_read")["hot_dir"])
    if validate_files:
        for name in hot.HOT_FILES:
            hot_path(memory, name)
    return memory


def read_hot_memory(files=None, *, meta_only=False):
    args = {"meta_only": meta_only}
    if files is not None:
        args["files"] = files
    return mcp_common.dispatch(ROLE, mcp_common.READ, args)


def check_arguments(operation, arguments):
    if operation in SCOPED_READS:
        return  # Read schemas are validated by the MCP server before dispatch.
    if operation == mcp_common.EDIT:
        mcp_common.check(operation, arguments)
        return
    if operation in mcp_common.MAINTENANCE_TOOLS:
        from memory_core.review_contract import validate_mcp_input

        specs = mcp_common.tool_definitions(ROLE, include_fact_tools=True, include_observation_tools=True)
        validate_mcp_input({spec["name"]: spec["inputSchema"] for spec in specs}, operation, arguments)
        return
    mc_call(operation, arguments, lambda *_: None)
    require("trigger" not in arguments and not (operation == "source" and "batch" in arguments),
            "unsupported Antigravity arguments")


def user_text(text):
    if not isinstance(text, str):
        return text
    envelope = re.fullmatch(
        r"<USER_REQUEST>\r?\n(.*?)\r?\n</USER_REQUEST>(?:\s*<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>)?"
        r"(?:\s*<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>)?\s*",
        text, re.S)
    return envelope.group(1) if envelope else text


def native_arguments(raw):
    if raw is None:
        return {}
    require(isinstance(raw, dict), "invalid Antigravity call arguments")
    raw = dict(raw)
    summary = raw.pop("toolSummary", "")
    require(isinstance(summary, str), "invalid native tool summary")
    return raw


def active_journal_branch(full_path, versions):
    """A native rewind can reuse indices. Only the currently persisted trajectory is eligible."""
    conversation = full_path.parents[2].name
    path = conversation_database(conversation, full_path.parents[4])
    require(path is not None, "rewritten native journal has no current trajectory")
    kinds = {14: "USER_INPUT", 15: "PLANNER_RESPONSE", 17: "ERROR_MESSAGE", 23: "CHECKPOINT",
             101: "SYSTEM_MESSAGE", 132: "GENERIC"}
    origins = {2: "MODEL", 4: "USER_EXPLICIT", 5: "SYSTEM", 6: "SYSTEM_SDK"}
    active = {}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.4)) as db:
        db.execute("BEGIN")
        require(db.execute("SELECT cascade_id FROM trajectory_meta").fetchall() == [(conversation,)],
                "rewritten trajectory identity changed")
        for idx, kind, meta, payload in db.execute(
                "SELECT idx,step_type,metadata,step_payload FROM steps WHERE idx<=?", (max(versions),)):
            if idx not in versions:
                continue
            fields = select_fields(meta, {1, 3})
            second = number(nested(fields, 1, {1}), 1)
            candidates = [r for r in versions[idx] if r.get("type") == kinds.get(kind)
                          and r.get("source") == origins.get(number(fields, 3))
                          and int(datetime.fromisoformat(r["created_at"]).timestamp()) == second]
            if kind in (14, 15):
                outer, field = (19, 2) if kind == 14 else (20, 1)
                stored = nested(select_fields(payload, {outer}), outer, {field}).get(field, [])
                require(len(stored) <= 1, "ambiguous native message text")
                body = bytes(stored[0]).decode() if stored else ""
                if kind == 14:
                    candidates = [r for r in candidates if user_text(r.get("content")) in
                                  (body, body.replace("\u00ad", ""))]
                else:
                    candidates = [r for r in candidates if r.get("content", "") == body]
            require(candidates, "rewritten journal does not match current trajectory")
            active[idx] = candidates[-1]
    return active


def read_native_journal(full_path):
    resolved = full_path.resolve(strict=True)
    require(resolved == full_path and resolved.is_file(), "unexpected full journal path")
    versions = {}
    rewritten = False
    with resolved.open("rb") as stream:
        for line in stream:
            require(line.endswith(b"\n"), "full journal is incomplete")
            row = json.loads(line)
            require(isinstance(row, dict) and type(row.get("step_index")) is int
                    and row["step_index"] >= 0, "invalid original journal step")
            index = row["step_index"]
            history = versions.setdefault(index, [])
            if history:
                previous = history[-1]
                rewritten |= (previous.get("type") != row.get("type") or previous.get("source") != row.get("source")
                              or previous["created_at"] != row["created_at"])
            history.append(row)
    if rewritten:
        return active_journal_branch(resolved, versions)
    return {idx: history[-1] for idx, history in versions.items()}


def _desktop_not_found_step(payload, metadata):
    """Accept only the exact native step envelope for a non-text terminal NOT_FOUND."""
    if not isinstance(payload, bytes) or not isinstance(metadata, bytes) or not payload.startswith(b"\x08\x11\x20\x03\x2a"):
        return False
    try:
        size, at = varint(payload, 5)
        end = at + size
        if payload[at:end] != metadata or payload[end:end + 2] != b"\xc2\x01":
            return False
        size, at = varint(payload, end + 2)
        if at + size != len(payload):
            return False
        details = select_fields(payload[at:], {3}).get(3, [])
        if len(details) != 1 or not isinstance(details[0], memoryview):
            return False
        detail = bytes(details[0])
        if (b"Agent execution terminated due to error" in detail and b"NOT_FOUND" in detail
                and re.search(rb"(?<![0-9])404(?![0-9])", detail) is not None):
            return True
        error = select_fields(detail, {1, 2})
        return (error.get(1) == [b"There was a network issue connecting to the server, please try again."]
                and error.get(2) == [
                    b"agent executor error: generating and executing: stream reading error: local error: tls: bad record MAC"])
    except (IndexError, TypeError, ValueError):
        return False


def inactive_planner(payload, metadata):
    # Cancelled planner steps may retain thinking and tool calls. Fields 1 and 8 are reply text.
    outer = select_fields(payload, range(1, 1 << 29))
    if set(outer) != {1, 4, 5, 20} or number(outer, 1) != 15 or number(outer, 4) != 6:
        return False
    meta = select_fields(metadata, {1, 3})
    embedded = select_fields(outer[5][0], {1, 3})
    if embedded != meta or number(meta, 3) != 2 or not meta.get(1):
        return False
    return set(select_fields(outer[20][0], range(1, 1 << 29))) <= {3, 6, 7, 11, 12, 15}


def desktop_omitted_error_steps(conversation, missing, *, desktop):
    """Prove every missing index against the original desktop WAL; never supply source text."""
    try:
        path = conversation_database(conversation, desktop)
        if not missing or path is None:
            return False
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.4)) as db:
            db.execute("BEGIN")
            if db.execute("SELECT cascade_id FROM trajectory_meta").fetchall() != [(conversation,)]:
                return False
            rows = db.execute("""SELECT s.idx,s.step_type,s.status,s.has_subtrajectory,s.step_format,
                   s.step_payload,s.metadata,s.task_details,s.permissions,s.render_info,
                   g.idx FROM steps AS s LEFT JOIN gen_metadata AS g ON g.idx=s.idx
                   WHERE s.idx BETWEEN ? AND ?""", (min(missing), max(missing)))
            return missing == {
                idx for idx, kind, status, child, fmt, payload, meta, task, perms, render, gen in rows
                if idx in missing and not (task or perms or render) and not child and not fmt
                and ((kind, status) == (17, 3) and gen is None and _desktop_not_found_step(payload, meta)
                     or (kind, status) == (15, 6) and inactive_planner(payload, meta))
            }
    except (IndexError, OSError, TypeError, ValueError, sqlite3.Error):
        return False


def cli_omitted_error_steps(conversation, missing, *, desktop, cli):
    if not missing:
        return True
    path = conversation_database(conversation, desktop)
    if path is None:
        return False
    verified = set()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.4)) as db:
        db.execute("BEGIN")
        if db.execute("SELECT cascade_id FROM trajectory_meta").fetchall() != [(conversation,)]:
            return False
        rows = db.execute("""SELECT idx,step_type,status,has_subtrajectory,step_format,
            step_payload,metadata,error_details,task_details,permissions,render_info
            FROM steps WHERE idx BETWEEN ? AND ?""",
            (min(missing), max(missing)))
        for idx, kind, status, child, fmt, payload, meta, error, task, perms, render in rows:
            if idx not in missing or child or fmt or any((error, task, perms, render)):
                continue
            if (kind, status) == (17, 3) and _quota_failure(payload, meta):
                verified.add(idx)
            elif (kind, status) == (132, 6) and cli.omitted_tool_steps(conversation, {idx}, cli=desktop):
                verified.add(idx)
    return missing == verified or desktop_omitted_error_steps(conversation, missing - verified, desktop=desktop)


def _quota_failure(payload, metadata):
    try:
        fields = select_fields(payload, range(1, 1 << 29))
        if set(fields) != {1, 4, 5, 24} or number(fields, 1) != 17 or number(fields, 4) != 3:
            return False
        if fields[5] != [metadata] or len(fields[24]) != 1:
            return False
        details = select_fields(fields[24][0], {3})
        return (len(details.get(3, [])) == 1 and b"RESOURCE_EXHAUSTED" in bytes(details[3][0])
                and b"QUOTA_EXHAUSTED" in bytes(details[3][0]))
    except (IndexError, TypeError, ValueError):
        return False


def cli_failed_tool_sources(full_path, conversation, snapshots, cutoff):
    """Read an exact failure and link it to its original planner call in the live branch."""
    failures = [row for idx, row in snapshots.items() if idx < cutoff and row.get("type") == "GENERIC"
                and row.get("status") == "ERROR"]
    if not failures:
        return []
    path = conversation_database(conversation, full_path.parents[4])
    require(path is not None, "native failed-tool source is unavailable")
    messages = []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.4)) as db:
        db.execute("BEGIN")
        require(db.execute("SELECT cascade_id FROM trajectory_meta").fetchall() == [(conversation,)],
                "native failed-tool trajectory identity changed")
        for row in sorted(failures, key=lambda value: value["step_index"]):
            idx = row["step_index"]
            stored = db.execute("""SELECT step_type,status,has_subtrajectory,step_format,metadata,error_details
                FROM steps WHERE idx=?""", (idx,)).fetchone()
            require(stored is not None and stored[:4] == (132, 7, 0, 0)
                    and isinstance(stored[4], bytes) and isinstance(stored[5], bytes),
                    "native failed-tool source is unavailable")
            at = datetime.fromisoformat(row["created_at"])
            error = row.get("error")
            meta = select_fields(stored[4], {1, 3, 4})
            details = select_fields(stored[5], {2, 3})
            original = error.encode() if isinstance(error, str) else None
            require(at.utcoffset() is not None and int(at.timestamp()) == number(nested(meta, 1, {1}), 1)
                    and row.get("source") == "MODEL" and number(meta, 3) == 2 and original
                    and details.get(2) == [original] and details.get(3) == [original],
                    "native failed-tool error text is unavailable or changed")
            call = nested(meta, 4, {1, 2})
            require(len(call.get(1, [])) == len(call.get(2, [])) == 1, "native failed-tool call is unavailable")
            call_id, tool_name = bytes(call[1][0]), bytes(call[2][0])
            prior_user = max((key for key, step in snapshots.items()
                              if key < idx and step.get("type") == "USER_INPUT"), default=-1)
            matched = []
            for planner_idx, payload in db.execute("""SELECT idx,step_payload FROM steps
                WHERE idx>? AND idx<? AND step_type=15 AND status=3""", (prior_user, idx)):
                calls = nested(select_fields(payload, {20}), 20, {7}).get(7, ())
                for stored_call in calls:
                    fields = select_fields(stored_call, {1, 2})
                    if fields.get(1) == [call_id] and fields.get(2) == [tool_name]:
                        matched.append(planner_idx)
            require(len(matched) == 1 and any(call.get("name") == tool_name.decode()
                    for call in snapshots.get(matched[0], {}).get("tool_calls", [])),
                    "native failed-tool planner source is unavailable or changed")
            thread = f"{HOST}:{conversation}"
            messages.append({"message_uid": f"{thread}:{idx}:{digest(original)}", "role": "tool",
                             "content": error, "timestamp": at.timestamp(), "native_status": "ERROR",
                             "native_call_step": matched[0], "tool_name": tool_name.decode()})
    return messages


@dataclass(frozen=True)
class JournalSnapshot(Snapshot):
    # Position and reason only. Never use a placeholder or attachment URI as an original.
    gap_details: tuple = ()


def full_snapshot(full_path, conversation, step, input_digest, call_id, *, offer=None, allow_omitted=None, collect=True,
                  snapshots=None, cli_evidence=False):
    if snapshots is None:
        snapshots = read_native_journal(full_path)
    nsteps = max(snapshots, default=-1) + 1
    require(nsteps >= step, "full journal has not reached the current tool step")
    rows = [snapshots[idx] for idx in sorted(snapshots) if idx < step
            and snapshots[idx].get("type") in ("USER_INPUT", "PLANNER_RESPONSE")]
    users = [row for row in rows if row.get("type") == "USER_INPUT"]
    require(users and users[-1]["step_index"] < step, "current native input is unavailable")
    current = users[-1]
    text = user_text(current.get("content"))
    if text is None and current.get("media"):
        text = ""
    require(current.get("status") == "DONE" and not current.get("truncated_fields") and isinstance(text, str)
            and digest(text.encode()) == input_digest,
            "an exact native review input is required")
    manual = offer is None or offer.user_step != current["step_index"]
    if manual:
        cutoff = current["step_index"] + 1
    else:
        idle = getattr(offer, "idle", False)
        require(offer.input_digest == input_digest and offer.cutoff <= step
                and (offer.cutoff == current["step_index"] if idle else current["step_index"] < offer.cutoff),
                "invalid automatic review offer for this native turn")
        cutoff = offer.cutoff

    thread = f"{HOST}:{conversation}"
    turn = f"{thread}:{current['step_index']}"
    # A hole after the last known input could conceal a newer authorizing turn.
    tail = set(range(current["step_index"] + 1, step)).difference(snapshots)
    require(not tail or (allow_omitted and allow_omitted(conversation, tail)),
            "current native turn cannot be verified")
    if not collect:
        return Snapshot(thread, turn, call_id, "", HOST, [], 0, manual)
    missing = set(range(min(cutoff, current["step_index"]))).difference(snapshots)
    if missing and allow_omitted and allow_omitted(conversation, missing):
        missing.clear()
    gaps = [{"step": idx, "reason": "missing_step"} for idx in sorted(missing)]
    messages = []
    for row in rows:
        if row["step_index"] >= cutoff:
            break
        kind = row.get("type")
        idx = row["step_index"]
        role = "user" if kind == "USER_INPUT" else "assistant"
        content = row.get("content")
        truncated = row.get("truncated_fields") or ()
        media = row.get("media")
        has_media = isinstance(media, list) and bool(media)
        if role == "user":
            content = user_text(content)
        elif not content and not has_media and "content" not in truncated:
            continue  # A tool-only planner step has no reply to recover.
        if has_media and content is None:
            content = ""
        statuses = ("DONE", "ERROR") if role == "assistant" else ("DONE",)
        if (row.get("status") not in statuses or "content" in truncated
                or not isinstance(content, str) or not (content.strip() or has_media)
                or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]", content)):
            gaps.append({"step": idx, "role": role, "reason": "truncated" if "content" in truncated else "incomplete"})
            continue
        try:
            timestamp = datetime.fromisoformat(row.get("created_at"))
            if timestamp.utcoffset() is None:
                raise ValueError
            stamp = timestamp.timestamp()
        except (TypeError, ValueError, OverflowError, OSError):
            gaps.append({"step": idx, "role": role, "reason": "timestamp"})
            continue
        uid = f"{thread}:{row['step_index']}:{digest(content.encode())}"
        if has_media:
            images = all(isinstance(item, dict) and str(item.get("mime_type", "")).startswith("image/")
                         for item in media)
            gaps.append({"step": idx, "role": role, "reason": "image" if images else "media", "count": len(media)})
        messages.append({"message_uid": uid, "role": role, "content": content,
                         "timestamp": stamp,
                         **({"native_status": "ERROR"} if row.get("status") == "ERROR" else {})})
    if cli_evidence:
        messages.extend(cli_failed_tool_sources(full_path, conversation, snapshots, cutoff))
        messages.sort(key=lambda row: int(row["message_uid"].split(":")[2]))
    return JournalSnapshot(thread, turn, call_id, "", HOST, messages, len(gaps), manual, tuple(gaps))


def original_journal(brain, conversation, cli_brain=None):
    bases = [brain]
    if cli_brain is not None and cli_brain.is_dir() and cli_brain.resolve() == cli_brain:
        bases.append(cli_brain)
    paths = []
    for base in bases:
        logs = base / conversation / ".system_generated" / "logs"
        full = logs / "transcript_full.jsonl"
        if full.is_file() and full.resolve() == full and logs.resolve() == logs:
            paths.append(full)
    require(len(paths) == 1, "native Antigravity conversation journal unavailable or ambiguous")
    return paths[0]


def pressure_snapshot(artifact, offer, *, cli=None):
    conversation = artifact.name
    journal = original_journal(artifact.parent, conversation)
    snapshots = read_native_journal(journal)
    desktop = artifact.parent.parent
    def omitted(key, missing):
        if cli is None:
            return desktop_omitted_error_steps(key, missing, desktop=desktop)
        return cli_omitted_error_steps(key, missing, desktop=desktop, cli=cli)
    return full_snapshot(journal, conversation, offer.cutoff, offer.input_digest, "", offer=offer,
                         allow_omitted=omitted, snapshots=snapshots, cli_evidence=cli is not None)


def honor_frozen_envelopes(control, snap):
    from memory_core.host_ag import restore_prior_ids
    restore_prior_ids(control, snap, user_text)


class AntigravityHost:
    def __init__(self, db, brain, tool_names, *, review_verified=False):
        # The installed hook supplies this map. It is never taken from MCP arguments.
        require(set(tool_names.values()) <= OPERATIONS, "unexpected native tool mapping")
        self.db = db
        require(brain.name == "brain", "unexpected native journal directory")
        self.brain = native_data_root(brain.parent) / "brain"
        require(self.brain.is_dir() and self.brain.resolve(strict=True) == self.brain,
                "unexpected native journal root")
        self.logical_desktop = brain.parent
        cli = SETTINGS.get("cli_data")
        self.cli_brain = (native_data_root(Path(cli)) / "brain" if cli_configured(SETTINGS) else None)
        self.tool_names = dict(tool_names)
        self.review_verified = review_verified
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS antigravity_calls(
                token TEXT PRIMARY KEY, operation TEXT NOT NULL, arguments TEXT NOT NULL,
                conversation TEXT NOT NULL, step INTEGER NOT NULL, input_digest TEXT NOT NULL,
                expires REAL NOT NULL)""")

    def pre_tool(self, event):
        """Called only by the configured native PreToolUse entrypoint."""
        native_call = event.get("toolCall", {})
        operation = self.tool_names.get(native_call.get("name"))
        if operation is None:
            return {}
        arguments = native_arguments(native_call.get("args"))
        check_arguments(operation, arguments)
        require(operation == "status" or self.review_verified, "native review is not enabled")
        conversation = event["conversationId"]
        require(str(UUID(conversation)) == conversation, "invalid Antigravity conversation")
        full_path = original_journal(self.brain, conversation, self.cli_brain)
        check_journal(SETTINGS, full_path)
        step = event["stepIdx"]
        require(type(step) is int and 0 <= step < 2**31, "invalid Antigravity step")
        last_input = user_text(event.get("lastUserInput", ""))
        require(isinstance(last_input, str), "invalid Antigravity input")
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self.db:
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='antigravity_desktop_mc_calls'").fetchone():
                self.db.execute("DELETE FROM antigravity_desktop_mc_calls WHERE token IN (SELECT token FROM antigravity_calls WHERE expires<=?)", (now,))
            self.db.execute("DELETE FROM antigravity_calls WHERE expires <= ?", (now,))
            self.db.execute("INSERT INTO antigravity_calls VALUES (?,?,?,?,?,?,?)",
                            (digest(token.encode()), operation, digest(canonical(arguments).encode()),
                             conversation, step, digest(last_input.encode()), now + TTL))
            if operation != "status" and operation not in SCOPED_READS:
                if full_path.parents[3] == self.brain:
                    attach_desktop_call(self.db, event, digest(token.encode()), conversation,
                                        step, digest(last_input.encode()))
                else:
                    cli = cli_early()
                    artifact = cli.cli_artifact(event)
                    if artifact == full_path.parents[2] and registered_session(cli, conversation):
                        cli.attach_cli_call(self.db, artifact, digest(token.encode()),
                                            step, digest(last_input.encode()))
        return {"decision": "allow", "overwrite": {PROOF: token}}

    def dispatch(self, operation, arguments, control):
        """Strip the host proof before forwarding the original common call."""
        require(control.host == HOST, "unexpected Memory Control executor")
        require(operation == "status" or self.review_verified, "native review is not enabled")
        require(isinstance(arguments, dict), "invalid Antigravity call")
        args = native_arguments(arguments)
        token = args.pop(PROOF, None)
        check_arguments(operation, args)
        require(isinstance(token, str) and len(token) == 43 and token.isascii(),
                "native Antigravity call proof required")
        identity = digest(token.encode())
        with self.db:
            row = self.db.execute("""DELETE FROM antigravity_calls
                WHERE token=? AND operation=? AND arguments=? AND expires>?
                RETURNING conversation, step, input_digest""",
                (identity, operation, digest(canonical(args).encode()), time.time())).fetchone()
            offer = take_desktop_call(self.db, identity) if row and operation != "status" and operation not in SCOPED_READS else None
        require(row is not None, "native Antigravity call proof is invalid or expired")
        conversation, step, input_digest = row
        if SETTINGS.get("role_switch_at") is not None:
            check_journal(SETTINGS, original_journal(self.brain, conversation, self.cli_brain))
        if operation in SCOPED_READS:
            return mcp_common.dispatch(ROLE, operation, args, scope=f"{HOST}:{conversation}")
        terminal_turn = None

        def deliver(snap):
            if operation in mcp_common.WRITE_TOOLS:
                return mcp_common.dispatch(ROLE, operation, args,
                                            scope=f"{HOST}:{conversation}", call_id=f"{step}:{input_digest}")
            if operation == "prepare":
                honor_frozen_envelopes(control, snap)
            bound_args = prepare_arguments(args, offer if operation == "prepare" else None, snap)
            result = mc_call(operation, bound_args, lambda name, payload: control.call_bound(
                name, payload, snap, terminal_turn=terminal_turn))
            if operation == "status":
                from antigravity_receipt import desktop_receipt_pending, pending_message

                messages = []
                for receipt in result["batches"]:
                    if receipt.get("complete") and desktop_receipt_pending(self.db, receipt["batch"], receipts=control.db):
                        language = SETTINGS.get("language") or policy.load_policy().get("language", "zh")
                        message = pending_message(receipt["batch"], language)
                        receipt.update(desktop_receipt="pending", message=message)
                        messages.append(message)
                if messages:
                    result["display"] = "\n".join(messages)
            if args.get("finish_turn") and result.get("complete") is True and control.db.execute(
                    "SELECT 1 FROM mc21_review WHERE batch=?", (result["batch"],)).fetchone():
                from memory_core.review21 import receipt_text
                from antigravity_receipt import arm
                result["display"] = receipt_text(result, style=SETTINGS.get("receipt", "summary"),
                                                 language=SETTINGS.get("language", policy.load_policy().get("language", "zh")))
                arm(self.db, conversation, step, input_digest, self.brain, self.cli_brain, operation, result)
            return result
        if operation == "status":
            snap = Snapshot(f"{HOST}:{conversation}", "", identity, "", HOST, [], 0, False)
        else:
            full_path = original_journal(self.brain, conversation, self.cli_brain)
            cli = cli_early() if full_path.parents[3] != self.brain else None
            snapshots = read_native_journal(full_path)
            from antigravity_lifecycle import last_user_step

            user_step = last_user_step({idx: record for idx, record in snapshots.items() if idx < step})
            if user_step >= 0:
                terminal_turn = f"{HOST}:{conversation}:{user_step}"
            if cli is not None and registered_session(cli, conversation):
                require(cli.bound_owner(conversation), "the linked CLI session is no longer active")
            if cli is None:
                allow_omitted = lambda key, missing: desktop_omitted_error_steps(
                    key, missing, desktop=self.logical_desktop)
            else:
                allow_omitted = lambda key, missing: cli_omitted_error_steps(
                    key, missing, desktop=self.cli_brain.parent, cli=cli)
            snap = full_snapshot(full_path, conversation, step, input_digest, identity, offer=offer,
                                 allow_omitted=allow_omitted, collect=operation == "prepare",
                                 snapshots=snapshots, cli_evidence=cli is not None)
            if offer is not None and not snap.manual:
                prefix = (checkpoint_prefix() if cli is not None else
                              "desktop-idle" if offer.idle else "desktop-early")
                if isinstance(offer.checkpoint, int):
                    # Retain pre-upgrade tool calls for a previously prepared
                    # boundary. Other checkpoints get distinct immutable turns.
                    legacy = control.db.execute("""SELECT b.boundary FROM prepares p
                        JOIN batches b ON b.id=p.batch AND b.thread=p.thread
                        WHERE p.thread=? AND p.turn=?""", (snap.thread, snap.turn)).fetchone()
                    if offer.delivery or not legacy or legacy[0] != f"{prefix}:{offer.checkpoint}":
                        turn = f"{snap.turn}:{prefix}:{offer.checkpoint}:{offer.cutoff}"
                        if offer.delivery:
                            turn += f":retry:{offer.delivery}"
                        snap = replace(snap, turn=turn)
                if operation == "prepare":
                    honor_frozen_envelopes(control, snap)
                    bind_desktop_prepare(control, snap, offer, args, self.db, conversation, boundary_prefix=prefix)
        return deliver(snap)


def main():
    parser = argparse.ArgumentParser(description="Antigravity PreToolUse handler")
    parser.add_argument("--brain", type=Path, required=True)
    parser.add_argument("--grants", type=Path, required=True)
    parser.add_argument("--tool-names", type=json.loads, default={f"mcp_memory_control_{op}": op for op in OPERATIONS})
    parser.add_argument("--review-verified", action="store_true")
    options = parser.parse_args()
    try:
        event = json.load(sys.stdin.buffer)
        with closing(sqlite3.connect(options.grants, timeout=3)) as db:
            host = AntigravityHost(db, options.brain, options.tool_names,
                                   review_verified=options.review_verified)
            reply = host.pre_tool(event)
    except (AttributeError, KeyError, OSError, TypeError, ValueError, sqlite3.Error) as exc:
        reply = {"decision": "deny", "reason": OLD_CHAT if str(exc) == OLD_CHAT else "Native Antigravity binding is unavailable."}
    print(canonical(reply))


if __name__ == "__main__":
    main()
