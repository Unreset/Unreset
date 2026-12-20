"""Read the authenticated branch of the host-supplied transcript."""
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import time
from uuid import UUID


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def fingerprint(args):
    return digest(json.dumps(args, sort_keys=True, separators=(",",":"), ensure_ascii=False))


def _filesystem_path(path):
    if os.name != "nt" or path.drive.startswith("\\\\?\\"):
        return path
    if path.drive.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + str(path)[2:])
    return Path("\\\\?\\" + str(path))


def location(host, event, *, profile=None):
    sid = str(UUID(event["session_id"]))
    agent = event.get("agent_id")
    native_path = (event.get("agent_transcript_path") if agent else None) or event["transcript_path"]
    path = _filesystem_path(Path(native_path).absolute())
    projects = _filesystem_path(((profile or host / "profile") / "projects").absolute()).resolve()
    relative = path.relative_to(projects).parts
    primary = len(relative) == 2 and path.name == sid + ".jsonl"
    child = (len(relative) >= 4 and relative[1:3] == (sid, "subagents")
             and agent and path.name == f"agent-{agent}.jsonl")
    if path != path.resolve() or not (primary or child):
        raise ValueError("Expected a transcript in the bound Claude session")
    return sid, path


def compact_parent(row, nodes, prior):
    """Cross a segment only through an actual native link into the recorded foreground tree."""
    logical = row.get("logicalParentUuid")
    if logical in nodes:
        return logical
    metadata = row.get("compactMetadata") or {}
    segment = metadata.get("preservedSegment") or {}
    kept = metadata.get("preservedMessages") or {}
    ids = kept.get("uuids")
    if (isinstance(ids, list) and ids and all(isinstance(uid, str) and uid in nodes for uid in ids)
            and len(set(ids)) == len(ids) and segment.get("headUuid") == ids[0]
            and segment.get("tailUuid") == ids[-1] == prior
            and segment.get("anchorUuid") and segment["anchorUuid"] == kept.get("anchorUuid")
            and all(nodes[child][0] == parent for parent, child in zip(ids, ids[1:]))):
        return prior
    return None


def history(path, sid, db, *, turn=None, call=None, child=False, historical=False):
    nodes = {}
    tip = None
    tool_nodes = set()
    compact_anchors = {}
    compact_summaries = {}
    repeated_checkpoints = {}
    owner_prompts = set()
    # Native attachments can contain large API traces. Keep only the ancestry
    # and public message fields we actually need.
    with path.open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                raise ValueError("Claude transcript is still being flushed")
            row = json.loads(line)
            uid = row.get("uuid")
            if not uid or row.get("sessionId") != sid or (row.get("isSidechain") and not child):
                continue
            kind = row.get("type")
            if "parentUuid" not in row:
                continue
            msg = row.get("message", {})
            if not isinstance(msg, dict):
                msg = {}
            parent = row.get("parentUuid")
            if parent is None and kind == "system" and row.get("subtype") == "compact_boundary":
                parent = compact_parent(row, nodes, tip)
                segment = (row.get("compactMetadata") or {}).get("preservedSegment") or {}
                if parent and segment.get("tailUuid") == parent and segment.get("anchorUuid"):
                    compact_anchors[segment["anchorUuid"]] = uid, parent
            source = None
            gap = 0
            prompt = row.get("promptId")
            if kind == "user" and prompt and row.get("isCompactSummary") and uid in compact_anchors:
                compact_summaries[prompt] = compact_anchors[uid]
            if kind == "user" and prompt and row.get("repeatsCompactSummary") and prompt in compact_summaries:
                repeated_checkpoints[uid] = compact_summaries[prompt]
            if kind in ("user","assistant") and msg.get("role") == kind and not (
                    row.get("isMeta") or row.get("isCompactSummary") or row.get("isApiErrorMessage")):
                raw = msg.get("content", "")
                blocks = [{"type":"text","text":raw}] if isinstance(raw,str) else raw
                if not isinstance(blocks, list):
                    blocks, gap = [], 1
                if any(not isinstance(p, dict) or (p.get("type") == "text" and
                       not isinstance(p.get("text"), str)) for p in blocks):
                    gap = 1
                    blocks = [p for p in blocks if isinstance(p, dict)]
                parts = [p["text"] for p in blocks if p.get("type") == "text" and isinstance(p.get("text"), str)]
                content = "".join(parts)
                accepted = kind == "assistant"
                if call and accepted and any(p.get("type") == "tool_use" and p.get("id") == call for p in blocks):
                    tool_nodes.add(uid)
                # Claude carries the owner's promptId on tool_result rows too.
                # These are protocol messages, not missing owner utterances.
                tool_reply = any(p.get("type") == "tool_result" for p in blocks)
                if kind == "user" and (not tool_reply or
                        (parts and row.get("promptSource") and not row.get("sourceToolAssistantUUID"))):
                    prompt = prompt or uid
                    if historical:
                        owner_prompts.add(uid)
                    proof = db.execute("SELECT sha FROM prompts WHERE sid=? AND turn=?", (sid, prompt)).fetchone()
                    accepted = proof is None or proof[0] == digest(content)
                    if not accepted:
                        gap = 1
                if accepted and not gap:
                    media = [p["type"] for p in blocks if p.get("type") in ("image","document","audio")]
                    try:
                        stamp = datetime.fromisoformat(row.get("timestamp")).timestamp()
                    except (ValueError, TypeError, OverflowError, OSError):
                        stamp, gap = None, 1
                    if kind == "user" and not (content.strip() or media):
                        gap = 1
                    if not gap and (content or media):
                        source = dict(role=kind, content=content, platform_message_id=uid,
                                      message_uid=f"claude-code:{sid}:{uid}",
                                      timestamp=stamp)
                        if media:
                            source.update(attachment_count=len(media), attachment_types=media)
                            gap += 1
            nodes[uid] = parent, source, gap, prompt, row.get("subtype")
            tip = uid
    branch, seen = [], set()
    gaps = 0
    while tip:
        if tip in seen or tip not in nodes:
            gaps += 1
            break
        seen.add(tip)
        branch.append(tip)
        tip = nodes[tip][0]
    branch.reverse()
    matches = tool_nodes.intersection(seen)
    if call and len(matches) != 1:
        raise ValueError("Native Claude tool call is outside the active transcript branch")
    if matches:
        branch = branch[:branch.index(next(iter(matches))) + 1]
    rows, checkpoints, latest_input = [], [], None
    scanned, owner_turns = set(), {}
    for uid in branch:
        _, msg, missing, prompt, subtype = nodes[uid]
        if historical and latest_input == turn and uid in owner_prompts and prompt != turn:
            break
        if msg:
            if msg["role"] == "user":
                latest_input = prompt
                # A replay can serialize the same authenticated input under a fresh row UUID.
                # Separate submissions retain distinct prompt IDs, including identical typed text.
                prior = owner_turns.get(prompt)
                if prior is None:
                    owner_turns[prompt] = msg
                    rows.append(msg)
                elif (msg["content"], msg.get("attachment_types")) != (prior["content"], prior.get("attachment_types")):
                    gaps += 1
            else:
                rows.append(msg)
        if subtype == "compact_boundary":
            checkpoints.append(uid)
        elif uid in repeated_checkpoints:
            boundary, tail = repeated_checkpoints[uid]
            if tail in scanned and boundary not in checkpoints:
                checkpoints.append(boundary)
        scanned.add(uid)
        gaps += missing
    if turn and turn != latest_input:
        raise ValueError("Current user prompt has not reached the native transcript")
    return rows, gaps, list(reversed(checkpoints))


def flushed(path, sid, db, turn, call=None, *, child=False):
    for attempt in range(6):
        try:
            return history(path, sid, db, turn=turn, call=call, child=child)
        except (FileNotFoundError, ValueError):
            if attempt == 5:
                raise
            time.sleep(0.12)


def last_usage(path,sid):
    """Read recent native assistant usage without loading an entire transcript."""
    with path.open("rb") as stream:
        stream.seek(0,2)
        end = stream.tell()
        tail = b""
        while end:
            start = max(0,end-65536)
            stream.seek(start)
            parts = (stream.read(end-start) + tail).split(b"\n")
            tail = parts.pop(0) if start else b""
            for line in reversed(parts):
                if not line:
                    continue
                item = json.loads(line)
                if item.get("sessionId") != sid or item.get("isSidechain"):
                    continue
                if item.get("subtype") == "compact_boundary":
                    return None
                if item.get("type") == "assistant" and not item.get("isApiErrorMessage"):
                    usage = item.get("message",{}).get("usage")
                    if isinstance(usage,dict) and isinstance(usage.get("input_tokens"),int):
                        return sum(usage.get(key,0) for key in
                                   ("input_tokens","cache_read_input_tokens","cache_creation_input_tokens"))
            end = start
