"""Role-bound Memory Core transport for the Windows Unreset MCP service."""

import argparse
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import re
import sys
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener


PROTOCOL = 1
LIMIT = 512 * 1024
HOT_NAMES = {"USER.md", "MEMORY.md", "SELF_NOTE.md", "CURRENT_STATE.md"}
WINDOWS_RESERVED = re.compile(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]", re.I)
CORE_ACTIONS = {"save-fact": "save_fact", "fact-get": "get_fact", "fact-correct": "correct_fact",
                "group-entities": "group_entities",
                "observation-get": "get_observation", "observation-retire": "retire_observation"}
HISTORY_SOURCE_UUID = re.compile(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}")
FACT_CORRECTION_FIELDS = {"memory_id", "expected_revision", "text", "evidence"}
FACT_CORRECTION_OPTIONAL = {"reviewed_observations", "event_date", "occurred_start", "occurred_end", "mentioned_at"}
MEMORY_TYPES = ("world", "experience", "observation")
HISTORY_TARGETS = ("documents", "memories", "entities", "memory")
HISTORY_TIMES = ("created_at", "updated_at", "occurred_start", "occurred_end", "mentioned_at")


HISTORY_ARGS = {
    "search-history": ("target", "query", "start_date", "end_date", "type", "types", "time_field",
                       "entity_id", "memory_id", "include_causal", "limit", "offset"),
    "read-document": ("document_id", "view", "chunk_id", "char_offset", "max_chars",
                      "chunk_index", "window", "limit", "offset"),
}
HISTORY_NUMBER_ARGS = {"limit", "offset", "window", "chunk_index", "char_offset", "max_chars"}
HISTORY_REQUIRED = {"search-history": {"target"}, "read-document": {"document_id", "view"}}


def valid_types(value):
    return (isinstance(value, list) and 1 <= len(value) <= len(MEMORY_TYPES)
            and all(item in MEMORY_TYPES for item in value) and len(set(value)) == len(value))


def valid_history_request(op, value):
    if not {"op", *HISTORY_REQUIRED[op]} <= value.keys() <= {"op", *HISTORY_ARGS[op]}:
        return False
    field_types = {**dict.fromkeys(HISTORY_NUMBER_ARGS, int), "include_causal": bool}
    return all(valid_types(item) if key == "types" else type(item) is field_types.get(key, str)
               for key, item in value.items() if key != "op")


class Rejected(ValueError):
    """A protocol error with a stable code in replies."""

    def __init__(self, code, *, path=None, reason=None):
        super().__init__(code)
        self.path, self.reason = path, reason


def invalid(path, reason):
    raise Rejected("invalid_request", path=path, reason=reason)


def frame(value):
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(data) > LIMIT:
        raise Rejected("payload_too_large")
    return data + b"\n"


def receive(stream):
    line = stream.readline(LIMIT + 2)
    if not line:
        raise EOFError
    if len(line) > LIMIT + 1:
        raise Rejected("payload_too_large")
    if not line.endswith(b"\n"):
        raise Rejected("incomplete_frame")
    return json.loads(line.decode("utf-8"))


def write(stream, value):
    stream.write(frame(value))
    stream.flush()


def error(code):
    return {"ok": False, "error": code}


def matches(keys, required, optional=()):
    return set(required) <= keys <= set(required) | set(optional)


def markdown_name(name):
    if (not isinstance(name, str) or not name.casefold().endswith(".md")
            or not name[:-3].strip() or len(name.encode("utf-16-le")) > 510
            or re.search(r'[\x00-\x1f\x7f/\\:*?"<>|]', name)
            or WINDOWS_RESERVED.fullmatch(name.split(".", 1)[0].rstrip(" "))):
        raise Rejected("invalid_markdown_filename")
    return name


def valid_hash(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[a-f0-9]{64}", value))


def validate(value):
    if not isinstance(value, dict):
        raise Rejected("invalid_request")
    op = value.get("op")
    keys = value.keys()
    if (op == "mc21" and keys == {"op", "handle", "request"} and isinstance(value["handle"], str)
            and re.fullmatch(r"[A-Za-z0-9_-]{43}", value["handle"])
            and isinstance(value["request"], dict)
            and value["request"].get("op") in ("prepare", "source", "status", "recall", "search_history", "read_document",
                                             *CORE_ACTIONS.values())):
        return op
    if (op == "auto-recall" and keys == {"op", "query"} and isinstance(value["query"], str)
            and 0 < len(value["query"].strip()) <= 4000 and len(value["query"]) <= 4000):
        return op
    if op == "query" and matches(keys, {"op", "query"},
                                {"archive", "include_supporting_facts", "include_ids", "include_chunks", "types", "extra_queries", "include_hot"}):
        query = value["query"]
        archive = value.get("archive")
        if (isinstance(query, str) and query.strip() and len(query) <= 4000
                and (archive is None or isinstance(archive, str) and archive.strip() and len(archive) <= 256)
                and type(value.get("include_supporting_facts", False)) is bool
                and type(value.get("include_ids", False)) is bool
                and type(value.get("include_chunks", False)) is bool
                and type(value.get("include_hot", False)) is bool
                and isinstance(value.get("extra_queries", []), list) and len(value.get("extra_queries", [])) <= 8
                and all(isinstance(q,str) and q.strip() and len(q)<=4000 for q in value.get("extra_queries", []))
                and ("types" not in value or valid_types(value["types"]))):
            if archive is not None and value.get("include_ids"):
                raise Rejected("archive_ids_not_allowed")
            return op
    elif isinstance(op, str) and op in HISTORY_ARGS and valid_history_request(op, value):
        return op
    elif op == "history-sources":
        ids = value.get("source_ids")
        if (keys == {"op", "source_ids"} and isinstance(ids, list) and 1 <= len(ids) <= 64
                and all(isinstance(item, str) and HISTORY_SOURCE_UUID.fullmatch(item) for item in ids)):
            return op
        raise Rejected("invalid_history_source_ids")
    elif op == "tools-list" and keys == {"op"}:
        return op
    elif op in ("save-fact", "group-entities"):
        return op
    elif op == "fact-get" and keys == {"op", "memory_id"}:
        if isinstance(value["memory_id"], str):
            return op
    elif op == "fact-correct":
        for field in sorted(FACT_CORRECTION_FIELDS - keys):
            invalid([field], "Missing required field")
        for field, item in value.items():
            if field not in ({"op"} | FACT_CORRECTION_FIELDS | FACT_CORRECTION_OPTIONAL):
                invalid([field], "Unknown correction field")
            if item is None and field in FACT_CORRECTION_OPTIONAL - {"reviewed_observations"}:
                continue
            if not isinstance(item, str) or not item.strip():
                invalid([field], "Expected nonblank text")
        if not HISTORY_SOURCE_UUID.fullmatch(value["memory_id"]):
            invalid(["memory_id"], "Use an existing fact UUID")
        if not valid_hash(value["expected_revision"].lower()):
            invalid(["expected_revision"], "Use the fact's current SHA-256 revision")
        return op
    elif op == "observation-get" and keys == {"op", "logical_id"}:
        if isinstance(value["logical_id"], str):
            return op
    elif op == "observation-retire":
        if not isinstance(value.get("logical_id"), str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", value["logical_id"]):
            invalid(["logical_id"], "Use the observation's logical ID")
        if type(value.get("expected_revision")) is not int or value["expected_revision"] < 1:
            invalid(["expected_revision"], "Expected a positive integer revision")
        for field in sorted(keys - {"op", "logical_id", "expected_revision", "request_id"}):
            invalid([field], "Unknown retirement field")
        if "request_id" in value:
            token = value["request_id"]
            prefix = value["logical_id"] + "/"
            if not isinstance(token, str) or not token.startswith(prefix) or not HISTORY_SOURCE_UUID.fullmatch(token[len(prefix):]):
                invalid(["request_id"], "Use logical_id/UUID to reuse an existing request")
        return op
    elif op == "receipt" and matches(keys, {"op", "filename"}, {"sha256"}):
        markdown_name(value["filename"])
        if "sha256" not in value or valid_hash(value["sha256"]):
            return op
    elif op == "submit" and keys == {"op", "filename", "sha256", "markdown"}:
        markdown_name(value["filename"])
        if valid_hash(value["sha256"]) and isinstance(value["markdown"], str) and value["markdown"]:
            return op
    elif op == "review-prep" and matches(keys, {"op"}, {"review_id"}):
        if "review_id" not in value or isinstance(value["review_id"], str) and 0 < len(value["review_id"].strip()) <= 256:
            return op
    elif op in ("bootstrap", "hot-read"):
        optional = {"files", "meta_only"}
        if op == "bootstrap":
            optional.add("include_soul")
        files = value.get("files", [])
        if (matches(keys, {"op"}, optional) and isinstance(files, list)
                and len(files) <= len(HOT_NAMES) and all(isinstance(name, str) and name in HOT_NAMES for name in files)
                and len(files) == len(set(files)) and type(value.get("meta_only", False)) is bool
                and type(value.get("include_soul", True)) is bool):
            return op
    elif op == "hot-edit":
        for field in sorted(keys - {"op", "edits", "request_id", "replaces", "review_id"}):
            invalid([field], "Unknown hot edit field")
        for field in ("request_id", "replaces", "review_id"):
            if field in value and (not isinstance(value[field], str) or not value[field].strip() or len(value[field]) > 256):
                invalid([field], "Expected nonblank text up to 256 characters")
        edits = value.get("edits")
        if not isinstance(edits, list) or not edits:
            invalid(["edits"], "Provide one or more edits")
        for i, edit in enumerate(edits):
            path = ["edits", i]
            if not isinstance(edit, dict):
                invalid(path, "Expected a hot edit object")
            required = {"file", "before", "content"} if "content" in edit else {"file", "old", "new"}
            for field in sorted(required - edit.keys()):
                invalid([*path, field], "Missing required field")
            for field, item in edit.items():
                if field not in required | {"before", "request_id"} or not isinstance(item, str):
                    invalid([*path, field], "Unexpected field or value type for this edit")
            if edit["file"] not in HOT_NAMES:
                invalid([*path, "file"], "Use a writable hot-memory file name")
            if "before" in edit and not valid_hash(edit["before"]):
                invalid([*path, "before"], "Expected a SHA-256 revision")
            if "old" in edit and not edit["old"]:
                invalid([*path, "old"], "Supply the unique original span")
            if "request_id" in edit and (not edit["request_id"].strip() or len(edit["request_id"]) > 256):
                invalid([*path, "request_id"], "Expected nonblank text up to 256 characters")
        return op
    raise Rejected("invalid_request")


def installed_binding(manifest, adapter, host, role):
    return next((row for row in manifest.get("bindings", [])
                 if (row["adapter"], row["host"], row["role"]) == (adapter, str(host), role)), None)


def web_cli_config(product, role, host):
    host = Path(host).resolve(strict=True)
    identity = json.loads((host / "gemini-web-cli-binding.json").read_text("utf-8-sig"))
    manifest = json.loads((product / "installed.json").read_text("utf-8-sig"))
    binding = installed_binding(manifest, "gemini-web-cli", host, role)
    if (any(identity.get(key) != expected for key, expected in
            (("schema", 1), ("root", str(product)), ("role", role)))
            or binding is None or binding.get("purpose") not in (None, "web-cli")):
        raise Rejected("invalid_gemini_web_cli_binding")
    config = json.loads((host / "config.json").read_text("utf-8-sig"))
    token = json.loads((host / "secrets.json").read_text("utf-8-sig"))["bridge_token"]
    port = config["port"]
    if type(port) is not int or not 1024 <= port <= 65535 or not re.fullmatch(r"gwb_[A-Za-z0-9_-]{43}", token):
        raise Rejected("invalid_gemini_web_cli_binding")
    return host, port, token


def web_cli_review(binding, value):
    if not binding.web_cli:
        raise Rejected("gemini_web_cli_not_paired")
    _, port, token = web_cli_config(binding.root.parent, binding.role, binding.web_cli)
    request = Request(f"http://127.0.0.1:{port}/internal/memory-review/source",
                      json.dumps(value["request"]).encode("utf-8"),
                      {"Content-Type": "application/json", "Authorization": "Bearer " + token,
                       "X-Gemini-Review-Handle": value["handle"]})
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=34) as response:
            raw = response.read(LIMIT + 1)
    except HTTPError as exc:
        if exc.code == 409:
            try:
                detail = json.loads(exc.read(4096)).get("detail")
            except (ValueError, AttributeError):
                detail = None
            if isinstance(detail, str):
                raise Rejected("review_unavailable", path=["request"], reason=detail) from exc
        raise Rejected({401: "review_handle_unavailable", 403: "review_handle_unavailable",
                        413: "request_fewer_sources"}.get(exc.code, "review_unavailable")) from exc
    if len(raw) > LIMIT:
        raise Rejected("request_fewer_sources")
    return {"ok": True, "result": json.loads(raw)}


class Binding:
    def __init__(self, product, role, web_cli=None, *, shared_app=False):
        product = Path(product).resolve(strict=True)
        marker = product / "installed.json"
        if (marker.resolve(strict=True) != marker
                or json.loads(marker.read_text("utf-8-sig")).get("product") != "memory-core-distribution-v1"):
            raise Rejected("invalid_product_root")
        self.root = product / "core"
        from importlib.machinery import EXTENSION_SUFFIXES

        package = self.root / "src" / "memory_core"
        source = next((package / ("policy" + suffix) for suffix in EXTENSION_SUFFIXES
                       if (package / ("policy" + suffix)).is_file()), package / "policy.py")
        if package.resolve(strict=True) != package or source.resolve(strict=True) != source:
            raise Rejected("invalid_product_root")
        sys.path.insert(0, str(package.parent))
        from memory_core import policy

        module_path = Path(policy.__file__).resolve(strict=True)
        if not module_path.samefile(source):
            raise Rejected("invalid_core_binding")
        for name in ("policy.json", "roles.json"):
            config = self.root / "config" / name
            if config.resolve(strict=True) != config or not config.is_file():
                raise Rejected("invalid_core_binding")
        self.policy = policy
        self.role = role
        self.shared_app = shared_app
        self.web_cli = web_cli_config(product, role, web_cli)[0] if web_cli else None
        with policy.using_root(self.root):
            policy.resolve_role(role)

    def receipt(self, filename, expected):
        from memory_core.host_gapp import receipt

        return receipt(self.role, filename, expected)

    def submit(self, value):
        from memory_core.ingest import SubmissionError
        from memory_core.host_gapp import submit

        try:
            row = submit(self.role, value["filename"], value["markdown"], value["sha256"])
        except SubmissionError as exc:
            raise Rejected(str(exc)) from exc
        if isinstance(row.get("detail"), str):
            row = {**row, "detail": row["detail"][:2048]}
        return row

    def dispatch(self, value):
        op = validate(value)
        if op == "mc21":
            return web_cli_review(self, value)
        if self.web_cli and not self.shared_app and op in {"review-prep", "submit", "receipt"}:
            raise Rejected("use_the_native_review_ticket")
        with self.policy.using_root(self.root):
            if op == "auto-recall":
                from memory_core.host_gapp import automatic_recall

                return {"ok": True, "text": automatic_recall(
                    self.role, value["query"], binding=self.web_cli or self.root)}
            if op == "query":
                from memory_core.hindsight_client import explicit_recall

                query, archive = value["query"], value.get("archive")
                profile = self.policy.resolve_role(self.role, "recall")
                if archive is not None and (archive == profile["bank_id"] or archive not in profile["read_only_archives"]):
                    raise Rejected("archive_not_allowed")
                if "extra_queries" in value or "include_hot" in value:
                    from memory_core.mcp_common import dispatch_recall
                    args = {k:v for k,v in value.items() if k != "op"}
                    return {"ok": True, "text": json.dumps(dispatch_recall(self.role,args), ensure_ascii=False)}
                text = explicit_recall(self.role, query, archive, value.get("include_supporting_facts", False),
                                       include_ids=value.get("include_ids", False),
                                       include_chunks=value.get("include_chunks", False), types=value.get("types"))
                return {"ok": True, "text": text}
            if op in HISTORY_ARGS:
                from memory_core.mcp_common import dispatch

                args = {key: value[key] for key in HISTORY_ARGS[op] if key in value}
                return {"ok": True, "result": dispatch(self.role, op.replace("-", "_"), args)}
            if op == "history-sources":
                from memory_core.hindsight_client import read_history_sources

                return {"ok": True, "result": read_history_sources(self.role, value["source_ids"])}
            if op == "tools-list":
                from memory_core.mcp_common import tool_definitions

                return {"ok": True, "result": tool_definitions(
                    self.role, include_fact_tools=True, include_observation_tools=True)}
            if op in CORE_ACTIONS:
                from memory_core.mcp_common import dispatch
                from memory_core.hindsight_client import curation_content

                args = {key: item for key, item in value.items() if key != "op"}
                if op == "fact-correct":
                    for field in ("event_date", "occurred_start", "occurred_end", "mentioned_at"):
                        if args.get(field) is not None:
                            try:
                                curation_content(args["text"], {field: args[field]})
                            except (ValueError, OverflowError) as exc:
                                invalid([field], str(exc))
                    if "reviewed_observations" in args and not valid_hash(args["reviewed_observations"]):
                        invalid(["reviewed_observations"], "Use the review token from the conflict receipt")
                try:
                    return {"ok": True, "result": dispatch(self.role, CORE_ACTIONS[op], args)}
                except ValueError as exc:
                    if op == "group-entities":
                        raise
                    raise Rejected("core_validation_failed", path=["text" if op == "save-fact" else "memory_id" if op.startswith("fact-") else "logical_id"],
                                   reason=str(exc)) from exc
            if op == "receipt":
                return {"ok": True, "receipt": self.receipt(value["filename"], value.get("sha256"))}
            if op == "submit":
                return {"ok": True, "receipt": self.submit(value)}
            return self.hot(op, value)

    def hot(self, op, value):
        from memory_core import hot

        files = value.get("files", [])
        meta = value.get("meta_only", False)
        if op == "bootstrap":
            result = hot.bootstrap(self.role, files or None, meta_only=meta, include_soul=value.get("include_soul", True))
        elif op == "review-prep":
            from memory_core.host_gapp import prepare_review

            result = prepare_review(self.role, value.get("review_id"),
                                    LIMIT - len(b'{"ok":true,"bundle":}'))
        elif op == "hot-read":
            return {"ok": True, "files": hot.execute(self.role, "read", files, None, meta_only=meta)}
        else:
            payload = {key: item for key, item in value.items() if key != "op"}
            if "request_id" not in payload and any("request_id" not in item for item in payload["edits"]):
                scope = str(self.web_cli or self.root) + "\0" + self.role
                payload["request_id"] = sha256((scope + "\0" + json.dumps(
                    payload, ensure_ascii=False, sort_keys=True)).encode("utf-8")).hexdigest()
            return {"ok": True, "files": hot.execute(self.role, "batch-edit", [], StringIO(json.dumps(payload)))}
        if "error" in result:
            return {"ok": False, **result}
        return {"ok": True, "bundle": result}


def handle(binding, value):
    try:
        result = binding.dispatch(value)
        frame(result)
        return result
    except Rejected as exc:
        return {**error(str(exc)), **({"path": exc.path, "reason": exc.reason} if exc.path is not None else {})}
    except PermissionError:
        return {**error("role_capability_required"), "path": ["op"], "reason": "The bound role lacks this capability"}
    except (ValueError, KeyError, TypeError) as exc:
        path = [str(exc.args[0])] if isinstance(exc, KeyError) and exc.args else []
        return {**error("core_validation_failed"), "path": path, "reason": str(exc)}
    except OSError as exc:
        return {**error("core_io_failed"), "path": [],
                "reason": exc.strerror or "The bound Core could not complete local I/O"}
    except RuntimeError as exc:
        return {**error("core_runtime_failed"), "path": ["op"], "reason": str(exc)}


def serve(binding, requests, replies, *, ignore_invalid_frames=False):
    while True:
        try:
            value = receive(requests)
        except EOFError:
            return
        except (OSError, ValueError) as exc:
            write(replies, error(str(exc) if isinstance(exc, Rejected) else "invalid_frame"))
            if not ignore_invalid_frames or isinstance(exc, Rejected):
                return
        else:
            write(replies, handle(binding, value))


def client_request(args):
    op = args.op
    if op == "mc21":
        return {"op": op, "handle": args.handle, "request": json.loads(args.request)}
    if op == "auto-recall":
        return {"op": op, "query": args.query}
    if op == "query":
        return {"op": op, "query": args.query, "archive": args.archive,
                "include_supporting_facts": args.include_supporting_facts, "include_ids": args.include_ids,
                "include_chunks": getattr(args, "include_chunks", False),
                **({"extra_queries": args.extra_queries} if getattr(args, "extra_queries", None) else {}),
                **({"include_hot": True} if getattr(args, "include_hot", False) else {}),
                **({"types": args.types} if getattr(args, "types", None) else {})}
    if op in HISTORY_ARGS:
        return {"op": op, **{key: getattr(args, key) for key in HISTORY_ARGS[op]
                             if getattr(args, key, None) is not None}}
    if op == "history-sources":
        return {"op": op, "source_ids": args.source_ids}
    if op == "tools-list":
        return {"op": op}
    if op == "fact-get":
        return {"op": op, "memory_id": args.memory_id}
    if op == "observation-get":
        return {"op": op, "logical_id": args.logical_id}
    if op == "submit":
        raw = sys.stdin.buffer.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise Rejected("payload_too_large")
        return {"op": op, "filename": args.filename, "sha256": args.sha256 or sha256(raw).hexdigest(),
                "markdown": raw.decode("utf-8")}
    if op == "receipt":
        return {"op": op, "filename": args.filename, **({"sha256": args.sha256} if args.sha256 else {})}
    if op in ("bootstrap", "hot-read"):
        return {"op": op, "files": args.files, "meta_only": args.meta_only,
                **({"include_soul": not args.no_soul} if op == "bootstrap" else {})}
    if op in ("hot-edit", "fact-correct", "observation-retire", "save-fact", "group-entities"):
        raw = sys.stdin.buffer.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise Rejected("payload_too_large")
        payload = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(payload, dict) or "op" in payload:
            raise Rejected("invalid_request")
        return {"op": op, **payload}
    if op == "review-prep" and args.review_id is not None:
        return {"op": op, "review_id": args.review_id}
    return {"op": op}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, help="Installed Gemini App profile")
    commands = parser.add_subparsers(dest="op", required=True)
    stdio = commands.add_parser("stdio")
    stdio.add_argument("--product-root", type=Path, required=True)
    stdio.add_argument("--role", required=True)
    stdio.add_argument("--web-cli-profile", type=Path)
    stdio.add_argument("--shared-app", action="store_true")
    query = commands.add_parser("query")
    query.add_argument("--archive")
    query.add_argument("--include-supporting-facts", action="store_true")
    query.add_argument("--include-ids", action="store_true")
    query.add_argument("--include-chunks", action="store_true")
    query.add_argument("--extra-query", dest="extra_queries", action="append")
    query.add_argument("--include-hot", action="store_true")
    query.add_argument("--types", action="append", choices=MEMORY_TYPES)
    query.add_argument("query")
    search = commands.add_parser("search-history", help="Ranked full-text and exact dialogue search")
    search.add_argument("query", nargs="?")
    search.add_argument("--target", choices=HISTORY_TARGETS, required=True)
    search.add_argument("--start-date")
    search.add_argument("--end-date")
    memory_type = search.add_mutually_exclusive_group()
    memory_type.add_argument("--type", choices=MEMORY_TYPES)
    memory_type.add_argument("--types", action="append", choices=MEMORY_TYPES)
    search.add_argument("--time-field", choices=HISTORY_TIMES)
    search.add_argument("--entity-id")
    search.add_argument("--memory-id")
    search.add_argument("--include-causal", action="store_true", default=None)
    document = commands.add_parser("read-document")
    document.add_argument("document_id")
    document.add_argument("--view", choices=("original", "chunks"), required=True)
    document.add_argument("--chunk-id")
    for entry in (search, document):
        entry.add_argument("--limit", type=int)
        entry.add_argument("--offset", type=int)
    for field in ("char-offset", "max-chars", "chunk-index", "window"):
        document.add_argument("--" + field, type=int)
    commands.add_parser("auto-recall").add_argument("query")
    commands.add_parser("history-sources").add_argument("source_ids", nargs="+")
    commands.add_parser("fact-get").add_argument("memory_id")
    commands.add_parser("observation-get").add_argument("logical_id")
    commands.add_parser("fact-correct")
    commands.add_parser("save-fact")
    commands.add_parser("group-entities")
    commands.add_parser("tools-list")
    commands.add_parser("observation-retire")
    for op in ("receipt", "submit"):
        entry = commands.add_parser(op)
        entry.add_argument("--filename", required=True)
        entry.add_argument("--sha256")
    for op in ("bootstrap", "hot-read"):
        entry = commands.add_parser(op)
        entry.add_argument("--meta-only", action="store_true")
        if op == "bootstrap":
            entry.add_argument("--no-soul", action="store_true")
        entry.add_argument("files", nargs="*")
    commands.add_parser("review-prep").add_argument("--review-id")
    commands.add_parser("hot-edit")
    mc21 = commands.add_parser("mc21")
    mc21.add_argument("handle")
    mc21.add_argument("request")
    args = parser.parse_args()

    try:
        if args.op == "stdio":
            binding = Binding(args.product_root, args.role, args.web_cli_profile, shared_app=args.shared_app)
            serve(binding, sys.stdin.buffer, sys.stdout.buffer, ignore_invalid_frames=True)
        else:
            if args.profile is None:
                parser.error("--profile is required")
            # Isolated Python does not put the script directory on sys.path.
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from deploy import load, paired_binding, runtime

            profile = args.profile.resolve(strict=True)
            binding = paired_binding(load(profile), runtime(profile))
            result = handle(binding, client_request(args))
            if result.get("ok") is not True:
                write(sys.stderr.buffer, result)
                return 2
            if args.op in ("query", "auto-recall"):
                sys.stdout.buffer.write((result["text"] + "\n").encode("utf-8"))
            elif args.op in {"mc21", "history-sources", "tools-list"} or args.op in CORE_ACTIONS or args.op in HISTORY_ARGS:
                write(sys.stdout.buffer, result["result"])
            else:
                key = {"bootstrap": "bundle", "review-prep": "bundle", "hot-read": "files", "hot-edit": "files"}
                payload = result[key.get(args.op, "receipt")]
                write(sys.stdout.buffer, payload)
                if args.op == "submit" and payload["status"] not in {"pending", "confirmed", "duplicate_content"}:
                    return 2
    except (EOFError, OSError, ValueError, KeyError) as exc:
        code = str(exc) if isinstance(exc, Rejected) else "transport_unavailable"
        write(sys.stderr.buffer, error(code))
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
