"""Gemini Web host for the shared Memory Control 2.1 state machine."""
import asyncio
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import time

if __name__ != "__main__":
    from .role_rotation import current_conversation
    from .native_review_source import SourceLedger, reply_body as source_reply


DAILY_OPERATIONS = {
    "recall": "recall", "search_history": "search_history", "read_document": "read_document",
    "save_fact": "save_fact", "get_fact": "get_fact", "correct_fact": "correct_fact",
    "group_entities": "group_entities",
    "get_observation": "get_observation", "retire_observation": "retire_observation",
}
FINAL_START = "GEMINI_MC21_FINAL"
FINAL_END = "GEMINI_MC21_END"
BATCH = re.compile(r"[0-9a-f]{64}")
HANDLE = re.compile(r"[A-Za-z0-9_-]{43}")
MAX_FRAME = 512 * 1024
FENCE = chr(96) * 3
REVIEW_FENCES = (FENCE, FENCE + "text", FENCE + "json")
logger = logging.getLogger(__name__)


def split_final_detail(text):
    """Extract the terminal envelope, including when Gemini renders a code block."""
    text = text.replace("\r\n", "\n")
    answer, marker, tail = text.partition("\n" + FINAL_START + "\n")
    if not marker and text.startswith(FINAL_START + "\n"):
        answer, marker, tail = "", FINAL_START, text[len(FINAL_START) + 1:]
    if not marker:
        return text, None, None
    raw, end, suffix = tail.partition("\n" + FINAL_END)
    if answer.rstrip().endswith(REVIEW_FENCES):
        answer = answer.rstrip().rpartition("\n")[0]
    if not end or suffix.strip() not in {"", FENCE} or len(raw) > 262144:
        return answer.rstrip(), None, None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        # Message is parser-defined, never include raw JSON or surrounding user text.
        # Recover only if the original batch can be proven as a complete,
        # first top-level JSON member before the malformed part. Never infer
        # a batch from a string buried inside the user's payload.
        match = re.match(r'\s*\{\s*"batch"\s*:\s*"([0-9a-f]{64})"\s*[,}]', raw)
        error = {"kind": "invalid_json", "line": exc.lineno, "column": exc.colno,
                 "reason": "invalid_escape" if exc.msg.startswith("Invalid " + chr(92)) else "syntax"}
        if match and match.end() <= exc.pos:
            error["batch"] = match.group(1)
        return answer.rstrip(), None, error
    except ValueError:
        return answer.rstrip(), None, None
    if not (isinstance(data, dict) and {"batch", "payload"} <= data.keys() <= {"batch", "payload", "finish_turn"}
            and type(data.get("finish_turn", False)) is bool
            and isinstance(data["batch"], str) and BATCH.fullmatch(data["batch"])
            and isinstance(data["payload"], dict)):
        return answer.rstrip(), None, None
    return answer.rstrip(), data, None


def split_final(text):
    answer, draft, _error = split_final_detail(text)
    return answer, draft


def final_error_text(error):
    if (not isinstance(error, dict) or error.get("kind") != "invalid_json"
            or type(error.get("line")) is not int or type(error.get("column")) is not int):
        return ""
    reason = "invalid escape" if error.get("reason") == "invalid_escape" else "syntax"
    return "JSON syntax error (%s) at line %d, column %d (envelope JSON only)." % (
        reason, error["line"], error["column"])


def stream_reply(text):
    """Release ordinary text while holding a possible terminal envelope."""
    text = text.replace("\r\n", "\n").rstrip("\r")
    if "\n" + FINAL_START + "\n" in text or text.startswith(FINAL_START + "\n"):
        return split_final(text)[0]

    before, _, line = text.rpartition("\n")
    if FINAL_START.startswith(line):
        text = before
    text = text.rstrip()
    before, _, line = text.rpartition("\n")
    if any(fence.startswith(line.strip()) for fence in REVIEW_FENCES):
        return before.rstrip()
    return text


def prompt_for(handle, *, boundary=None, resume_batch=None, language="zh", scheduled=False, final_error=None):
    prompt = f"\n\n[mc21:{handle}]"
    if resume_batch:
        message = final_error_text(final_error)
        if message:
            prompt += ("\n" + message + " Call prepare for the original batch first and verify its state. "
                       "Only correct the original terminal JSON when it is still awaiting a draft. "
                       "Preserve every field and original meaning, encode backslashes using standard "
                       "JSON escaping, and do not start a new batch.")
        hint = (f"Original review batch: {resume_batch}. If continuing the review, use prepare with this batch."
                if language == "en" else f"原整理批次 {resume_batch}。需要续办时，用 prepare 选择该批。")
        return prompt + "\n" + hint
    if boundary and scheduled:
        reason = "idle threshold" if boundary.startswith("gemini-web:idle:") else "context waterline"
        return prompt + (f"\nThe {reason} was reached. Use the memory-core-web-cli Skill to complete this review now."
                         if language == "en" else "\n已达到自动整理条件。请使用 memory-core-web-cli 技能完成本批。")
    return prompt + ("\nUse the memory-core-web-cli Skill and this ticket for review or status."
                     if language == "en" else "\n记忆整理及状态查询使用 memory-core-web-cli 技能和本轮票据。")


def callback_args(obj):
    if not isinstance(obj, dict):
        raise ValueError("Invalid Memory Control operation")
    op = obj.get("op")
    args = {key: value for key, value in obj.items() if key != "op"}
    if isinstance(op, str) and op in DAILY_OPERATIONS:
        return op, args
    if op in ("prepare", "status") and args.keys() <= (
            {"query", "batch", "submission_intent", "finish_turn"} if op == "prepare" else {"batch"}):
        if type(args.get("finish_turn", False)) is not bool:
            raise ValueError("finish_turn must be a boolean")
        if "batch" in args and (not isinstance(args["batch"], str) or not BATCH.fullmatch(args["batch"])):
            raise ValueError("batch must be a Memory Control receipt ID")
        if "query" in args:
            if not isinstance(args["query"], str) or not 0 < len(args["query"].strip()) <= 4000:
                raise ValueError("query must be nonblank text up to 4000 characters")
            args["query"] = args["query"].strip()
        if args.get("submission_intent") not in (None, "wait_for_confirmation", "submit_this_turn"):
            raise ValueError("submission_intent must select waiting or submitting this turn")
        return op, args
    if op == "source":
        # The bridge runs in its own runtime. Core validates the same fields again in run_core.
        page_bounds = {"offset": (0, None), "limit": (1, 25),
                       "char_offset": (0, None), "max_chars": (1, 40000)}
        if args and args.keys() <= page_bounds.keys():
            if all(type(value) is int and value >= page_bounds[key][0]
                   and (page_bounds[key][1] is None or value <= page_bounds[key][1])
                   for key, value in args.items()):
                return op, args
            raise ValueError("Invalid source page cursor")
        if args == {"index": True} and args["index"] is True:
            return op, args
        if set(args) == {"uid"} and isinstance(args["uid"], str) and 0 < len(args["uid"]) <= 64:
            return op, args
        for key, maximum in (("uids", 128), ("history", 64)):
            if (set(args) == {key} and isinstance(args[key], list) and 0 < len(args[key]) <= maximum
                    and all(isinstance(value, str) and 0 < len(value) <= 64 for value in args[key])):
                return op, args
    raise ValueError("Invalid Memory Control operation")


@dataclass
class ReviewTurn:
    browser: object
    epoch: int
    deadline: float
    lifetime: float
    boundary: str | None = None
    resume_batch: str | None = None
    saving_batch: str | None = None
    bound_conversation: str = ""
    observed_branch: dict | None = None
    legacy_pending: bool = False
    snapshot: dict | None = None
    batch: str | None = None
    jobs: dict = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    journal: dict | None = None
    shared_rules: str | None = None
    lookup_state: str | None = None
    intent: str | None = None
    deferred: bool = False
    program_receipt: dict | None = None


def public_review_receipt(receipt, job):
    job = job or {}
    saved = job.get("receipt") or {}
    verified = receipt.get("verified_receipt") or saved.get("verified_receipt") or receipt
    gaps = next((count for count in (verified.get("source_gaps"), saved.get("source_gaps"),
                                    (job.get("snapshot") or {}).get("gaps"))
                 if type(count) is int and count >= 0), None)
    phase = job.get("phase")
    return {"batch": receipt.get("batch") or job.get("batch"),
            "complete": verified.get("complete") is True,
            "sourceGaps": gaps,
            "coverageComplete": verified.get("coverage_complete"),
            "rotationStatus": "handoff_pending" if job.get("handoff_pending") else phase,
            "state": receipt.get("state") or saved.get("state"),
            "revision": receipt.get("revision") or saved.get("revision")}


class NativeReviewHost:
    def __init__(self, ledger_path):
        self.sources = SourceLedger(ledger_path)
        self.handles = {}
        self.saving = set()

    def sign(self, turn, timeout, *, boundary=None, resume_batch=None, due=False):
        token = secrets.token_urlsafe(32)
        self.handles[token] = ReviewTurn(turn, turn.connection.conn_epoch, time.monotonic() + timeout, timeout,
                                         boundary=boundary, resume_batch=resume_batch,
                                         intent="submit_this_turn" if due else None)
        return token

    def close(self, token):
        return self.handles.pop(token, None)

    def live(self, state, token):
        item = self.handles.get(token)
        if item is None:
            return None
        turn = item.browser
        connection = turn.connection
        if (not turn.modern or turn.terminal_received or turn.recover_by is not None
                or getattr(connection, "superseded", False)
                or (connection.profile_id, connection.tab_id, connection.doc_id) != turn.origin
                or (item.bound_conversation and current_conversation(connection) != item.bound_conversation)
                or state.transport.turns.get(turn.turn_id) is not turn
                or state.extensions.get(connection.client_id) is not connection):
            return None
        # BrowserTurn adopts a new connection only after the same document is
        # verified by the native replay protocol.
        now = time.monotonic()
        if now >= item.deadline or item.epoch != connection.conn_epoch:
            item.epoch = connection.conn_epoch
            item.deadline = now + item.lifetime
        return item

    def core(self, config, name, args, snap, **options):
        root = Path(config["core_root"]).resolve()
        executable = config.get("core_python") or str(root / "venv" / "Scripts" / "python.exe")
        job = dict(root=str(root), role=config["role"], state_dir=str(self.sources.path.parent.resolve()), name=name,
                   binding=config.get("runtime_binding", "local"), args=args, snapshot=snap, options=options,
                   language=config.get("language"), receipt_style=config.get("receipt", "summary"))
        result = subprocess.run([executable, "-IB", "-X", "utf8", str(Path(__file__).resolve())],
                                input=json.dumps(job), capture_output=True, encoding="utf-8",
                                check=True, timeout=235,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        response = json.loads(result.stdout)
        if "error" in response:
            if response.get("retryable"):
                raise OSError(response["error"])
            raise ValueError(response["error"])
        return response

    async def callback(self, state, config, token, obj):
        op, args = callback_args(obj)
        item = self.live(state, token)
        if item is None:
            raise PermissionError("Memory Control handle expired or unavailable")
        if op in DAILY_OPERATIONS:
            scope = None
            if item.bound_conversation:
                from .native_review_source import thread_id

                scope = thread_id(item.browser.origin[0], item.bound_conversation)
            return await asyncio.to_thread(self.core, config, op, args, None, scope=scope)
        if not item.bound_conversation:
            return {"state": "binding_pending"}
        if op == "status":
            from .native_review_source import thread_id

            snap = dict(thread=thread_id(item.browser.origin[0], item.bound_conversation),
                        turn=item.browser.turn_id, call="", control_item="", host="gemini_web",
                        messages=[], gaps=0, manual=False)
            return await asyncio.to_thread(self.core, config, op, args, snap)
        if item.legacy_pending:
            return {"state": "legacy_review_pending"}
        if op == "prepare":
            if item.saving_batch:
                return {"state": "verification_pending", "batch": item.saving_batch}
            key = args.get("query")
            async with item.lock:
                if self.live(state, token) is not item:
                    raise PermissionError("Memory Control handle expired or unavailable")
                requested = args.get("batch") or item.resume_batch
                if item.batch and requested and item.batch != requested:
                    raise ValueError("This turn already prepared another batch")
                if requested and requested != item.resume_batch:
                    item.boundary = None
                    item.journal = None
                if requested:
                    args["batch"] = requested
                item.intent = args.get("submission_intent") or item.intent
                if item.intent:
                    args["submission_intent"] = item.intent
                if item.snapshot is None:
                    item.snapshot = await asyncio.to_thread(
                        self.sources.snapshot_data, item.browser.origin[0], item.bound_conversation,
                        item.browser.turn_id, observed=item.observed_branch,
                    )
                    if self.live(state, token) is not item:
                        raise PermissionError("Memory Control handle expired or unavailable")
                if item.batch is None or key is None:
                    try:
                        checkpoint = await asyncio.wait_for(asyncio.to_thread(
                            self.core, config, "prepare", {k: v for k, v in args.items() if k != "query"}, item.snapshot,
                            scheduled_boundary=item.boundary, passive_prepare=True,
                        ), timeout=8)
                    except (OSError, ValueError, asyncio.TimeoutError, subprocess.SubprocessError):
                        await self.event(config, "prepare", "unavailable")
                        raise
                    item.batch = checkpoint["batch"]
                    item.shared_rules = checkpoint.get("shared_rules")
                    if not checkpoint.get("complete"):
                        await self.checkpoint(item, resume_query=checkpoint.get("resume_query") or key)
                    if key is None or checkpoint.get("complete"):
                        item.lookup_state = checkpoint.get("state")
                        checkpoint = await self.prepare_materials(config, item, checkpoint)
                        if args.get("finish_turn"):
                            self.finish_callback(item, checkpoint)
                        return checkpoint
                job = item.jobs.get(key)
                if job is None:
                    if len(item.jobs) >= 1:
                        return {"batch": item.batch, "state": "lookup_pending", "resume_query": next(iter(item.jobs))}
                    await self.checkpoint(item, resume_query=key)
                    job = state.start_turn_task(self.lookup(config, item, args))
                    item.jobs[key] = job
            try:
                result = await asyncio.wait_for(asyncio.shield(job), timeout=23)
            except asyncio.TimeoutError:
                result = {"batch": item.batch, "state": "lookup_pending", "resume_query": key}
            finally:
                if job.done() and item.jobs.get(key) is job:
                    item.jobs.pop(key)
        else:
            if item.batch is None:
                raise ValueError("Call prepare in this turn before reading sources")
            result = await asyncio.wait_for(asyncio.to_thread(
                self.core, config, op, args, item.snapshot, scheduled_boundary=item.boundary,
                deliver_materials=False), timeout=25)
        if self.live(state, token) is not item:
            raise PermissionError("Memory Control handle expired or unavailable")
        if op == "prepare":
            item.lookup_state = result.get("state")
            result = await self.prepare_materials(config, item, result)
            if item.shared_rules:
                result = dict(result, shared_rules=item.shared_rules)
                item.shared_rules = None
        if op == "prepare" and args.get("finish_turn"):
            self.finish_callback(item, result)
        return result

    def finish_callback(self, item, result):
        if result.get("complete") is True and result.get("receipt_text") and not item.program_receipt:
            item.program_receipt = result
            item.browser.events.put_nowait({"type": "_PROGRAM_FINISHED"})

    async def prepare_materials(self, config, item, result):
        if not item.batch:
            return result
        prior = (item.journal or {}).get("receipt", {})
        if not result.get("complete") and prior.get("state") in ("support_check_pending", "needs_patch"):
            result = {**result, **{key: prior[key] for key in ("state", "revision", "issues", "message") if key in prior}}
        return await asyncio.to_thread(self.core, config, "prepare_materials",
                                       {"batch": item.batch, "result": result}, item.snapshot)

    async def lookup(self, config, item, args):
        result = await asyncio.to_thread(
            self.core, config, "prepare", args, item.snapshot, scheduled_boundary=item.boundary, passive_prepare=True,
        )
        if result.get("state") == "lookup_pending":
            await self.event(config, "prepare", "unavailable")
        else:
            await self.event(config, "prepare", "unavailable", "recovered")
        return result

    async def checkpoint(self, item, *, resume_query):
        snap = item.snapshot
        _, profile, conversation = snap["thread"].split(":")
        data = item.journal or await asyncio.to_thread(self.sources.job, profile, conversation) or {}
        if data.get("batch") != item.batch:
            jobs = await asyncio.to_thread(self.sources.jobs, profile)
            conversation, data = next(((name, job) for name, job in jobs if job.get("batch") == item.batch),
                                      (conversation, data if not data.get("batch") else {}))
        if data.get("phase") in ("complete", "rotated", "superseded"):
            data = {}
        data = {key: value for key, value in data.items() if key != "cli_ticket"}
        origin = item.browser.origin
        cutoff = data.get("cutoff")
        if not cutoff:
            _, cutoff, _ = await asyncio.to_thread(self.sources.activity, profile, conversation)
        item.journal = dict(data, batch=item.batch, boundary=data.get("boundary") or item.boundary,
                            core_boundary=item.boundary, snapshot=snap, job_conversation=conversation,
                            phase="awaiting_final", turn=snap["turn"], tab=origin[1], doc=origin[2],
                            cutoff=cutoff, resume_query=resume_query, retry_at=time.time() + 60)
        saved = await asyncio.to_thread(self.sources.save_job, profile, conversation, item.journal)
        item.deferred = not saved

    async def queue_cli(self, config, item, draft):
        data = dict(item.journal, draft=draft, phase="submitting", retry_at=0,
                    cli_ticket=secrets.token_urlsafe(32))
        data.pop("final_error", None)
        _, profile, conversation = data["snapshot"]["thread"].split(":")
        conversation = data.get("job_conversation", conversation)
        if not await asyncio.to_thread(self.sources.save_job, profile, conversation, data, expected=item.journal):
            return {"batch": draft["batch"], "state": "submission_conflict",
                    "receipt_text": "原会话有另一批待处理，本次未排入保存。"}
        return {"batch": draft["batch"], "state": "verification_pending",
                "cli_ticket": data["cli_ticket"]}

    async def resume_cli(self, config, profile, conversation, job):
        key = (profile, conversation)
        if key in self.saving:
            return
        self.saving.add(key)
        try:
            current = await asyncio.to_thread(self.sources.job, profile, conversation)
            if (current != job or current.get("phase") != "submitting"
                    or current["snapshot"]["thread"].split(":")[1] != profile
                    or current["draft"]["batch"] != current["batch"]):
                return
            await self.submit_saved(config, dict(job, retry_at=time.time() + 60), resume_saved=bool(job["retry_at"]), expected=job)
        except (OSError, ValueError, RuntimeError, sqlite3.Error, KeyError, TypeError):
            logger.exception("CLI review could not be verified")
        finally:
            self.saving.discard(key)

    async def submit(self, config, item, draft):
        data = dict(item.journal, draft=draft, phase="submitting", retry_at=time.time() + 60)
        return await self.submit_saved(config, data, resume_saved=False, expected=item.journal)

    async def submit_saved(self, config, data, *, resume_saved=True, expected=None):
        data = dict(data)
        data.pop("final_error", None)
        snap, draft = data["snapshot"], data["draft"]
        _, profile, conversation = snap["thread"].split(":")
        conversation = data.get("job_conversation", conversation)
        options = {"scheduled_boundary": data.get("core_boundary", data.get("boundary"))}
        saved = await asyncio.to_thread(self.sources.save_job, profile, conversation, data, expected=expected)
        if not saved:
            return {"batch": draft["batch"], "state": "submission_conflict",
                    "receipt_text": "Original review state changed; check the original batch before retrying."}
        try:
            prior = data.get("receipt") or {}
            if resume_saved and prior.get("state") == "support_check_pending" and prior.get("revision"):
                draft = {"batch": draft["batch"], "payload": {"revision": prior["revision"], "confirm": True}}
            result = await asyncio.to_thread(self.core, config, "submit", draft, snap, **options)
        except ValueError as exc:
            heading = "Review submission needs attention." if config.get("language") == "en" else "整理稿需要处理。"
            result = {"batch": draft["batch"], "state": "submission_conflict", "reason": str(exc),
                      "receipt_text": heading + "\n" + str(exc)}
            if saved:
                await asyncio.to_thread(self.sources.save_job, profile, conversation,
                                        dict(data, phase="blocked", receipt=result), expected=data)
            await self.event(config, "submit", "conflict")
            return result
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            logger.warning("Gemini MC2.1 submission remains pending: %s", type(exc).__name__)
            await self.event(config, "submit", "unverified")
            return {"batch": draft["batch"], "state": "verification_pending",
                    "receipt_text": "Review verification pending." if config.get("language") == "en" else "记忆整理待核验。"}
        receipt = result["verified_receipt"]
        from .role_hot_ledger import submission_progress
        claimed = dict(data)
        data, covered, complete, needs_model = submission_progress(receipt, result, data)
        if saved:
            await asyncio.to_thread(self.sources.save_job, profile, conversation, data, covered=covered, expected=claimed)
        if complete:
            await self.event(config, "submit", "unverified", "recovered")
            if data.get("boundary") and receipt["coverage_complete"]:
                await self.event(config, "verify", "invalid_sample", "recovered")
            await self.event(config, "submit", "conflict", "recovered")
        else:
            await self.event(config, "submit", "conflict" if needs_model else "unverified")
        return result

    async def terminal(self, config, snap, batch, turn, outcome):
        if not snap or not batch:
            return
        try:
            await asyncio.to_thread(self.core, config, "terminal", {"turn": turn, "outcome": outcome}, snap)
        except (OSError, ValueError, subprocess.SubprocessError):
            await self.event(config, "verify", "unverified")

    async def event(self, config, stage, reason, status="failed", component="receipt"):
        directory = config.get("runtime_event_dir") or os.environ.get("MEMORY_RUNTIME_EVENT_DIR")
        # No override means the selected Core's own runtime-alerts directory.
        # Never silently drop a False acknowledgement (e.g. invalid binding).
        try:
            result = await asyncio.to_thread(self.core, config, "event",
                                    dict(component=component, stage=stage, reason=reason,
                                         status=status, directory=directory), None)
            if not isinstance(result, dict) or result.get("ok") is not True:
                logger.warning("Gemini MC2.1 runtime event was not acknowledged")
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            logger.warning("Gemini MC2.1 runtime event could not be recorded")


def run_core(job):
    sys.path.insert(0, str(Path(job["root"]) / "src"))
    from memory_core.host_web import run_core as dispatch
    return dispatch(job)


if __name__ == "__main__":
    try:
        print(json.dumps(run_core(json.load(sys.stdin.buffer)), ensure_ascii=False))
    except (OSError, RuntimeError, sqlite3.OperationalError) as exc:
        print(json.dumps({"error": str(exc), "retryable": True}, ensure_ascii=False))
    except (KeyError, ValueError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
