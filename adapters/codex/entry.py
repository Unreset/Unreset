"""Codex MCP and native Stop/PreCompact hook entrypoint."""
import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import sys

from runtime import ADAPTER, ROLE, STATE, SETTINGS
from memory_core.host_switch import check_codex
from memory_core import mcp_common
from memory_core.common import canonical
from memory_core.host_review import bind_review
from memory_core.host_codex import accepted_frame, bound_batch
from memory_core.mc_unified import call as mc_call
from memory_core.native import PREPARE, REVIEW_FINAL, SERVER, STATUS, SUBMIT, hook_history, verify
from memory_core.review import open_control as core_control
from memory_core.review21 import PAGE_FIELDS, receipt_text
from memory_core.review_contract import submission_payload_schema
from memory_core.review_turns import INTENT_SCHEMA, deliver_receipt
from turn_signal import control_ledger

PROMPTS = json.loads(Path(__file__).with_name("prompts.json").read_bytes())

DESKTOP_RECEIPTS = "codex:desktop"


def read_settings(folder):
    return json.loads((folder / "settings.json").read_bytes())


@contextmanager
def open_control(folder, *, remote=False):
    settings = read_settings(folder)
    with core_control("codex", ROLE, folder, native_home=settings["codex"],
                      installed=settings["installed"], remote=False) as control:
        bind_review(control, ROLE, remote=remote)
        yield control


def read_scope(folder, name, args, meta):
    if meta and name in ("recall", "search_history", "get_fact", "get_observation"):
        try:
            snap = verify(Path(read_settings(folder)["codex"]), meta, name, args)
        except (ValueError, KeyError, OSError):
            return None  # Unbound read-only clients keep UUID access only.
        return f"codex:{snap.thread}"
    return None


def hot_call(folder, name, args, meta):
    if name not in mcp_common.WRITE_TOOLS:
        return mcp_common.dispatch(ROLE, name, args, scope=read_scope(folder, name, args, meta))
    snap = verify(Path(read_settings(folder)["codex"]), meta, name, args)
    return mcp_common.dispatch(ROLE, name, args, scope=f"codex:{snap.thread}", call_id=snap.call)


def deliver_desktop_receipt(control, batch, text):
    from desktop_receipt import show

    try:
        return deliver_receipt(control_ledger(control), batch, DESKTOP_RECEIPTS,
                               lambda: show("codex", batch, text))
    except (OSError, sqlite3.Error):
        return "pending"


def save_submission(control, args, snap):
    return control.call_bound(SUBMIT, args, snap)


def native_handoff(control, event, *, notify=False, style="summary"):
    last = event.get("last_assistant_message")
    if not isinstance(last, str) or REVIEW_FINAL not in last:
        return None
    snap, turns = hook_history(control.home, event, final=last)
    bound = bound_batch(control, snap)
    if bound is None:
        return None
    batch = bound["batch"]

    def report(message, *, terminal=False, language="zh"):
        text = message if terminal else PROMPTS["batch_label"].format(message, batch)
        if notify:
            from desktop_receipt import show
            if terminal:
                delivery = deliver_desktop_receipt(control, batch, text)
                reply = {"continue": False}
                if delivery not in ("delivered", "already_delivered"):
                    default = ("Memory saved (batch {0}). The desktop popup did not appear and is pending delivery."
                               if language == "en" else "记忆已保存（批号 {0}），弹窗未弹出，待补送。")
                    reply["systemMessage"] = PROMPTS.get("receipt_delivery_pending", default).format(batch)
                return reply
            else:
                show("codex", batch, text)
        return {"continue": False, "systemMessage": text}

    accepted = turns[-1].final
    draft_count = sum(bool(item and REVIEW_FINAL in item["content"]) for item in accepted)
    try:
        result = accepted_frame(control, snap, last, batch)
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error) as error:
        # Do not expose source quotes or native paths in errors shown to the user.
        if draft_count == 1 and str(error) == "invalid terminal review frame":
            return {"decision": "block", "reason": PROMPTS["invalid_final"]}
        return report(PROMPTS["unverified"])
    if result.get("state") == "queued":
        return {"continue": False}
    if result.get("state") in ("lookup_pending", "lookup_required"):
        return report(PROMPTS["lookup_pending"])
    if result.get("state") == "needs_patch":
        if draft_count == 1:
            correction = {key: result[key] for key in ("batch", "revision", "issues", "patch_issues", "path_format") if key in result}
            return {"decision": "block", "reason": PROMPTS["patch"]
                    + canonical(correction)}
        return report(PROMPTS["draft_pending"])
    if result.get("state") == "support_check_pending" and draft_count == 1:
        retry = {"batch": batch, "payload": {"revision": result["revision"], "confirm": True}}
        return {"decision": "block", "reason": result["message"] + "\n" + canonical(retry)}
    reviews = {key: item["detail"] for key, item in result.get("fact_corrections", {}).items()
               if item["state"] == "needs_review"}
    if reviews and draft_count == 1:
        return {"decision": "block", "reason": PROMPTS["review_corrections"] + "\n" + canonical(reviews)}
    from memory_core.policy import load_policy
    language = load_policy().get("language", "zh")
    text = receipt_text(result, style=style, language=language)
    return report(text, terminal=bool(result.get("complete")), language=language)


def flush_desktop_receipt(folder):
    from memory_core.policy import load_policy
    from memory_core.review_turns import pending_receipts

    settings = read_settings(folder)
    if settings.get("desktop_receipt") is not True:
        return
    with open_control(folder) as control:
        ledger = control_ledger(control)
        for batch in pending_receipts(ledger, DESKTOP_RECEIPTS):
            row = control.batch(batch)
            result = control.summary(row)
            if result.get("complete"):
                text = receipt_text(result, style=settings.get("receipt", "summary"),
                                    language=load_policy().get("language", "zh"))
                deliver_desktop_receipt(control, batch, text)
                return


async def serve(folder):
    import anyio
    from mcp import types
    from mcp.server import Server
    from mcp.server.stdio import stdio_server

    specs = {
        PREPARE: ("Open a review for a contextual goodnight, an explicit review request, or a native review event. "
                  "Use query to look back and batch to resume.",
                  {"batch": {"type": "string"}, "query": {"type": "string", "minLength": 1, "maxLength": 4000},
                   "submission_intent": INTENT_SCHEMA, "finish_turn": {"type": "boolean"}}),
        "source": ("Retrieve original messages from the active review by UID or message short number, "
                   "request its compact index, or read old-memory sources by IDs returned by a lookup. "
                   "Choose uid, uids, index, history, or sequential paging with offset, limit, char_offset and max_chars.",
                   {"uid": {"type": "string"}, "uids": {"type": "array", "minItems": 1, "maxItems": 24,
                            "items": {"type": "string"}}, "index": {"const": True},
                    "history": {"type": "array", "minItems": 1, "maxItems": 12, "items": {"type": "string"}},
                    **PAGE_FIELDS}),
        SUBMIT: ("Submit the original batch's structured draft or revision patch. Follow the contract returned by prepare. Set finish_turn=true for a final handoff.",
                 {"batch": {"type": "string"}, "payload": submission_payload_schema(), "finish_turn": {"type": "boolean"}}),
        STATUS: ("Read receipts; use batch to read the same installed role's receipt from another thread.", {"batch":{"type":"string"}}),
    }
    definitions = [types.Tool(name=name, description=description, inputSchema={
        "type": "object", "properties": properties, "required": ["batch", "payload"] if name == SUBMIT else [],
        "additionalProperties": False,
    }, annotations=types.ToolAnnotations(readOnlyHint=name in ("source", STATUS),
                                         destructiveHint=name == SUBMIT, openWorldHint=False))
        for name, (description, properties) in specs.items()]
    for spec in mcp_common.tool_definitions(ROLE, include_fact_tools=True, include_observation_tools=True):
        definitions.append(types.Tool(**spec, annotations=types.ToolAnnotations(
            readOnlyHint=spec["name"] not in mcp_common.WRITE_TOOLS,
            destructiveHint=spec["name"] in mcp_common.WRITE_TOOLS,
            openWorldHint=False)))

    server = Server(SERVER)

    @server.list_tools()
    async def list_tools():
        return definitions

    def dispatch(name, args, meta):
        check_codex(SETTINGS, (meta or {}).get("threadId") or (meta or {}).get("sessionId"))
        if name in mcp_common.SPECS or name in mcp_common.MAINTENANCE_TOOLS:
            return hot_call(folder, name, args, meta)
        if name in mcp_common.RECALL_TOOLS:
            try:
                return {"result": mcp_common.dispatch(ROLE, name, args, scope=read_scope(folder, name, args, meta))}
            except Exception as exc:
                raise ValueError(f"{name} unavailable") from exc
        if (name not in specs or set(args) - set(specs[name][1])
                or name == SUBMIT and not {"batch", "payload"} <= args.keys()):
            raise ValueError("invalid tool arguments")
        settings = read_settings(folder)
        remote = name in (PREPARE, SUBMIT) or name == "source" and "history" in args
        with open_control(folder, remote=remote) as control:
            def invoke(operation, arguments):
                snap = verify(control.home, meta, operation, arguments)
                if operation == SUBMIT:
                    return save_submission(control, arguments, snap)
                return control.call_bound(operation, arguments, snap, deliver_materials=False)

            result = mc_call(name, args, invoke)
            if name == PREPARE and "batch" in result:
                result = control.prepare_materials(result, result["batch"])
            if name in (PREPARE, SUBMIT) and result.get("complete") and (
                    settings.get("desktop_receipt") is True or args.get("finish_turn") is True):
                from memory_core.policy import load_policy

                batch = result["batch"]
                message = receipt_text(result, style=settings.get("receipt", "summary"),
                                       language=load_policy().get("language", "zh"))
                delivery = (deliver_desktop_receipt(control, batch, message)
                            if settings.get("desktop_receipt") is True else "mcp_result")
                if args.get("finish_turn") is True:
                    result = dict(result, display=message, desktop_receipt=delivery)
                if delivery not in ("delivered", "already_delivered", "mcp_result"):
                    result = dict(result, desktop_receipt="pending",
                                  message=PROMPTS["receipt_delivery_pending"].format(batch))
            return result

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        try:
            from memory_core.review_contract import validate_mcp_input
            validate_mcp_input({tool.name: tool.inputSchema for tool in definitions}, name, arguments)
        except ValueError as error:
            return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=str(error))])
        try:
            metadata = server.request_context.meta
            meta = metadata.model_dump(by_alias=True, exclude_none=True) if metadata is not None else None
            result = await anyio.to_thread.run_sync(dispatch, name, arguments, meta)
            return types.CallToolResult(content=[types.TextContent(type="text", text=canonical(result))])
        except ValueError as error:
            return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=str(error))])
        except (TypeError, KeyError, OSError, sqlite3.Error) as error:
            return types.CallToolResult(isError=True, content=[types.TextContent(
                type="text", text=f"codex_runtime_error ({type(error).__name__}): retry the original call.")])

    async with stdio_server() as (receive, send):
        await server.run(receive, send, server.create_initialization_options())


def main(folder=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=("mcp", "hook"))
    args = parser.parse_args()
    folder = folder or STATE
    if args.kind == "mcp":
        import anyio
        anyio.run(serve, folder)
        return
    try:
        event = json.loads(sys.stdin.buffer.read())
        result = {}
        if event.get("hook_event_name") in ("Stop", "PreCompact"):
            check_codex(SETTINGS, event.get("session_id"))
            from memory_core.runtime_event import observe as record_event
            settings = read_settings(folder)
            enabled = event["hook_event_name"] == "Stop" and settings.get("desktop_review21") is True
            terminal = enabled and isinstance(event.get("last_assistant_message"), str) and REVIEW_FINAL in event["last_assistant_message"]
            with open_control(folder, remote=terminal) as control:
                result = native_handoff(control, event, notify=settings.get("desktop_receipt") is True,
                                        style=settings.get("receipt", "summary")) if terminal else None
                if result is None and (settings.get("watermark") is True or settings.get("idle") is True):
                    from rotation import observe
                    try:
                        result = observe(control, event, watermark=settings.get("watermark") is True,
                                         idle_enabled=settings.get("idle") is True)
                    except (ValueError, OSError, TypeError, KeyError, sqlite3.Error):
                        record_event("codex", ROLE, "early_review", "waterline", "execution", "failed", host_key=folder)
                        raise
                    if result:
                        record_event("codex", ROLE, "early_review", "waterline", "execution", "recovered", host_key=folder)
                    if result.get("decision") == "block":
                        result["reason"] += PROMPTS["guide"].format((ADAPTER / "instructions.md").as_posix())
        print(json.dumps(result or {}))
    except (ValueError, OSError, TypeError, KeyError, sqlite3.Error) as error:
        print("Codex Memory Control hook: " + type(error).__name__, file=sys.stderr)
        print("{}")


if __name__ == "__main__":
    main()
