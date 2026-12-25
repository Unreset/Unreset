"""Fixed-role bridge used by the local Cordis plugin. JSON over UTF-8 stdin/stdout."""

import json

from pathlib import Path
import sys


sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core" / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from memory_core import hot, mcp_common, policy
from memory_core.review21 import PAGE_FIELDS
import control
from memory_core import host_dsh as review
from memory_core.review_turns import INTENT_SCHEMA
from memory_core.review_contract import submission_payload_schema


def obj(props=None, required=()):
    return {"type": "object", "additionalProperties": False, "properties": props or {}, "required": list(required)}


STRING = {"type": "string", "minLength": 1}
NUMBER = {"type": "integer", "minimum": 0}
ARCHIVE = {"archive_sources": ("Read the verified current native branch through an event index.", obj({"through": NUMBER}, ("through",)))}
MC = {
    "prepare": ("Prepare or resume the original MC 2.1 batch on a user request, contextual goodnight or native pressure notice. Supply a focused question in query to look up old memory.", obj({"query": STRING, "batch": STRING, "finish_turn": {"type":"boolean"}, "submission_intent": INTENT_SCHEMA})),
    "source": ("Read frozen originals by ID, index or sequential page, or inspect old memory by ID. Choose one mode.",
               obj({"batch":STRING, "index":{"type":"boolean"}, "uid":STRING,
                    "uids":{"type":"array","items":STRING},"history":{"type":"array","items":STRING}, **PAGE_FIELDS})),
    "submit": ("Submit an MC 2.1 draft or its revision patches. Include facts and edits, and either integration or a zero_fact_reason for empty facts. Optional observations and revision-guarded fact_corrections. Set finish_turn=true on final handoff.", obj({"batch":STRING,"payload":submission_payload_schema(), "finish_turn":{"type":"boolean"}}, ("batch","payload"))),
    "status": ("Read this role's MC receipts. Use prepare with the original batch ID to resume it.", obj({"batch":STRING})),
    "rotation_status": ("Read the current DSH session's latest native pressure sample, MC batch and resulting checkpoint.",obj()),
}


def run(role, operation, request):
    profile = policy.resolve_role(role)
    caps = profile["capabilities"]
    args, native = request.get("args", {}), request.get("native", {})
    if operation == "tools":
        specs = mcp_common.tool_definitions(role, include_fact_tools=True, include_observation_tools=True)
        if "hot_read" in caps and "ingest" in caps:
            specs.extend({"name": name, "description": desc, "inputSchema": schema}
                         for name, (desc, schema) in ARCHIVE.items())
        if "review" in caps:
            specs.extend({"name": name, "description": desc, "inputSchema": schema} for name, (desc,schema) in MC.items())
        return specs
    if operation == "pressure_policy":
        settings = policy.load_policy()["automatic_review"]
        return {"early":settings["early_ratio"], "native":settings.get("dsh_native_compression_ratio",0.90),
                "idleSeconds":settings["idle_seconds"]}
    if operation in ("review_turn_end", "review_turn_reconcile"):
        return review.terminal(role, native, reconcile=operation == "review_turn_reconcile")
    if operation.startswith("rotation_"):
        return review.rotation(role, operation, args, native)
    if operation in MC:
        return review.control_call(role, operation, args, native, style=request.get("receipt", "summary"))
    if operation == "opening":
        sections = []
        if native.get("bootstrap") and "hot_read" in caps:
            packet = hot.bootstrap(role)
            if "error" in packet:
                raise ValueError(packet["error"])
            for label, row in [(hot.SOUL_FILE, packet["soul"]), *packet["hot_files"].items()]:
                if row is None or "content" not in row:
                    raise ValueError("Resident original unavailable: " + label)
            sections.append(hot.format_opening(packet))
        if args.get("query") and "recall" in caps:
            from memory_core.hindsight_client import auto_recall
            try:
                recalled = auto_recall(role, args["query"][:4000], event_host="dsh")
            except (OSError, ValueError, RuntimeError):
                recalled = ""
            if recalled:
                sections.append(recalled)
        return "\n\n".join(filter(None, sections))
    return mcp_common.dispatch(role, operation, args, scope=native.get("scope"), call_id=native.get("call"))


if __name__ == "__main__":
    try:
        if sys.argv[2] == "hold_rotation":
            control.hold_rotation(sys.argv[1], json.loads(sys.stdin.buffer.readline())["scope"])
            sys.exit(0)
        result = run(sys.argv[1], sys.argv[2], json.loads(sys.stdin.buffer.read()))
        sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))
    except Exception as exc:
        sys.stderr.buffer.write((type(exc).__name__ + ": " + str(exc)).encode("utf-8", "replace"))
        sys.exit(2)
