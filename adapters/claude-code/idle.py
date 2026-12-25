"""Wake only completed, closed CLI sessions. Use a private copy of the native branch."""
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import time
import sqlite3
from uuid import uuid4


def table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS idle_cli(
        host TEXT, sid TEXT, run TEXT, stop REAL, ended INTEGER, path TEXT,
        cwd TEXT, binding TEXT, stamp INTEGER, size INTEGER, ready INTEGER,
        PRIMARY KEY(host,sid))""")


def binding(host):
    return sha256((host / "provider.json").read_bytes() +
                  (host / "memory-core-binding.json").read_bytes()).hexdigest()


def closed(db, host, run, sid, path, cwd):
    table(db)
    if not cwd or not path.is_file() or not db.execute(
            "SELECT 1 FROM run_prompts WHERE run=? AND sid=?", (run, sid)).fetchone():
        return
    last = db.execute("SELECT rowid,event,stamp FROM events WHERE sid=? ORDER BY rowid DESC LIMIT 2",
                      (sid,)).fetchall()
    if len(last) < 2 or last[0][1] != "SessionEnd" or last[1][1] != "Stop":
        return
    db.execute("INSERT OR REPLACE INTO idle_cli VALUES(?,?,?,?,?,?,?,?,0,0,0)",
               (str(host), sid, run, last[1][2], last[0][0], str(path), cwd, binding(host)))


def paused(host):
    return (host/"idle-paused").is_file()


def launch_wait(host):
    env=dict(os.environ,MC_CLAUDE_RUN=uuid4().hex)
    subprocess.Popen([sys.executable,"-IB",str(Path(__file__).resolve()),str(host),"wait"],
                     stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                     cwd=host,env=env,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),
                     start_new_session=os.name!="nt")


def manage(root,host,role,action):
    host=Path(host).resolve()
    binding_file=host/"memory-core-binding.json"
    cfg=json.loads(binding_file.read_bytes())
    if Path(cfg["root"]).resolve()!=root.resolve() or cfg["role"]!=role:
        raise ValueError("Claude profile belongs to another installation or role")
    marker=host/"idle-paused"
    originally_paused=marker.is_file()
    if action in ("pause","cancel"):
        marker.touch(exist_ok=True)
    elif action=="resume":
        marker.unlink(missing_ok=True)
    elif action!="status":
        raise ValueError("Unknown idle-review action")
    ledger=root/"core/state/claude-code"/role/"host.sqlite3"
    pending=0
    failure=""
    if ledger.is_file():
        with closing(sqlite3.connect(ledger,timeout=15)) as db, db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='idle_cli'").fetchone():
                if action=="cancel":
                    db.execute("DELETE FROM idle_cli WHERE host=?",(str(host),))
                pending=db.execute("SELECT count(*) FROM idle_cli WHERE host=?",(str(host),)).fetchone()[0]
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
                    row=db.execute("SELECT e.detail FROM events e JOIN idle_cli i ON i.sid=e.sid WHERE i.host=? AND e.event='IdleFailure' ORDER BY e.rowid DESC LIMIT 1",(str(host),)).fetchone()
                    failure=row[0] if row else ""
    if action=="cancel" and not originally_paused:
        marker.unlink(missing_ok=True)
    # The host-specific log survives a completed or cancelled waiting task.
    if not failure and (host/"idle-review.log").is_file():
        with (host/"idle-review.log").open("rb") as log:
            log.seek(max(0,log.seek(0,2)-8192))
            lines=log.read().decode("utf-8","replace").splitlines()
        last=next((line for line in reversed(lines) if " IdleFailure " in line),"")
        if last:
            fields=last.split(" IdleFailure ",1)[1].split()
            failure=fields[1] if len(fields)>1 else ""
    if action=="resume" and pending and cfg.get("idle") is True:
        launch_wait(host)
    return {"pending":pending,"paused":paused(host),"enabled":cfg.get("idle") is True,"failure":failure}


def exited(db, host, run, ok):
    table(db)
    if ok:
        for row in db.execute("SELECT sid,path FROM idle_cli WHERE host=? AND run=?", (str(host), run)).fetchall():
            path = Path(row["path"])
            if path.is_file():
                stat = path.stat()
                db.execute("UPDATE idle_cli SET stamp=?,size=?,ready=1 WHERE host=? AND run=? AND sid=?",
                           (stat.st_mtime_ns, stat.st_size, str(host), run, row["sid"]))
    else:
        db.execute("DELETE FROM idle_cli WHERE host=? AND run=?", (str(host), run))
    db.commit()
    if not paused(host) and db.execute("SELECT 1 FROM idle_cli WHERE host=? AND ready=1", (str(host),)).fetchone():
        launch_wait(host)


def current(c, db, row, retry=False):
    path = Path(row["path"])
    if not path.is_file() or not Path(row["cwd"]).is_dir():
        return False
    stat = path.stat()
    last = db.execute("SELECT rowid,event FROM events WHERE sid=? AND event!='IdleFailure' "
                      "ORDER BY rowid DESC LIMIT 1", (row["sid"],)).fetchone()
    # The isolated review runs on a transcript copy but emits hooks under
    # the same session id. Its SessionEnd must not invalidate a frozen batch.
    cycle = c.cycles.active(db, row["sid"])
    if (row["binding"] != binding(c.HOST) or row["stamp"] != stat.st_mtime_ns
            or row["size"] != stat.st_size or not last):
        return False
    if last[0] == row["ended"]:
        return True
    if not cycle or not cycle["boundary"].startswith("claude-idle:"):
        return False
    # A crashed shadow may not emit SessionEnd. Keep its original task until
    # explicit retry after the user has closed the session, or a final receipt.
    if last[1] != "SessionEnd" and not retry:
        if receipt(c, db, row["sid"], cycle):
            return False
        raise ReceiptPending()
    return True


class ReceiptPending(Exception):
    pass


def receipt(c, db, sid, cycle):
    """Only a confirmed, unsubmitted original batch can authorize a launch."""
    from memory_core.native import Snapshot
    batch = cycle["batch"]
    snap = Snapshot(sid, cycle["boundary"], "idle-status", "", "claude-code", [], 0, False)
    with c.control() as ctl:
        status = ctl.call_bound("status", {"batch": batch}, snap)["batches"][0]
        if status.get("batch") != batch or status.get("boundary") != cycle["boundary"]:
            raise ReceiptPending()
        if status.get("complete") is True:
            db.execute("UPDATE cycles SET phase='sealed' WHERE sid=? AND batch=? AND phase='review'",
                       (sid, batch))
            db.commit()
            return True
        if (status.get("complete") is not False or status.get("remote") != "unsubmitted"
                or ctl.batch(batch)["payload"] is not None):
            raise ReceiptPending()
    return False


def recover_cycle(c, db, row, path):
    """Recover a prepare committed by Core before the host recorded its cycle."""
    sid = row["sid"]
    cycle = c.cycles.active(db, sid)
    if cycle:
        return cycle
    rows, _, _ = c.history(path, sid, db)
    last = next((r for r in reversed(rows) if r["timestamp"] <= row["stop"]), None)
    if last:
        boundary = "claude-idle:" + last["message_uid"]
        with c.control() as ctl:
            prior = ctl.db.execute("SELECT id FROM batches WHERE thread=? AND boundary=? "
                                   "AND trigger='scheduled'", (sid, boundary)).fetchone()
        if prior:
            db.execute("INSERT OR IGNORE INTO cycles VALUES(?,?,?,'review',NULL,NULL)",
                       (sid, boundary, prior[0]))
            db.commit()
            return c.cycles.active(db, sid)
    return c.cycles.rotation(db, sid, path, c.history, c.control, False, c.CAPS, idle_before=row["stop"])


def resume(c, db, row, retry=False):
    import launch
    sid, path = row["sid"], Path(row["path"])
    if not current(c, db, row, retry):
        return
    cycle = recover_cycle(c, db, row, path)
    if not cycle or cycle["phase"] != "review" or not cycle["boundary"].startswith("claude-idle:"):
        return
    if receipt(c, db, sid, cycle):
        return
    model = None
    with path.open("rb") as stream:
        for line in stream:
            item = json.loads(line)
            if item.get("type") == "assistant" and not item.get("isSidechain") and item.get("sessionId") == sid:
                model = item["message"].get("model")
    if not model or model.startswith("<"):
        raise ValueError("Missing assistant model")
    with tempfile.TemporaryDirectory(dir=c.HOST, prefix="idle-") as temp:
        shadow = Path(temp)
        target = shadow / "profile/projects" / path.parent.name / path.name
        target.parent.mkdir(parents=True)
        target.write_bytes(path.read_bytes())
        for name in ("memory-settings.json", "memory-mcp.json"):
            settings = json.loads((c.HOST / name).read_bytes())
            # Replace the exact profile argument after decoding escaped Unicode and Windows paths.
            groups = [settings["mcpServers"]["memory_core"]] if name == "memory-mcp.json" else [
                hook for entries in settings["hooks"].values() for group in entries for hook in group["hooks"]]
            for hook in groups:
                args = hook.get("args", [])
                for i, arg in enumerate(args):
                    if arg in (str(c.HOST), c.HOST.as_posix()):
                        args[i] = shadow.as_posix()
            settings.pop("statusLine", None)
            (shadow / name).write_text(json.dumps(settings), "utf-8")
        # This isolated review must not arm another timer or trigger compaction.
        (shadow / "memory-core-binding.json").write_text(json.dumps(dict(c.BIND, idle=False, watermark=False)), "utf-8")

        class Profile:
            def __truediv__(self, name):
                return (c.HOST if name == "provider.json" else shadow) / name

            def __str__(self):
                return str(shadow)

        if paused(c.HOST):
            raise ReceiptPending()
        if not db.execute("SELECT 1 FROM idle_cli WHERE host=? AND sid=? AND ended=? AND run=?",
                          (str(c.HOST),row["sid"],row["ended"],row["run"])).fetchone():
            return
        if not current(c, db, row, retry):
            return
        tools = ",".join(c.PREFIX + name for name in ("prepare", "submit", "status", "source"))
        os.environ["MC_CLAUDE_IDLE"] = sid
        try:
            try:
                code = launch.main(Profile(), ["--workdir", row["cwd"], "-p", "--resume", sid, "--model", model,
                                              "--tools", "Read", "--allowedTools", tools, "--", c.NOTICE + cycle["batch"]])
            except Exception:
                if receipt(c, db, sid, cycle):
                    return
                raise
            if not receipt(c, db, sid, cycle):
                if code:
                    raise ChildProcessError("Claude exited without a receipt")
                raise ReceiptPending()
        finally:
            os.environ.pop("MC_CLAUDE_IDLE", None)


def wait(c, *, retry=False):
    # At most one sleeper per profile, stopped as soon as its queue is empty.
    initial = binding(c.HOST)
    import msvcrt
    with (c.HOST / "idle.lock").open("a+b") as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            if retry:
                print("Unreset idle: a worker is already running.", file=sys.stderr)
                return 1
            return
        failed = set()
        while not paused(c.HOST) and binding(c.HOST) == initial and c.BIND.get("idle") is True:
            with c.ledger() as db:
                table(db)
                row = next((r for r in db.execute("SELECT * FROM idle_cli WHERE host=? AND ready=1 ORDER BY stop",
                                                  (str(c.HOST),)) if (r["sid"], r["ended"]) not in failed), None)
                if not row:
                    return int(bool(failed))
                seconds = c.policy.load_policy()["automatic_review"]["idle_seconds"]
                if type(seconds) is not int or seconds < 1:
                    return
                delay = row["stop"] + seconds - time.time()
                if delay <= 0:
                    if paused(c.HOST):
                        return
                    try:
                        resume(c, db, row, retry=retry)
                    except Exception as exc:
                        db.rollback()
                        failed.add((row["sid"], row["ended"]))
                        cycle = c.cycles.active(db, row["sid"])
                        batch = cycle["batch"] if cycle else "-"
                        detail = type(exc).__name__ + " batch=" + batch
                        c.record(db, row["sid"], "IdleFailure", detail)
                        with (c.HOST / "idle-review.log").open("a", encoding="utf-8") as log:
                            print(time.strftime("%Y-%m-%d %H:%M:%S"), "IdleFailure", row["sid"], detail,
                                  "Check the original receipt. Retry with --unreset-idle-retry.", file=log)
                        print("Unreset idle: " + detail, file=sys.stderr)
                    else:
                        db.execute("DELETE FROM idle_cli WHERE host=? AND sid=? AND ended=? AND run=?",
                                   (str(c.HOST), row["sid"], row["ended"], row["run"]))
                    continue
            if retry:
                return int(bool(failed))
            time.sleep(min(1, delay))


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    if sys.argv[2] in ("status","pause","resume","cancel"):
        host=Path(sys.argv[1]).resolve()
        cfg=json.loads((host/"memory-core-binding.json").read_bytes())
        root=Path(__file__).resolve().parents[2]
        print(json.dumps(manage(root,host,cfg["role"],sys.argv[2])))
    else:
        import entry
        sys.exit(wait(entry, retry=sys.argv[2] == "retry"))

