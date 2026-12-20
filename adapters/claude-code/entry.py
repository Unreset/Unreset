"""Claude native hooks and per-launch MCP dispatch for Memory Core."""
from contextlib import contextmanager
import json
import os
from pathlib import Path

import sys
import time
from uuid import UUID

PROMPTS = json.loads(Path(__file__).with_name("prompts.json").read_bytes())

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(HERE), str(ROOT / "core/src")]
from native_session import digest, fingerprint, flushed, history, last_usage, location
from memory_core import hot, mcp_common, policy
from memory_core.hindsight_client import auto_recall
from memory_core import host_claude as cycles
from memory_core.host_review import bind_review, finalize_turns

from memory_core.review import open_control
from memory_core.review_turns import finish_turn

HOST = Path(sys.argv[1]).resolve()
BIND = json.loads((HOST / "memory-core-binding.json").read_bytes())
if Path(BIND["root"]).resolve() != ROOT:
    raise ValueError("Claude profile belongs to a different installation")
ROLE = BIND["role"]
CAPS = policy.resolve_role(ROLE)["capabilities"]
STATE = ROOT / "core/state/claude-code" / ROLE
STATE.mkdir(parents=True, exist_ok=True)
DESKTOP = sys.argv[3:] == ["--desktop"]
# Desktop starts both processes itself. The native call ID, session, turn,
# arguments and transcript remain bound by the same ledger as the CLI.
RUN = ("desktop-" + digest(str(HOST))) if DESKTOP else UUID(os.environ["MC_CLAUDE_RUN"]).hex
PROFILE = (Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
           if DESKTOP else HOST / "profile")
PREFIX = "mcp__memory_core__"
NOTICE = PROMPTS["notice"]


def ledger():
    return cycles.ledger(STATE)


def record(db, sid, event, detail=""):
    db.execute("INSERT INTO events VALUES(?,?,?,?)",(time.time(),sid,event,detail))
    db.commit()


@contextmanager
def control():
    with open_control("claude-code", ROLE, STATE, remote=False) as ctl:
        bind_review(ctl, ROLE)
        yield ctl


def reconcile(db, sid, path):
    return cycles.reconcile(db, sid, path, history)


def rotation(db, sid, path, force=False, idle_before=None):
    return cycles.rotation(db, sid, path, history, control, BIND.get("watermark") is True,
                           CAPS, force=force, idle_before=idle_before)


def context(event, text):
    return {"hookSpecificOutput":{"hookEventName":event,"additionalContext":text}} if text else {}


def review_ledger():
    return STATE / policy.load_policy()["review_hosts"]["claude-code"]["ledger"]


def mark_turn(db, sid, turn, outcome):
    if "review" not in CAPS or not isinstance(turn, str):
        return
    path = review_ledger()
    if path.is_file() and db.execute(
            "SELECT 1 FROM prompts WHERE sid=? AND turn=?", (sid, turn)).fetchone():
        finish_turn(path, sid, turn, outcome)


def reconcile_exit(db, *, session=None, interrupted=False):
    if "review" not in CAPS:
        return
    path = review_ledger()
    if not path.is_file():
        return
    outcome = "interrupted" if interrupted else "unknown"
    rows = db.execute("SELECT sid,turn FROM run_prompts WHERE run=?", (RUN,))
    finalize_turns(path, ((sid, turn, outcome) for sid, turn in rows), thread=session)


def hook(db, e):
    name = e["hook_event_name"]
    tool_event = name in ("PreToolUse", "PostToolUse", "PostToolUseFailure")
    if e.get("agent_id") and not tool_event:
        return {}
    sid,path = location(HOST, e, profile=PROFILE)
    turn = e.get("prompt_id")
    if name == "SessionStart":
        cycle = reconcile(db,sid,path)
        text = (HERE / "instructions.md").read_text("utf-8")
        if "hot_read" in CAPS:
            text += "\n\n" + hot.opening_text(ROLE)
        if cycle and cycle["phase"] == "review":
            text += "\n" + NOTICE + cycle["batch"]
        record(db,sid,name,e.get("source",""))
        return context(name,text)
    if name == "UserPromptSubmit":
        turn = str(UUID(turn))
        db.execute("UPDATE requests SET used=1 WHERE run=? AND sid=? AND path=? AND turn<>?",
                   (RUN, sid, str(path), turn))
        db.execute("INSERT OR IGNORE INTO prompts VALUES(?,?,?)",(sid,turn,digest(e["prompt"])))
        db.execute("INSERT OR REPLACE INTO run_prompts VALUES(?,?,?)", (RUN, sid, turn))
        db.commit()
        text = auto_recall(ROLE,e["prompt"],event_host="claude-code",event_binding=HOST) if "recall" in CAPS else ""
        record(db,sid,name,"recall_hit" if text else "no_recall_context")
        cycle = rotation(db,sid,path) if BIND.get("watermark") is True else reconcile(db,sid,path)
        if cycle and cycle["phase"] in ("review","manual_pending"):
            text += "\n" + NOTICE + cycle["batch"]
        return context(name,text)
    if name in ("StopFailure", "SessionEnd"):
        if name == "StopFailure":
            mark_turn(db, sid, turn, "interrupted")
        else:
            reconcile_exit(db, session=sid)
        record(db, sid, name)
        if (name == "SessionEnd" and not DESKTOP and BIND.get("idle") is True
                and "review" in CAPS and not os.environ.get("MC_CLAUDE_IDLE")):
            import idle
            idle.closed(db, HOST, RUN, sid, path, e.get("cwd"))
        return {}
    if tool_event:
        call = e["tool_use_id"]
        tool = e["tool_name"].removeprefix(PREFIX)
        if name == "PreToolUse":
            db.execute("INSERT OR IGNORE INTO requests VALUES(?,?,?,?,?,?,?,?,0)",
                       (RUN,sid,turn,call,tool,fingerprint(e["tool_input"]),str(path),time.time()))
        else:
            db.execute("UPDATE requests SET used=1 WHERE run=? AND call=?",(RUN,call))
        record(db,sid,name,tool)
        if name == "PostToolUse" and tool in ("prepare", "submit") and e["tool_input"].get("finish_turn") is True:
            receipt = db.execute(
                "SELECT * FROM program_receipts WHERE run=? AND call=? AND sid=?",
                (RUN, call, sid)).fetchone()
            if receipt:
                finish_turn(review_ledger(), receipt["thread"], receipt["turn"], "program_finished")
                record(db, sid, "program_finished", call)
                return {"continue": False, "stopReason": receipt["display"]}
        return {}
    if name == "Stop" and turn and db.execute(
            "SELECT 1 FROM program_receipts JOIN events ON events.detail=program_receipts.call "
            "AND events.sid=program_receipts.sid AND events.event='program_finished' "
            "WHERE run=? AND program_receipts.sid=? AND turn=?", (RUN, sid, turn)).fetchone():
        return {}
    if name == "PostCompact":
        if e.get("compact_summary"):
            cycles.seal(db,sid,"postcompact:" + digest(e["compact_summary"]))
        record(db,sid,name,e.get("trigger",""))
        return {}
    if name in ("Stop", "PreCompact") and BIND.get("watermark") is not True:
        if name == "Stop":
            mark_turn(db, sid, turn, "normal")
        record(db,sid,name)
        return {}
    if name == "Stop" and path.is_file():
        window = os.environ.get("MC_CLAUDE_WINDOW","")
        sample = db.execute("SELECT window FROM samples WHERE sid=?",(sid,)).fetchone()
        size = int(window) if window else (sample[0] if sample else None)
        tokens = last_usage(path,sid)
        if size and tokens is not None:
            db.execute("INSERT OR REPLACE INTO samples VALUES(?,?,?)",(sid,100*tokens/size,size))
            db.commit()
    cycle = rotation(db,sid,path,force=name == "PreCompact")
    record(db,sid,name,cycle["phase"] if cycle else "")
    if cycle and cycle["phase"] in ("review","manual_pending"):
        if name == "Stop" and not e.get("stop_hook_active"):
            return {"decision":"block","reason":NOTICE + cycle["batch"]}
    if name == "Stop":
        mark_turn(db, sid, turn, "normal")
    if name == "PreCompact" and cycle and cycle["phase"] in ("review","ready","compacting") and "boundary" in cycle.keys():
        _,_,checkpoints = history(path,sid,db)
        db.execute("UPDATE cycles SET phase='compacting',prior=? WHERE sid=? AND boundary=?",
                   (checkpoints[0] if checkpoints else None,sid,cycle["boundary"]))
    return {}


def statusline(db,e):
    sid,path = location(HOST, e, profile=PROFILE)
    window = e["context_window"]
    used = window.get("used_percentage")
    usage = window.get("current_usage")
    size = window.get("context_window_size")
    configured = os.environ.get("MC_CLAUDE_WINDOW","")
    if configured and isinstance(size,int):
        size = min(size,int(configured))
    if isinstance(usage,dict) and isinstance(size,int) and size > 0:
        fields = ("input_tokens","cache_creation_input_tokens","cache_read_input_tokens")
        counts = [usage.get(k,0) for k in fields]
        if all(type(n) is int and n >= 0 for n in counts):
            used = 100 * sum(counts) / size
    if isinstance(used,(float,int)) and 0 <= used <= 100:
        db.execute("INSERT OR REPLACE INTO samples VALUES(?,?,?)",(sid,used,size))
        db.commit()
        cycle = rotation(db,sid,path)
        phase = " | MC " + cycle["phase"] if cycle else ""
        print(f"{ROLE} | {used:.1f}%{phase}")


def invoke(name,args):
    with ledger() as db:
        r = cycles.claim_request(db, RUN, name, fingerprint(args))
        sid = r["sid"]
        if name in mcp_common.SPECS or name in mcp_common.MAINTENANCE_TOOLS or name in mcp_common.RECALL_TOOLS:
            return mcp_common.dispatch(ROLE,name,args,scope="claude-code:" + sid,call_id=r["call"])
        path = Path(r["path"])
        child = path.name != sid + ".jsonl"
        cycle = None if child else reconcile(db,sid,path)
        if name == "rotation_status":
            latest = db.execute("SELECT * FROM cycles WHERE sid=? ORDER BY rowid DESC LIMIT 1",(sid,)).fetchone()
            sample = db.execute("SELECT used,window FROM samples WHERE sid=?",(sid,)).fetchone()
            return {"cycle":dict(latest) if latest else None,"context":dict(sample) if sample else None}
        rows, gaps = [], 0
        turn = r["turn"]
        has_prompt = not child and db.execute("SELECT 1 FROM prompts WHERE sid=? AND turn=?", (sid, turn)).fetchone()
        if name != "status" and not has_prompt:
            rows, gaps, _ = flushed(path, sid, db, None, r["call"], child=child)
            latest = next((row for row in reversed(rows) if row["role"] == "user"), None)
            turn = latest["platform_message_id"] if latest else path.stem
        thread = f"{sid}:{path.stem}" if child else sid
        with control() as ctl:
            return cycles.dispatch(ctl, db, RUN, name, args, r, thread, turn, sid, cycle,
                                   rows, gaps, has_prompt, flushed, path, child,
                                   BIND.get("receipt", "summary"))


def main():
    if sys.argv[2] == "mcp":
        from server import serve
        import anyio
        anyio.run(serve, ROLE, CAPS, invoke)
        return
    if sys.argv[2] == "process-exit":
        if "review" in CAPS and (STATE / "host.sqlite3").is_file():
            with ledger() as db:
                reconcile_exit(db, interrupted=sys.argv[3] != "0")
                if BIND.get("idle") is True and not os.environ.get("MC_CLAUDE_IDLE"):
                    import idle
                    idle.exited(db, HOST, RUN, sys.argv[3] == "0")
        return
    e = json.load(sys.stdin.buffer)
    try:
        with ledger() as db:
            if sys.argv[2] == "statusline":
                statusline(db,e)
            else:
                result = hook(db,e)
                if result:
                    print(json.dumps(result,ensure_ascii=True))
    except Exception as error:
        # Avoid exposing local sources or credentials to diagnostics.
        with ledger() as db:
            record(db,e.get("session_id",""),"failure",e.get("hook_event_name","statusline")+":"+type(error).__name__)
        print("Memory Core: " + type(error).__name__ + " (" + e.get("hook_event_name","statusline") + ")",
              file=sys.stderr)
        sys.exit(2 if e.get("hook_event_name") == "PreToolUse" else 1)


if __name__ == "__main__":
    main()
