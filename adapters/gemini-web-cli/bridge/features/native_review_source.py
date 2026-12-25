"""Original messages and verified branch snapshots for Gemini Web Memory Control."""
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import re
import sqlite3
import time
from uuid import uuid4
from .transport_envelope import OPEN, CLOSE


def thread_id(profile, conversation):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", profile) or not re.fullmatch(r"[A-Za-z0-9_-]+", conversation):
        raise ValueError("Invalid Gemini source scope")
    return f"gemini_web:{profile}:{conversation}"


def discord_time(external, fallback):
    if external and re.fullmatch(r"\d{17,22}", external):
        sent = ((int(external) >> 22) + 1420070400000) / 1000
        if 1420070400 <= sent <= fallback + 60:
            return sent, "message_sent"
    return fallback, "bridge_received"


def reply_body(raw, origin, *, review=False):
    if review:
        from .native_review import split_final
        raw = split_final(raw)[0]
    if origin != "discord":
        return raw
    # Discord treats a matched, stand-alone voice pair as a transport envelope.
    # Preserve everything inside the pair and inline/fenced marker examples.
    lines = raw.splitlines(keepends=True)
    opener = None
    fenced = False
    consumed = set()
    for index, line in enumerate(lines):
        if line.lstrip().startswith(("~~~", chr(96) * 3)):
            fenced = not fenced
        if fenced:
            continue
        if line.rstrip() == OPEN:
            opener = index
        elif line.rstrip() == CLOSE and opener is not None:
            if any(part.strip() for part in lines[opener + 1:index]):
                consumed.update((opener, index))
            opener = None
    return "".join(line for index, line in enumerate(lines) if index not in consumed)


def branch_signature(branch):
    if not isinstance(branch, dict) or branch.get("gaps") is not False or not isinstance(branch.get("rows"), list):
        return None
    rows = [(row.get("user"), row.get("anchor"), row.get("reply"),
             row.get("text_hash") or text_hash(row.get("text")))
            for row in branch["rows"] if isinstance(row, dict) and not row.get("generated")]
    return sha256(json.dumps(rows, ensure_ascii=False).encode("utf-8")).hexdigest() if rows else None


def text_hash(text):
    return sha256(text.encode("utf-8")).hexdigest() if isinstance(text, str) else None


def _norm_ws(text):
    return re.sub(r"\s+", " ", text).strip() if isinstance(text, str) else ""


def source_user_id(value):
    if not isinstance(value, str) or not value:
        return None
    if value.startswith("user-query-content-") and not re.fullmatch(r"user-query-content-[0-9]+", value):
        return None
    return value


def unique_branch_row(branch, field, value):
    rows = branch.get("rows") if isinstance(branch, dict) else None
    if not value or not isinstance(rows, list):
        return None
    matches = [row for row in rows if isinstance(row, dict) and row.get(field) == value]
    return matches[0] if len(matches) == 1 else None


def branch_checkpoint(branch, bound, original="", witness=None, *, anchor=None):
    """Keep only IDs and digests from the DOM. Prompt wrappers stay in memory."""
    if not isinstance(branch, dict) or not isinstance(branch.get("rows"), list):
        return None
    rows = []
    for raw in branch["rows"]:
        if not isinstance(raw, dict):
            continue
        row = {key: raw.get(key) for key in ("user", "reply", "anchor", "generated", "truncated", "ambiguous")}
        row["user"] = source_user_id(row["user"]) or ""
        text = raw.get("text")
        row["text_hash"] = text_hash(text)
        if raw is bound:
            if witness and witness.get("text_hash") == row["text_hash"]:
                row.update({key: witness[key] for key in ("prefix", "suffix") if key in witness})
            elif isinstance(text, str) and original and text.count(original) == 1:
                left, _, right = text.partition(original)
                row.update(prefix=[len(left), text_hash(left)], suffix=[len(right), text_hash(right)])
        rows.append(row)
    return {"gaps": branch.get("gaps") is not False or any(not (row["user"] or row["anchor"]) for row in rows),
            "rows": rows, **({"bound_anchor": anchor} if anchor else {})}


def anchored_key(row):
    if row.get("anchor") and row.get("reply") and not (row.get("ambiguous") or row.get("truncated")):
        return row["anchor"], row["reply"], row.get("text_hash") or text_hash(row.get("text"))
    return None


def observed_prefix(visible, checkpoints):
    """Bring back an earlier mounted prefix only through a continuous, exact overlap."""
    if not visible or any(not isinstance(row, dict) for row in visible):
        return visible
    for checkpoint in reversed(checkpoints):
        if not checkpoint or checkpoint.get("gaps") is not False:
            continue
        earlier = checkpoint["rows"]
        first = anchored_key(visible[0])
        if first is None:
            continue
        matches = [i for i, row in enumerate(earlier) if anchored_key(row) == first]
        if len(matches) != 1 or matches[0] == 0:
            continue
        start = matches[0]
        common = 0
        for old, live in zip(earlier[start:], visible):
            if anchored_key(old) is None or anchored_key(old) != anchored_key(live):
                break
            common += 1
        if common < 2:
            continue
        known = {row.get("anchor") for row in visible} - {None, ""}
        prefix = earlier[:start]
        if not any(row.get("anchor") in known for row in prefix):
            visible = prefix + visible
    return visible


class SourceLedger:
    def __init__(self, path):
        self.path = path

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.executescript("""
                CREATE TABLE IF NOT EXISTS gemini_source_turns (
                    turn TEXT PRIMARY KEY, profile TEXT NOT NULL, origin TEXT NOT NULL,
                    received REAL NOT NULL, conversation TEXT, native_user TEXT, native_reply TEXT,
                    branch TEXT, terminal INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS gemini_source_scope ON gemini_source_turns(profile, conversation);
                CREATE TABLE IF NOT EXISTS gemini_source_messages (
                    uid TEXT PRIMARY KEY, turn TEXT NOT NULL, ordinal INTEGER NOT NULL,
                    role TEXT NOT NULL, external_id TEXT, version INTEGER NOT NULL,
                    content TEXT NOT NULL, raw TEXT NOT NULL, attachments TEXT NOT NULL,
                    timestamp REAL NOT NULL, time_source TEXT NOT NULL,
                    UNIQUE(turn, ordinal, version));
                CREATE TABLE IF NOT EXISTS gemini_review_jobs (
                    profile TEXT NOT NULL, conversation TEXT NOT NULL, updated REAL NOT NULL,
                    data TEXT NOT NULL, PRIMARY KEY(profile,conversation));
                CREATE TABLE IF NOT EXISTS gemini_cli_receipts (
                    ticket TEXT PRIMARY KEY, profile TEXT NOT NULL, conversation TEXT NOT NULL,
                    batch TEXT NOT NULL, turn TEXT NOT NULL, result TEXT);
                CREATE TABLE IF NOT EXISTS gemini_review_coverage (
                    profile TEXT NOT NULL, conversation TEXT NOT NULL, covered REAL NOT NULL,
                    PRIMARY KEY(profile,conversation));
            """)
            yield db

    def receive(self, turn, profile, origin, messages):
        now = time.time()
        with self.db() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO gemini_source_turns(turn,profile,origin,received) VALUES (?,?,?,?)",
                (turn, profile, origin, now),
            )
            if not inserted.rowcount:
                return
            for ordinal, (external, text, attachments) in enumerate(messages):
                timestamp, time_source = discord_time(external, now)
                self.add(db, turn, ordinal, "user", external, 1, text, text, attachments, timestamp, time_source)

    @staticmethod
    def add(db, turn, ordinal, role, external, version, content, raw, attachments, timestamp, time_source):
        db.execute("INSERT OR IGNORE INTO gemini_source_messages VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   (uuid4().hex, turn, ordinal, role, external, version, content, raw,
                    json.dumps(attachments), timestamp, time_source))

    @staticmethod
    def original_text(db, turn):
        originals = db.execute(
            "SELECT content FROM gemini_source_messages WHERE turn=? AND role='user' AND version=1", (turn,),
        ).fetchall()
        return originals[0][0] if len(originals) == 1 else ""

    def bind(self, turn, profile, conversation, native_user, branch, *, anchor=None):
        thread_id(profile, conversation)
        with self.db() as db:
            row = db.execute("SELECT * FROM gemini_source_turns WHERE turn=?", (turn,)).fetchone()
            if row is None or row["profile"] != profile or row["conversation"] not in (None, conversation):
                raise ValueError("Gemini source binding changed")
            user = source_user_id(native_user)
            bound = unique_branch_row(branch, "anchor", anchor) or unique_branch_row(branch, "user", user)
            user = user or source_user_id((bound or {}).get("user"))
            checkpoint = branch_checkpoint(branch, bound, self.original_text(db, turn),
                                           anchor=(bound or {}).get("anchor"))
            db.execute("UPDATE gemini_source_turns SET conversation=?,native_user=?,branch=? WHERE turn=?",
                       (conversation, user, json.dumps(checkpoint), turn))

    def branch(self, turn):
        with self.db() as db:
            row = db.execute("SELECT branch FROM gemini_source_turns WHERE turn=?", (turn,)).fetchone()
            return json.loads(row["branch"] or "null") if row else None

    def previous_user_message(self, profile, conversation, observed):
        if not isinstance(observed, dict) or observed.get("gaps") is not False:
            return ""
        with self.db() as db:
            row = db.execute(
                "SELECT * FROM gemini_source_turns WHERE profile=? AND conversation=? AND origin IN ('cli','discord') "
                "ORDER BY rowid DESC LIMIT 1", (profile, conversation),
            ).fetchone()
            if row is None or row["terminal"] != 1:
                return ""
            saved = json.loads(row["branch"] or "null") or {}
            anchor = saved.get("bound_anchor")
            witness = unique_branch_row(saved, "anchor", anchor) or unique_branch_row(saved, "user", row["native_user"])
            rows = observed.get("rows")
            if not isinstance(rows, list):
                return ""
            active = next((item for item in reversed(rows)
                           if isinstance(item, dict) and not item.get("generated")), None)
            if not witness or not active or active.get("ambiguous") or active.get("truncated"):
                return ""
            identity = "anchor" if anchor else "user"
            if (not witness.get(identity) or active.get(identity) != witness[identity]
                    or unique_branch_row(observed, identity, witness[identity]) is not active
                    or active.get("reply") != row["native_reply"]
                    or (active.get("text_hash") or text_hash(active.get("text"))) != witness.get("text_hash")
                    or not witness.get("text_hash")):
                return ""
            return self.original_text(db, row["turn"])

    def finish(self, turn, raw, content, native_reply, files, branch, *, native_user=None, anchor=None, cite_reply=True):
        with self.db() as db:
            original = db.execute("SELECT native_user,native_reply,branch,terminal,origin FROM gemini_source_turns WHERE turn=?", (turn,)).fetchone()
            if original is None:
                return False
            existing = db.execute("SELECT raw,external_id FROM gemini_source_messages WHERE turn=? AND ordinal=-1 AND version=1", (turn,)).fetchone()
            if original["terminal"] == 1:
                # A reconnect may replay the same settled native response. Keep its
                # original capture time, raw bytes, native identity and branch witness.
                return (original["native_reply"] == native_reply
                        and ((existing is None and not (raw or files))
                             or (existing is not None and existing["external_id"] == native_reply
                                 and existing["raw"] == raw)))
            cite_reply = cite_reply and original["origin"] not in ("care", "scheduled", "control")
            saved = json.loads(original["branch"] or "null") if original else None
            saved_user = source_user_id(original["native_user"]) if original else None
            saved_anchor = (saved or {}).get("bound_anchor")
            witness = unique_branch_row(saved, "anchor", saved_anchor) or unique_branch_row(saved, "user", saved_user)
            user = source_user_id(native_user)
            bound = (unique_branch_row(branch, "anchor", anchor or saved_anchor)
                     or unique_branch_row(branch, "reply", native_reply)
                     or unique_branch_row(branch, "user", user)
                     or unique_branch_row(branch, "user", saved_user))
            user = source_user_id((bound or {}).get("user")) or user or saved_user
            checkpoint = branch_checkpoint(branch, bound, self.original_text(db, turn), witness,
                                           anchor=(bound or {}).get("anchor") or saved_anchor)
            db.execute("UPDATE gemini_source_turns SET terminal=1,native_user=?,native_reply=?,branch=? WHERE turn=?",
                       (user, native_reply, json.dumps(checkpoint or saved), turn))
            if raw or files:
                self.add(db, turn, -1, "assistant" if cite_reply else "control", native_reply, 1, content,
                         raw, {"count": files, "state": "captured"}, time.time(), "bridge_observed")
            return True

    def program_end(self, turn):
        with self.db() as db:
            db.execute("UPDATE gemini_source_turns SET terminal=2 WHERE turn=? AND terminal=0", (turn,))

    @staticmethod
    def item(row):
        return dict(message_uid=row["uid"], role=row["role"], content=row["content"],
                    timestamp=row["timestamp"], time_source=row["time_source"], version=row["version"],
                    attachments=json.loads(row["attachments"]),
                    **({"native_message_id": row["external_id"]} if row["external_id"] else {}))

    def snapshot_data(self, profile, conversation, turn, cutoff=None, observed=None):
        thread = thread_id(profile, conversation)
        with self.db() as db:
            current = db.execute(
                "SELECT * FROM gemini_source_turns WHERE turn=? AND profile=? AND conversation=?",
                (turn, profile, conversation),
            ).fetchone()
            if current is None:
                raise ValueError("Gemini turn has no bound originals")
            branch = observed if isinstance(observed, dict) else json.loads(current["branch"] or "null")
            rows = db.execute(
                "SELECT * FROM gemini_source_turns WHERE profile=? AND conversation=? ORDER BY rowid",
                (profile, conversation),
            ).fetchall()
            gaps = int(not isinstance(branch, dict) or branch.get("gaps") is not False)
            visible = branch.get("rows", []) if isinstance(branch, dict) else []
            if not isinstance(visible, list):
                visible, gaps = [], gaps + 1
            if not gaps:
                checkpoints = [json.loads(row["branch"] or "null") for row in rows
                               if row["terminal"] and row["received"] < current["received"]]
                visible = observed_prefix(visible, checkpoints)
            by_user, by_anchor = {}, {}
            witnesses = {}
            for row in rows:
                user = source_user_id(row["native_user"])
                existing = json.loads(row["branch"] or "null")
                anchor = (existing or {}).get("bound_anchor")
                witness = (unique_branch_row(existing, "anchor", anchor)
                           or unique_branch_row(existing, "user", user) or {})
                witnesses[row["turn"]] = witness
                if user:
                    by_user.setdefault(user, []).append(row)
                if anchor or witness.get("anchor"):
                    by_anchor.setdefault(anchor or witness["anchor"], []).append(row)
            messages = []
            seen = set()
            for index, native in enumerate(visible):
                if not isinstance(native, dict):
                    gaps += 1
                    continue
                native_id = native.get("user")
                choices = by_user.get(native_id, [])
                anchored = by_anchor.get(native.get("anchor"), [])
                if len(anchored) > 1:
                    gaps += 1
                    continue
                row = anchored[0] if anchored else None
                if (row is None and len(choices) == 1
                        and (not native.get("anchor") or not witnesses[choices[0]["turn"]].get("anchor"))):
                    row = choices[0]
                if row is None:
                    gaps += int(not native.get("generated"))
                    continue
                if row["turn"] in seen or native.get("ambiguous") or native.get("truncated"):
                    gaps += 1
                    continue
                seen.add(row["turn"])
                if row["origin"] in ("care", "scheduled", "control") or (cutoff and row["received"] > cutoff):
                    continue
                if row["received"] > current["received"]:
                    gaps += 1
                    continue
                originals = db.execute(
                    "SELECT * FROM gemini_source_messages WHERE turn=? AND role='user' AND version=1 ORDER BY ordinal",
                    (row["turn"],),
                ).fetchall()
                users = self.selected_users(db, row, originals, witnesses[row["turn"]], native)
                if users is None:
                    gaps += 1
                    continue
                messages.extend(map(self.item, users))
                if row["turn"] == turn:
                    continue
                if row["terminal"] == 2 and not native.get("reply"):
                    continue
                if (not gaps and native.get("reply") != row["native_reply"]
                        and index + 1 < len(visible) and isinstance(visible[index + 1], dict)
                        and visible[index + 1].get("generated")):
                    reply = self.approval_reply(db, row, visible, index)
                else:
                    reply = self.selected_reply(db, row, native)
                if reply is None:
                    gaps += 1
                    continue
                if reply["content"] or json.loads(reply["attachments"])["count"]:
                    messages.append(self.item(reply))
            if turn not in seen:
                gaps += 1
            if any(row["turn"] not in seen and row["origin"] in ("cli", "discord")
                   and row["received"] <= (cutoff or current["received"]) for row in rows):
                gaps += 1
            return dict(thread=thread, turn=turn, call="", control_item="", host="gemini_web",
                        messages=messages, gaps=gaps, manual=True)

    def selected_users(self, db, row, originals, witness, native):
        after = native.get("text")
        if witness.get("text_hash") == (native.get("text_hash") or text_hash(after)):
            return originals
        if isinstance(after, str) and originals:
            anchor = witness.get("anchor")
            norm_after = _norm_ws(after)
            if (anchor and native.get("anchor") == anchor
                    and row["native_reply"] and native.get("reply") == row["native_reply"]
                    and all(_norm_ws(item["content"]) in norm_after for item in originals)):
                return originals
        if not isinstance(after, str) or len(originals) != 1:
            return None
        original = originals[0]
        text = original["content"]
        prefix_length, prefix_hash = witness.get("prefix", (0, None))
        suffix_length, suffix_hash = witness.get("suffix", (0, None))
        end = len(after) - suffix_length
        if (end >= prefix_length and text_hash(after[:prefix_length]) == prefix_hash
                and text_hash(after[end:]) == suffix_hash):
            revised = after[prefix_length:end]
        elif (row["origin"] == "cli" and witness.get("anchor") and not native.get("anchor")
              and witness.get("user") == native.get("user") and after.strip()
              and native.get("reply") not in (None, "", row["native_reply"])
              and not re.search(r"\[turn:|\[mc21:[A-Za-z0-9_-]{43}\]|Memory Control 2\.1|Hindsight Memory|"
                                r"Local Context Attached|Session Handoff Brief|SOUL\.md", after)):
            # Full-text edits may replace the complete bridge wrapper. Only a
            # new, settled reply on the same identified user bubble corroborates it.
            revised = after
        else:
            return None
        if revised == text:
            return originals
        version = self.get_version(db, row["turn"], original["ordinal"], "user", original["external_id"],
                                   revised, revised, {"count": None, "state": "unknown_after_edit"})
        return [version]

    @staticmethod
    def approval_reply(db, row, visible, index):
        """Only recover the original terminal ID across the same resolved approval bubbles.

        The caller has already verified the user message. Generated labels may
        reflow; they are never cited, and their native IDs and order must match.
        """
        checkpoint = json.loads(row["branch"] or "null") or {}
        anchor = checkpoint.get("bound_anchor")
        first = visible[index]
        prior = unique_branch_row(checkpoint, "anchor", anchor)
        final = row["native_reply"]
        if (row["terminal"] != 1 or not final or not anchor or first.get("anchor") != anchor
                or checkpoint.get("gaps") is not False or not prior or prior.get("reply") != final
                or prior.get("generated") or first.get("generated")
                or not first.get("user") or first.get("user") != prior.get("user")
                or first.get("user") != row["native_user"]
                or unique_branch_row({"rows": visible}, "anchor", anchor) is not first):
            return None
        previous = checkpoint["rows"]
        chain = previous[previous.index(prior) + 1:]
        stop = index + 1 + len(chain)
        if not chain or stop > len(visible):
            return None
        active = visible[index + 1:stop]
        if any(not isinstance(v, dict) or v.get("generated") is not True or v.get("anchor")
               or v.get("ambiguous") or v.get("truncated") or not v.get("user") for v in chain + active):
            return None
        if stop < len(visible) and (not isinstance(visible[stop], dict) or visible[stop].get("generated")):
            return None
        for old, live in zip(chain, active):
            if (old["user"] != live["user"] or old.get("reply") != live.get("reply")
                    or unique_branch_row({"rows": visible}, "user", live["user"]) is not live):
                return None
        tail = active[-1]
        if (tail.get("reply") != final
                or unique_branch_row({"rows": visible}, "reply", final) is not tail):
            return None
        stored = db.execute(
            "SELECT * FROM gemini_source_messages WHERE turn=? AND role='assistant' AND version=1 "
            "AND external_id=?", (row["turn"], final),
        ).fetchone()
        # Live observations include the answer. A saved checkpoint retains only IDs.
        if stored is None or ("answer" in tail and tail["answer"] != stored["raw"]):
            return None
        return stored


    def selected_reply(self, db, row, native):
        identity, text = native.get("reply"), native.get("answer")
        if not identity:
            return None
        stored = db.execute(
            "SELECT * FROM gemini_source_messages WHERE turn=? AND role='assistant' AND external_id=? "
            "AND (raw=? OR ? IS NULL OR ?='') ORDER BY version DESC LIMIT 1",
            (row["turn"], identity, text, text, text),
        ).fetchone()
        if stored is not None:
            return stored
        if not text or not row["terminal"]:
            return None
        return self.get_version(db, row["turn"], -1, "assistant", identity, text,
                                reply_body(text, row["origin"], review=True),
                                {"count": None, "state": "unknown_on_branch"})

    def get_version(self, db, turn, ordinal, role, external, raw, content, attachments):
        versions = db.execute("SELECT * FROM gemini_source_messages WHERE turn=? AND ordinal=? ORDER BY version",
                              (turn, ordinal)).fetchall()
        for version in versions:
            if version["raw"] == raw and version["external_id"] == external:
                return version
        number = versions[-1]["version"] + 1 if versions else 1
        self.add(db, turn, ordinal, role, external, number, content, raw, attachments,
                 time.time(), "bridge_observed")
        return db.execute("SELECT * FROM gemini_source_messages WHERE turn=? AND ordinal=? AND version=?",
                          (turn, ordinal, number)).fetchone()

    def idle_activity(self, profile, conversation, covered, last):
        # Keep the original received time as the coverage boundary. The clock
        # starts only after the last reply. Count original, completed inputs.
        with self.db() as db:
            count, finished = db.execute("""
                SELECT count(*), max(CASE WHEN t.received=? THEN a.timestamp END)
                FROM gemini_source_turns t
                JOIN gemini_source_messages u ON u.turn=t.turn AND u.role='user' AND u.version=1
                JOIN gemini_source_messages a ON a.turn=t.turn AND a.ordinal=-1 AND a.version=1
                WHERE t.profile=? AND t.conversation=? AND t.origin IN ('cli','discord')
                AND t.received>? AND t.received<=? AND t.terminal=1
                """, (last, profile, conversation, covered, last)).fetchone()
            return count, finished

    def activity(self, profile, conversation):
        with self.db() as db:
            activity = db.execute(
                "SELECT coalesce(max(received),0),coalesce(max(CASE WHEN conversation=? THEN received END),0) "
                "FROM gemini_source_turns WHERE profile=? AND origin IN ('cli','discord')",
                (conversation, profile),
            ).fetchone()
            covered = db.execute("SELECT covered FROM gemini_review_coverage WHERE profile=? AND conversation=?",
                                 (profile, conversation)).fetchone()
            return activity[0], activity[1], covered[0] if covered else 0

    def completed_retry(self, profile, tab, doc, turn):
        """Identify only a failed CLI turn whose batch a later turn already finished."""
        with self.db() as db:
            row = db.execute(
                "SELECT j.data FROM gemini_source_turns t JOIN gemini_review_jobs j "
                "ON j.profile=t.profile AND j.conversation=t.conversation "
                "WHERE t.turn=? AND t.profile=? AND t.origin='cli' AND t.native_user IS NOT NULL",
                (turn, profile),
            ).fetchone()
        if not row:
            return False
        job = json.loads(row["data"])
        receipt = (job.get("receipt") or {}).get("verified_receipt") or {}
        return (job.get("phase") == "complete" and job.get("turn") not in (None, turn)
                and job.get("tab") == tab and job.get("doc") == doc
                and bool(job.get("batch")) and receipt.get("batch") == job["batch"]
                and receipt.get("boundary") == turn and receipt.get("complete") is True
                and receipt.get("coverage_complete") is True and receipt.get("source_gaps") == 0)

    def job(self, profile, conversation):
        with self.db() as db:
            row = db.execute("SELECT data FROM gemini_review_jobs WHERE profile=? AND conversation=?",
                             (profile, conversation)).fetchone()
            return json.loads(row["data"]) if row else None

    def jobs(self, profile):
        with self.db() as db:
            return [(row["conversation"], json.loads(row["data"])) for row in db.execute(
                "SELECT conversation,data FROM gemini_review_jobs WHERE profile=? ORDER BY updated", (profile,),
            )]

    def record_invalid_final(self, profile, conversation, expected, error):
        # All state checks and the update are one transaction. Never queue a
        # retry for an already accepted, saving, or concurrently changed batch.
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM gemini_review_jobs WHERE profile=? AND conversation=?",
                             (profile, conversation)).fetchone()
            if not row:
                return False
            current = json.loads(row["data"])
            prior_receipt = current.get("receipt") or {}
            if (current.get("phase") != "awaiting_final"
                    or not current.get("batch")
                    or error.get("batch") != current["batch"]
                    or current != expected
                    or current.get("draft") is not None
                    or current.get("cli_ticket")
                    or (prior_receipt and (prior_receipt.get("state") != "lookup_pending"
                                          or set(prior_receipt) - {"state", "batch", "resume_query"}))):
                return False
            attempts = current.get("model_attempts", 0)
            # Use the existing two-attempt budget; no extra independent retry loop.
            data = dict(current, final_error=error,
                        phase="waiting_model" if attempts < 2 else "blocked",
                        retry_at=time.time() + 60)
            db.execute("UPDATE gemini_review_jobs SET data=?,updated=? WHERE profile=? AND conversation=?",
                       (json.dumps(data, ensure_ascii=False), time.time(), profile, conversation))
        return data["phase"]

    def save_job(self, profile, conversation, data, *, covered=0, reserve=False, expected=None):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM gemini_review_jobs WHERE profile=? AND conversation=?",
                             (profile, conversation)).fetchone()
            previous = json.loads(row["data"]) if row else {}
            if expected is not None and previous != expected:
                return False
            phase = previous.get("phase")
            if phase == "submitting" and previous.get("cli_ticket") and previous["cli_ticket"] != data.get("cli_ticket"):
                return False
            if phase and phase not in ("complete", "rotated", "superseded"):
                old_batch = previous.get("batch")
                if old_batch and old_batch != data.get("batch"):
                    return False
                if reserve and (old_batch or phase != "blocked"):
                    return False
            if reserve and previous.get("cutoff", 0) >= data["cutoff"]:
                return False
            db.execute("""INSERT INTO gemini_review_jobs VALUES (?,?,?,?)
                          ON CONFLICT(profile,conversation) DO UPDATE SET updated=excluded.updated,data=excluded.data""",
                       (profile, conversation, time.time(), json.dumps(data, ensure_ascii=False)))
            ticket = data.get("cli_ticket")
            if ticket:
                key = (ticket, profile, conversation, data["batch"], data["turn"])
                db.execute("INSERT OR IGNORE INTO gemini_cli_receipts VALUES (?,?,?,?,?,NULL)", key)
                if data["phase"] in ("complete", "blocked", "waiting_model"):
                    # NULL is pending, an empty string closes a successful watch silently.
                    text = "" if data["phase"] == "complete" else (
                        (data.get("receipt") or {}).get("receipt_text") or "整理未完成，请查询原批次。")
                    db.execute("""UPDATE gemini_cli_receipts SET result=? WHERE ticket=? AND profile=?
                                  AND conversation=? AND batch=? AND turn=? AND result IS NULL""", (text, *key))
            if covered:
                db.execute("""INSERT INTO gemini_review_coverage VALUES (?,?,?)
                              ON CONFLICT(profile,conversation) DO UPDATE SET covered=max(covered,excluded.covered)""",
                           (profile, conversation, covered))
        return True

    def pending_cli(self, profile):
        with self.db() as db:
            return [(row["conversation"], json.loads(row["data"])) for row in db.execute(
                """SELECT j.conversation,j.data FROM gemini_cli_receipts r JOIN gemini_review_jobs j
                   ON j.profile=r.profile AND j.conversation=r.conversation
                   WHERE r.profile=? AND r.result IS NULL AND json_extract(j.data,'$.phase')='submitting'
                   AND json_extract(j.data,'$.cli_ticket')=r.ticket AND json_extract(j.data,'$.retry_at')<=?""",
                (profile, time.time()))]

    def cli_receipt(self, profile, ticket):
        with self.db() as db:
            row = db.execute("SELECT conversation,batch,result FROM gemini_cli_receipts WHERE profile=? AND ticket=?",
                             (profile, ticket)).fetchone()
            if row:
                return dict(conversation=row["conversation"], batch=row["batch"], text=row["result"])

    def recent_cli(self, profile, conversation):
        with self.db() as db:
            recent = db.execute(
                "SELECT turn FROM gemini_source_turns WHERE profile=? AND conversation=? AND origin='cli' "
                "AND terminal=1 ORDER BY received DESC LIMIT 3", (profile, conversation),
            ).fetchall()
            pairs = []
            for turn in reversed(recent):
                rows = db.execute("SELECT role,content FROM gemini_source_messages WHERE turn=? AND version=1",
                                  (turn["turn"],)).fetchall()
                by_role = {row["role"]: row["content"] for row in rows}
                if "assistant" in by_role and "user" in by_role:
                    pairs.append({"user": by_role["user"], "assistant": by_role["assistant"]})
            return "[轮换前的三轮对话｜历史参考]\n" + json.dumps(pairs, ensure_ascii=False) + "\n\n" if pairs else ""
