"""Local FastAPI bridge server: Gemini v1beta API <-> Chrome Extension WS <-> Companion GUI."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import secrets
import subprocess
import sqlite3
import sys
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from bridge.gemini_sse import (
    DEFAULT_MODELS,
    build_gemini_chunk,
    estimate_tokens,
    extract_latest_user_turn,
    format_sse_frame,
    parse_slash_directive,
)
from bridge.browser_scheduler import BrowserScheduler
from bridge.browser_transport import BrowserTransport, BrowserTurn, STOP_TIMEOUT_S, TERMINAL_EVENTS, keep_system_awake, turn_identity
from bridge.internal_turns import DISCORD_ID
from bridge.browser_usage import UsageWindows, read_usage_rows
from bridge.internal_turns import InternalTurn, InternalTurns
from bridge.media_store import MediaStore
import subprocess
from bridge.features import native_review, native_review_source, role_memory, role_rotation
from bridge.features.updater import (
    APP_VERSION as BRIDGE_VERSION,
    MIN_EXTENSION_VERSION,
    check_for_updates,
    is_extension_outdated,
    read_cached_update_status,
)
from bridge.protocols.openai_chat import (
    build_openai_chat_completion,
    build_openai_models_response,
    build_openai_stream_chunk,
    format_openai_sse_done,
    format_openai_sse_frame,
    openai_chat_to_gemini_body,
)

PROJECT_ROOT = Path(os.environ.get("GEMINI_BRIDGE_ROOT", Path(__file__).resolve().parent.parent)).resolve()
CONFIG_PATH = PROJECT_ROOT / "config.json"
SECRETS_PATH = PROJECT_ROOT / "secrets.json"
MEDIA_DIR = PROJECT_ROOT / "media"
HANDOFFS_DIR = PROJECT_ROOT / "handoffs"
LOGS_DIR = PROJECT_ROOT / "logs"
PROFILES_DIR = PROJECT_ROOT / "profiles"
USAGE_LEDGER_PATH = LOGS_DIR / "usage.jsonl"
STATIC_DIR = Path(__file__).resolve().parent / "static"

LOGS_DIR.mkdir(parents=True, exist_ok=True)
HANDOFFS_DIR.mkdir(parents=True, exist_ok=True)
MEDIA_DIR.mkdir(parents=True, exist_ok=True)
PROFILES_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("gemini_bridge")
TURN_ACTIVITY_GRACE_S = 15.0
COMPLETION_UNFREEZE_INTERVAL_S = 10.0


def load_or_create_token() -> str:
    if SECRETS_PATH.exists():
        try:
            data = json.loads(SECRETS_PATH.read_text(encoding="utf-8"))
            tok = data.get("bridge_token")
            if isinstance(tok, str) and tok.strip():
                return tok.strip()
        except Exception:
            pass
    tok = "gwb_" + secrets.token_urlsafe(32)
    SECRETS_PATH.write_text(json.dumps({"bridge_token": tok}, indent=2) + "\n", encoding="utf-8")
    return tok


def load_config() -> Dict[str, Any]:
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to parse config.json, using defaults: %s", exc)
    return {
        "host": "127.0.0.1",
        "port": 18765,
        "profiles": {
            "root_dir": str(PROFILES_DIR),
            "active": "default",
            "items": {
                "default": {
                    "label": "Main Account",
                    "mcp_app_name": "Local Shell Mcp",
                    "chip_query": "Local",
                }
            },
        },
        "mcp_prefix": {
            "mode": "manual",
            "app_name": "Local Shell Mcp",
            "chip_query": "Local",
            "trigger_chip": True,
            "fallback_plain_prefix": "@Local Shell Mcp ",
            "extra_prefix": "",
            "extra_prefix_scope": "first_turn",
        },
        "media": {"auto_open_image": False, "min_capture_px": 128},
        "stream": {"settle_ms": 1000, "turn_timeout_s": 600},
        "context_guard": {
            "soft_warn_turns": 30,
            "soft_warn_tokens": 120000,
            "hard_warn_turns": 60,
            "hard_warn_tokens": 250000,
            "est_tokens_per_tool_card": 2000,
            "auto_handoff": False,
            "handoff_prompt": (
                "Summarize our current session into a compact handoff brief (<1200 words) for a fresh chat: "
                "1) Goal & constraints, 2) Completed actions & verified facts (exact paths/hosts/ports), "
                "3) Pending items & open errors, 4) Immediate next step. Do not call any tools."
            ),
        },
    }


def save_config(cfg: Dict[str, Any]) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


@dataclass
class ExtensionConnection:
    ws: WebSocket
    client_id: str
    profile_id: str
    connected_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    version: str = ""
    build_fingerprint: str = ""
    turn_journal: int = 0
    rotation_proof: str = ""
    tab_id: Optional[int] = None
    url: str = ""
    active_model: str = ""
    thinking_level: str = ""
    available_models: List[str] = field(default_factory=list)
    available_thinking_levels: List[str] = field(default_factory=list)
    chat_mode: str = ""
    aa_stats: Dict[str, Any] = field(default_factory=lambda: {"totalClicks": 0, "todayClicks": 0})
    editor_ready: bool = False
    owner_turn_snapshot: Optional[Tuple[str, int]] = None
    doc_id: str = ""
    conn_epoch: int = 0
    hello_received: bool = False
    superseded: bool = False


@dataclass(frozen=True)
class BrowserTarget:
    profile: str
    conversation: str
    client_id: Optional[str]
    doc_id: str


@dataclass
class SessionMetrics:
    turn_count: int = 0
    tool_card_count: int = 0
    est_input_tokens: int = 0
    est_output_tokens: int = 0
    pending_handoff_brief: str = ""
    last_handoff_path: str = ""
    last_failed_prompt: str = ""
    last_error: str = ""
    role_memory_sent: bool = False
    pending_rotation_context: str = ""
    rotation_source: Optional[role_rotation.NativeReview] = None
    native_rotation_source: tuple[str, str] | None = None
    new_chat_mode: str = ""
    completed_response_ids: set[str] = field(default_factory=set)
    role_review: Optional[role_rotation.NativeReview] = None
    review_outline: str = ""
    recent_discord: role_rotation.RecentDiscordTurns = field(default_factory=role_rotation.RecentDiscordTurns)
    role_memory_session: str = field(default_factory=lambda: uuid.uuid4().hex)

    def total_est_tokens(self, tokens_per_tool: int = 2000) -> int:
        return self.est_input_tokens + self.est_output_tokens + self.tool_card_count * tokens_per_tool

def read_native_session_metrics(path) -> Dict[Tuple[str, str], SessionMetrics]:
    sessions, _, _ = load_usage_ledger(path)
    return sessions


def load_usage_ledger(path) -> Tuple[Dict[Tuple[str, str], SessionMetrics], set[Tuple[str, str]], UsageWindows]:
    sessions: Dict[Tuple[str, str], SessionMetrics] = {}
    bindings: set[Tuple[str, str]] = set()
    usage = UsageWindows()
    now = datetime.now(timezone.utc)
    for row in read_usage_rows(path):
        usage.add(row, now)
        profile = row.get("profile_id")
        remembered = row.get("role_memory_injected")
        if isinstance(profile, str) and profile and isinstance(remembered, str):
            if re.fullmatch(r"[A-Za-z0-9_-]+", remembered):
                bindings.add((profile, remembered))
        native_id = row.get("native_conversation_id")
        if not all(isinstance(x, str) and re.fullmatch(r"[A-Za-z0-9_-]+", x) for x in (native_id, profile)):
            continue
        try:
            if "native_review" in row:
                restored = role_rotation.restore_review(native_id, row["native_review"])
                sessions.setdefault((profile, native_id), SessionMetrics()).role_review = restored
                continue
            snapshot = row["native_session"]
            count, cards, in_t, out_t = [snapshot[k] for k in ("count", "cards", "in", "out")]
            if not all(type(x) is int and x >= 0 for x in (count, cards, in_t, out_t)):
                continue
        except (KeyError, TypeError, ValueError):
            continue
        session = sessions.setdefault((profile, native_id), SessionMetrics())
        session.turn_count, session.tool_card_count = count, cards
        session.est_input_tokens, session.est_output_tokens = in_t, out_t
        native_response = row.get("native_response_id")
        if isinstance(native_response, str) and native_response:
            if len(session.completed_response_ids) >= 512:
                session.completed_response_ids.pop()
            session.completed_response_ids.add(native_response)
    return sessions, bindings, usage


def take_startup_turn_handoff():
    raw = os.environ.pop("GEMINI_BRIDGE_STARTUP_TURNS_ONCE", "")
    if not raw:
        return None
    try:
        handoff = json.loads(raw)
        profile, native_id = handoff["profile"], handoff["native_id"]
        tab, turns = handoff["tab"], handoff["turns"]
        if (not isinstance(profile, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", profile)
                or not isinstance(native_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", native_id)
                or type(tab) is not int or tab < 0 or type(turns) is not int or turns < 0):
            return None
    except (ValueError, KeyError, TypeError):
        return None
    return profile, native_id, tab, turns, time.monotonic() + 60


def apply_startup_turn_handoff(state, ext):
    handoff = state.startup_turn_handoff
    if handoff is None:
        return
    profile, native_id, tab, turns, expires = handoff
    if time.monotonic() > expires or profile != state.active_profile_id():
        state.startup_turn_handoff = None
        return
    if ext.profile_id != profile or not ext.url or ext.tab_id is None:
        return
    current = role_rotation.current_conversation(ext)
    # An authenticated tab can emit one transient app root before it reports its stable conversation.
    if not current and ext.url.split("?")[0].rstrip("/") == "https://gemini.google.com/app":
        return
    state.startup_turn_handoff = None
    if ext.tab_id != tab or current != native_id:
        return
    metrics = state.session_for(ext)
    metrics.turn_count = max(metrics.turn_count, turns)
    logger.info("Startup turn-count handoff accepted; turns=%d", metrics.turn_count)


class BridgeState:
    def __init__(self, *, durable_discord_turns: bool = False) -> None:
        self.token: str = load_or_create_token()
        self.config: Dict[str, Any] = load_config()
        self.media_store = MediaStore(MEDIA_DIR)
        self.browser = BrowserScheduler()
        self.internal_turns = InternalTurns(
            USAGE_LEDGER_PATH.with_name("rotation-dialogue.sqlite") if durable_discord_turns else None
        )
        self.turn_tasks: set[asyncio.Task] = set()
        self.native_sessions, self.role_bindings, self.usage = load_usage_ledger(USAGE_LEDGER_PATH)
        self.rotation_dialogue = role_rotation.RotationDialogue(USAGE_LEDGER_PATH.with_name("rotation-dialogue.sqlite"))
        self.memory_review = native_review.NativeReviewHost(self.rotation_dialogue.path)
        self.startup_turn_handoff = take_startup_turn_handoff()
        self.extensions: Dict[str, ExtensionConnection] = {}
        self.companions: List[WebSocket] = []
        self.fresh_sessions: Dict[Tuple[str, str], SessionMetrics] = {}
        self.transport = BrowserTransport()
        self.next_conn_epoch = 0
        self.latest_tab_epoch: Dict[Tuple[str, int], int] = {}
        self.pending_requests: Dict[str, Tuple[ExtensionConnection, asyncio.Future, str]] = {}
        self.official_usage: Dict[str, Dict[str, Any]] = {}  # profile_id -> usage dict
        self.quota_notices: Dict[str, Dict[str, Any]] = {}  # profile_id -> notice dict
        self.started_at: float = time.time()

    def active_profile_id(self) -> str:
        return str((self.config.get("profiles") or {}).get("active") or "default")

    def get_active_extension(self) -> Optional[ExtensionConnection]:
        return self.get_extension(self.active_profile_id())

    def get_extension(self, target_profile: str) -> Optional[ExtensionConnection]:
        # Never fall back to another account's extension when the selected profile is offline.
        matching = [
            c for c in self.extensions.values()
            if c.profile_id == target_profile and c.hello_received and not getattr(c, "superseded", False)
        ]
        if not matching:
            return None
        matching.sort(key=lambda c: (c.editor_ready, bool(c.url), c.last_seen), reverse=True)
        return matching[0]

    def capture_target(self, profile: str) -> BrowserTarget:
        ext = self.get_extension(profile)
        return self.extension_target(ext) if ext is not None else BrowserTarget(profile, "", None, "")

    def extension_target(self, ext: ExtensionConnection) -> BrowserTarget:
        client_id = getattr(ext, "client_id", None)
        if not client_id:
            client_id = next((key for key, item in self.extensions.items() if item is ext), None)
        return BrowserTarget(ext.profile_id, role_rotation.current_conversation(ext),
                             client_id, getattr(ext, "doc_id", ""))

    def resolve_target(self, target: BrowserTarget) -> Optional[ExtensionConnection]:
        if target.client_id is None:
            return None
        ext = self.extensions.get(target.client_id)
        if (ext and ext.hello_received and not getattr(ext, "superseded", False) and ext.profile_id == target.profile
                and role_rotation.current_conversation(ext) == target.conversation
                and getattr(ext, "doc_id", "") == target.doc_id):
            return ext
        return None

    def fresh_key(self, ext: ExtensionConnection) -> Tuple[str, str]:
        return ext.profile_id, getattr(ext, "doc_id", "") or getattr(ext, "client_id", "")

    def session_for(self, ext: ExtensionConnection) -> SessionMetrics:
        native_id = role_rotation.current_conversation(ext)
        if native_id:
            key = (ext.profile_id, native_id)
            metrics = self.native_sessions.setdefault(key, SessionMetrics())
            metrics.role_memory_sent = key in self.role_bindings
            return metrics
        return self.fresh_sessions.setdefault(self.fresh_key(ext), SessionMetrics())

    def snapshot_session(self, ext: Optional[ExtensionConnection]) -> SessionMetrics:
        if ext is not None:
            native_id = role_rotation.current_conversation(ext)
            metrics = (self.native_sessions.get((ext.profile_id, native_id)) if native_id
                       else self.fresh_sessions.get(self.fresh_key(ext)))
            if metrics is not None:
                return metrics
        return SessionMetrics()

    def observe_native_metrics(self, ext: ExtensionConnection) -> SessionMetrics:
        metrics = self.session_for(ext)
        owner_turns = ext.owner_turn_snapshot
        if owner_turns and owner_turns[0] == role_rotation.current_conversation(ext):
            measured = owner_turns[1]
            if measured > metrics.turn_count:
                metrics.turn_count = measured
                if metrics.est_input_tokens == 0:
                    metrics.est_input_tokens = measured * 1200
        return metrics

    def mark_native_fresh(self, ext: ExtensionConnection, opened: Dict[str, Any], context: str = "",
                          source: Optional[role_rotation.NativeReview] = None) -> SessionMetrics:
        url = str(opened.get("url") or "")
        if not re.fullmatch(r"https://gemini\.google\.com/app/?(?:[?#].*)?", url):
            raise RuntimeError("Fresh Gemini browser route was not confirmed.")
        ext.url = url
        ext.owner_turn_snapshot = None
        ext.thinking_level = ""
        ext.available_thinking_levels = []
        metrics = SessionMetrics(pending_rotation_context=context, rotation_source=source)
        self.fresh_sessions[self.fresh_key(ext)] = metrics
        return metrics

    def bind_submitted_native_turn(
        self, profile: str, fresh_key: Tuple[str, str], native_id: str, metrics: SessionMetrics,
    ) -> bool:
        key = (profile, native_id)
        existing = self.native_sessions.get(key)
        if existing is not None and existing is not metrics:
            return False
        self.native_sessions[key] = metrics
        if self.fresh_sessions.get(fresh_key) is metrics:
            self.fresh_sessions.pop(fresh_key)
        metrics.pending_rotation_context = ""
        return True

    def resolve_prefix_settings(self, profile: Optional[str] = None) -> Dict[str, Any]:
        mcp = dict(self.config.get("mcp_prefix") or {})
        profiles_cfg = self.config.get("profiles") or {}
        items = profiles_cfg.get("items") or {}
        prof = items.get(profile or self.active_profile_id()) or {}
        if prof.get("mcp_app_name"):
            mcp["app_name"] = prof["mcp_app_name"]
            mcp["fallback_plain_prefix"] = f"@{prof['mcp_app_name']} "
        if prof.get("chip_query"):
            mcp["chip_query"] = prof["chip_query"]
        return mcp

    async def record_usage_event(
        self,
        profile_id: str,
        model_label: str,
        tool_cards: int,
        est_in: int,
        est_out: int,
        role_memory_injected: str = "",
        native_conversation_id: str = "",
        native_response_id: str = "",
        session: Optional[SessionMetrics] = None,
    ) -> None:
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "profile_id": profile_id or "default",
            "model_label": model_label or "Unknown",
            "turns": 1,
            "tool_cards": int(tool_cards),
            "est_in_tokens": int(est_in),
            "est_out_tokens": int(est_out),
        }
        if role_memory_injected:
            entry["role_memory_injected"] = role_memory_injected
        if native_conversation_id and session is not None:
            entry["native_conversation_id"] = native_conversation_id
            entry["native_response_id"] = native_response_id
            entry["native_session"] = {
                "count": session.turn_count, "cards": session.tool_card_count,
                "in": session.est_input_tokens, "out": session.est_output_tokens,
            }
        self.usage.add(entry)
        try:
            await asyncio.to_thread(self.append_usage_entry, entry)
        except OSError:
            logger.warning("Failed to append the local usage ledger.")

    @staticmethod
    def append_usage_entry(entry: Dict[str, Any], *, checkpoint: bool = False) -> None:
        with USAGE_LEDGER_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            if checkpoint:
                fh.flush()
                os.fsync(fh.fileno())

    async def record_native_review(self, profile: str, review: role_rotation.NativeReview) -> None:
        entry = {"profile_id": profile, "native_conversation_id": review.conversation,
                 "native_review": role_rotation.review_checkpoint(review)}
        await asyncio.to_thread(self.append_usage_entry, entry, checkpoint=True)

    async def retire_rotation_handoff(self, profile, session) -> None:
        if session.native_rotation_source is not None:
            owner, conversation = session.native_rotation_source
            if owner == profile:
                ledger = self.memory_review.sources
                job = await asyncio.to_thread(ledger.job, profile, conversation)
                if job and job.get("handoff_pending"):
                    await asyncio.to_thread(ledger.save_job, profile, conversation, dict(job, handoff_pending=False))
                session.native_rotation_source = None
        review = session.rotation_source
        if review is None:
            return
        review.handoff_pending = False
        try:
            await self.record_native_review(profile, review)
        except OSError:
            review.handoff_pending = True
            logger.warning("Could not checkpoint consumption of the rotation handoff.")
        else:
            session.rotation_source = None

    async def load_rotation_dialogue(self, profile, conversation, session) -> None:
        try:
            recent, notice_id, outline = await asyncio.to_thread(self.rotation_dialogue.read, profile, conversation)
        except (OSError, sqlite3.Error, ValueError):
            logger.warning("Could not read the local rotation dialogue.")
            return
        if not session.recent_discord.rows:
            session.recent_discord = recent
        if session.role_review and session.role_review.notice_id == notice_id and not session.review_outline:
            session.review_outline = outline

    async def remember_discord_turn(self, profile, conversation, session, owner_text, answer,
                                   *, owner_files=0, reply_files=0, source_messages=None) -> None:
        if not conversation or not (owner_text.strip() or owner_files) or not (answer.strip() or reply_files):
            return
        if session.recent_discord.scope != (profile, conversation):
            await self.load_rotation_dialogue(profile, conversation, session)
        session.recent_discord.remember(profile, conversation, owner_text, answer,
                                        owner_files=owner_files, reply_files=reply_files,
                                        source_messages=source_messages)
        try:
            await asyncio.to_thread(self.rotation_dialogue.write, profile, conversation,
                                    recent=session.recent_discord.rows)
        except (OSError, sqlite3.Error):
            logger.warning("Could not checkpoint the recent Discord turns.")

    def summarize_usage(self, profile_id: Optional[str] = None) -> Dict[str, Any]:
        pid = profile_id or self.active_profile_id()
        return {
            "profile_id": pid,
            "official": self.official_usage.get(pid),
            "quota_notice": self.quota_notices.get(pid),
            **self.usage.summarize(pid),
        }

    def snapshot(self) -> Dict[str, Any]:
        ext = self.get_active_extension()
        session = self.snapshot_session(ext)
        cg = self.config.get("context_guard") or {}
        t_per_card = int(cg.get("est_tokens_per_tool_card") or 2000)
        est_total = session.total_est_tokens(t_per_card)
        soft_tok = int(cg.get("soft_warn_tokens") or 120000)
        hard_tok = int(cg.get("hard_warn_tokens") or 250000)
        soft_turns = int(cg.get("soft_warn_turns") or 30)
        hard_turns = int(cg.get("hard_warn_turns") or 60)

        level = "ok"
        if session.turn_count >= hard_turns or est_total >= hard_tok:
            level = "hard"
        elif session.turn_count >= soft_turns or est_total >= soft_tok:
            level = "soft"

        cached_update = read_cached_update_status(
            PROJECT_ROOT,
            current_version=BRIDGE_VERSION,
            config=self.config,
        )
        ext_outdated = bool(ext and is_extension_outdated(ext.version, MIN_EXTENSION_VERSION))

        return {
            "ok": True,
            "bridge_version": BRIDGE_VERSION,
            "min_extension_version": MIN_EXTENSION_VERSION,
            "extension_outdated": ext_outdated,
            "update": cached_update.to_dict() if cached_update else None,
            "uptime_s": int(time.time() - self.started_at),
            "active_profile": self.active_profile_id(),
            "extension_connected": ext is not None,
            "connected_extensions": [
                {
                    "client_id": c.client_id,
                    "profile_id": c.profile_id,
                    "url": c.url,
                    "active_model": c.active_model,
                    "editor_ready": c.editor_ready,
                }
                for c in self.extensions.values()
                if c.hello_received and not c.superseded
            ],
            "extension": (
                {
                    "client_id": ext.client_id,
                    "profile_id": ext.profile_id,
                    "version": ext.version,
                    "tab_id": ext.tab_id,
                    "url": ext.url,
                    "active_model": ext.active_model,
                    "thinking_level": ext.thinking_level,
                    "available_models": ext.available_models,
                    "available_thinking_levels": ext.available_thinking_levels,
                    "chat_mode": ext.chat_mode,
                    "aa_stats": ext.aa_stats,
                    "editor_ready": ext.editor_ready,
                }
                if ext
                else None
            ),
            "config": self.config,
            "session": {
                "turn_count": session.turn_count,
                "tool_card_count": session.tool_card_count,
                "est_input_tokens": session.est_input_tokens,
                "est_output_tokens": session.est_output_tokens,
                "est_total_tokens": est_total,
                "guard_level": level,
                "soft_warn_turns": soft_turns,
                "soft_warn_tokens": soft_tok,
                "hard_warn_turns": hard_turns,
                "hard_warn_tokens": hard_tok,
                "has_pending_handoff": bool(session.pending_handoff_brief),
                "last_handoff_path": session.last_handoff_path,
                "busy": self.browser.busy(),
            },
            "usage": self.summarize_usage(),
            "media_count": len(self.media_store.list_media()),
        }

    async def broadcast_companion(self, payload: Dict[str, Any]) -> None:
        if not self.companions:
            return
        dead: List[WebSocket] = []
        raw = json.dumps(payload, ensure_ascii=False)
        for ws in list(self.companions):
            try:
                await ws.send_text(raw)
            except Exception:
                dead.append(ws)
        for ws in dead:
            if ws in self.companions:
                self.companions.remove(ws)

    async def send_ext_request(
        self,
        ext: ExtensionConnection,
        message: Dict[str, Any],
        timeout_s: float = 25.0,
        *,
        target: Optional[BrowserTarget] = None,
    ) -> Dict[str, Any]:
        if target is not None and self.resolve_target(target) is not ext:
            raise RuntimeError("Target Gemini conversation changed before the command.")
        if ext.client_id not in self.extensions or ext.superseded or not ext.hello_received:
            raise ConnectionError("Target Gemini browser disconnected.")
        if self.transport.needs_idle(ext) and message["type"] not in {"STOP_TURN", "INSPECT_DOM", "GET_STATUS"}:
            raise RuntimeError("Gemini page idle state is unconfirmed.")
        req_id = "req_" + uuid.uuid4().hex[:10]
        message["requestId"] = req_id
        if ext.doc_id:
            message.setdefault("profileId", ext.profile_id)
            message.setdefault("tabId", ext.tab_id)
            message.setdefault("docId", ext.doc_id)
            message.setdefault("connEpoch", ext.conn_epoch)
            message.setdefault("nativeConversationId",
                               target.conversation if target is not None else role_rotation.current_conversation(ext))
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Dict[str, Any]] = loop.create_future()
        self.pending_requests[req_id] = (ext, fut, message["type"])
        try:
            logger.info("WS -> ext (%s): type=%s req=%s", ext.client_id, message.get("type"), req_id)
            await ext.ws.send_text(json.dumps(message, ensure_ascii=False))
            return await asyncio.wait_for(fut, timeout=timeout_s)
        finally:
            self.pending_requests.pop(req_id, None)


    def resolve_ext_request(self, connection: ExtensionConnection, message: Dict[str, Any]) -> None:
        request_id = message.get("requestId")
        pending = self.pending_requests.get(request_id) if isinstance(request_id, str) else None
        if pending is None:
            return
        owner, future, _ = pending
        if owner is connection and not future.done():
            future.set_result(message)

    def disconnect_transport(self, connection: ExtensionConnection, preserve_request_id: str = "") -> None:
        for browser_turn in self.transport.turns.values():
            browser_turn.lose_connection(connection)
        for request_id, (owner, future, _) in tuple(self.pending_requests.items()):
            if request_id != preserve_request_id and owner is connection and not future.done():
                future.set_exception(ConnectionError("Target Gemini browser disconnected."))

    def start_turn_task(self, awaitable) -> asyncio.Task:
        task = asyncio.create_task(awaitable)
        self.turn_tasks.add(task)
        task.add_done_callback(self.turn_tasks.discard)
        return task


state = BridgeState(durable_discord_turns=True)
app = FastAPI(title="Gemini Web Local Bridge", version="1.0.0")


# CORS alone does not stop a cross-origin web page from POSTing to localhost.
# Restrict browser-originated control requests to this bridge's own Companion UI.
def _trusted_companion_origin(origin: str) -> bool:
    port = int(state.config.get("port") or 18765)
    return origin in {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}


@app.middleware("http")
async def restrict_browser_control_origins(request: Request, call_next):
    origin = request.headers.get("origin")
    if request.url.path.startswith("/api/update"):
        return JSONResponse({"detail": "Update this adapter with the Memory Core installer."}, status_code=404)
    if request.url.path.startswith("/api/") and origin and not _trusted_companion_origin(origin):
        return JSONResponse({"detail": "Untrusted browser origin."}, status_code=403)
    return await call_next(request)


async def background_usage_sync(profile: str, expected: Optional[ExtensionConnection] = None) -> bool:
    async with state.browser.lease(background=True) as acquired:
        if not acquired or (state.config.get("usage") or {}).get("auto_sync_enabled") is False:
            return False
        ext = state.get_extension(profile)
        if ext is None or (expected is not None and ext is not expected):
            return False
        try:
            await state.send_ext_request(ext, {"type": "FETCH_OFFICIAL_USAGE"}, timeout_s=35.0)
            return True
        except Exception as exc:
            logger.debug("Background usage sync skipped: %s", exc)
            return False


@app.on_event("startup")
async def _start_periodic_usage_sync() -> None:
    async def _loop() -> None:
        while True:
            interval = int((state.config.get("usage") or {}).get("auto_sync_interval_s") or 300)
            await asyncio.sleep(max(60, interval))
            if (state.config.get("usage") or {}).get("auto_sync_enabled") is False:
                continue
            await background_usage_sync(state.active_profile_id())

    asyncio.create_task(_loop())


@app.on_event("startup")
async def _start_native_reviews() -> None:
    bridge = state

    async def scan():
        while True:
            await asyncio.sleep(5)
            await run_scheduled_reviews(bridge)

    bridge.native_review_scan = bridge.start_turn_task(scan())


@app.on_event("shutdown")
async def _stop_native_reviews() -> None:
    scan = getattr(state, "native_review_scan", None)
    if scan:
        scan.cancel()
        await asyncio.gather(scan, return_exceptions=True)


@app.on_event("shutdown")
async def _stop_memory_worker() -> None:
    await asyncio.to_thread(role_memory.close_workers)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:18765", "http://localhost:18765"],
    allow_methods=["*"],
    allow_headers=["*"],
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def verify_api_auth(request: Request) -> None:
    key = request.headers.get("x-goog-api-key") or ""
    if not key:
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            key = auth[7:].strip()
    if not key:
        key = request.query_params.get("key") or ""
    if not key or not secrets.compare_digest(key.encode(), state.token.encode()):
        raise HTTPException(status_code=401, detail="Invalid or missing local bridge API key.")


def format_status_markdown() -> str:
    snap = state.snapshot()
    ext = snap["extension"]
    sess = snap["session"]
    mcp = state.resolve_prefix_settings()
    usage = snap["usage"]
    official = usage.get("official") or {}
    r5 = usage["rolling_5h"]
    td = usage["today"]
    notice = usage.get("quota_notice")

    lines = [
        "### Gemini Web Bridge Status",
        f"- **Bridge**: healthy (`127.0.0.1:{state.config.get('port', 18765)}`, uptime {snap['uptime_s']}s)",
        f"- **Extension WS**: {'connected' if snap['extension_connected'] else 'DISCONNECTED'}",
        f"- **Active Profile**: `{snap['active_profile']}`",
        f"- **Active Gemini Web Model**: `{(ext or {}).get('active_model') or 'Unknown'}` | **Thinking Level**: `{(ext or {}).get('thinking_level') or 'Default'}` | **Mode**: `{(ext or {}).get('chat_mode') or 'Chat'}`",
        f"- **Active Tab**: `{(ext or {}).get('url') or 'None'}`",
        f"- **MCP Prefix**: mode=`{mcp.get('mode', 'always')}`, app=`{mcp.get('app_name', 'Local Shell Mcp')}`, trigger_chip=`{mcp.get('trigger_chip', True)}`",
        f"- **Session Context**: {sess['turn_count']} turns, {sess['tool_card_count']} tool cards, ~{sess['est_total_tokens']:,} est tokens (`{sess['guard_level']}`)",
        f"- **Local Ledger**: 5h={r5['turns']} turns / ~{r5['est_tokens']:,} tok | Today={td['turns']} turns / ~{td['est_tokens']:,} tok",
    ]
    if official.get("currentPct") is not None or official.get("weeklyPct") is not None:
        lines.append(
            f"- **Official Usage Limits**: Current={official.get('currentPct', '?')}% ({official.get('currentReset') or 'n/a'}) | "
            f"Weekly={official.get('weeklyPct', '?')}% ({official.get('weeklyReset') or 'n/a'})"
        )
    if notice:
        lines.append(f"- **Quota Notice**: {notice.get('message')}")
    aa = (ext or {}).get("aa_stats") or {}
    lines.append(
        f"- **Always Allow Clicks**: today={aa.get('todayClicks', 0)}, total={aa.get('totalClicks', 0)} | **Saved Media**: {snap['media_count']}"
    )
    return "\n".join(lines)


def format_usage_markdown(official_override: Optional[Dict[str, Any]] = None) -> str:
    usage = state.summarize_usage()
    off = official_override or usage.get("official") or {}
    r5 = usage["rolling_5h"]
    td = usage["today"]
    notice = usage.get("quota_notice")

    lines = [f"### Usage Report (`profile={usage['profile_id']}`)"]
    if off and (off.get("currentPct") is not None or off.get("weeklyPct") is not None):
        lines.append("#### Official Gemini Web Usage Limits")
        cur_pct = f"{off['currentPct']}% used" if off.get("currentPct") is not None else "n/a"
        wk_pct = f"{off['weeklyPct']}% used" if off.get("weeklyPct") is not None else "n/a"
        lines.append(f"- **Current usage**: `{cur_pct}` ({off.get('currentReset') or 'reset time unavailable'})")
        lines.append(f"- **Weekly limit**: `{wk_pct}` ({off.get('weeklyReset') or 'reset time unavailable'})")
        lines.append(f"- *Synced at*: `{off.get('fetchedAt', '')}`")
    else:
        note = off.get("note") or off.get("error") or "Not yet synced (click Refresh in Companion UI or ensure signed into Gemini Web)."
        lines.append(f"#### Official Gemini Web Usage Limits\n- {note}")

    if notice:
        lines.append(f"- **Active Rate-Limit Banner**: {notice.get('message')}")

    lines.append("#### Local Per-Profile Ledger")
    lines.append(
        f"- **Last 5 hours**: {r5['turns']} turns, {r5['tool_cards']} tool cards, ~{r5['est_tokens']:,} est tokens"
    )
    for model_name, stats in r5["by_model"].items():
        lines.append(f"  - `{model_name}`: {stats['turns']} turns, {stats['tool_cards']} tools, ~{stats['est_tokens']:,} tok")
    lines.append(
        f"- **Today**: {td['turns']} turns, {td['tool_cards']} tool cards, ~{td['est_tokens']:,} est tokens"
    )
    for model_name, stats in td["by_model"].items():
        lines.append(f"  - `{model_name}`: {stats['turns']} turns, {stats['tool_cards']} tools, ~{stats['est_tokens']:,} tok")
    return "\n".join(lines)


def count_owner_turn_for(origin, count_in_session):
    """Use identical eligibility for the DOM owner metric and bridge ledger."""
    return count_in_session and origin not in ("care", "control", "scheduled")


def external_error_diagnostic(event):
    """Classify only explicit transport metadata; never guess from message content."""
    if event.get("code") == "agent_error" and event.get("reason") == "PERMISSION_DENIED":
        return ("External service reported PERMISSION_DENIED. Local receipt is not established; "
                "check the original batch and authorized service status before any explicit retry.")
    return None


def external_error_message(event):
    original = event.get("error") or "Unknown Gemini Web error"
    diagnostic = external_error_diagnostic(event)
    return f"{original}\n{diagnostic}" if diagnostic else original


async def execute_web_turn(
    ext: ExtensionConnection,
    prompt_text: str,
    images: List[Dict[str, Any]],
    *,
    apply_prefix: bool,
    new_chat: bool = False,
    model_alias: str = "gemini-web",
    count_in_session: bool = True,
    failure_prompt: Optional[str] = None,
    role_memory_injected: bool = False,
    canonical_discord_answer: bool = False,
    internal_turn: Optional[InternalTurn] = None,
    target_session: Optional[SessionMetrics] = None,
    target: Optional[BrowserTarget] = None,
    carry_handoff: bool = False,
    require_native_mcp: bool = False,
    source_origin: str = "",
    source_messages=None,
    memory_review_config=None,
    scheduled_boundary: str | None = None,
    review_continuation=None,
    cli_follow=False,
    source_turn_id: str | None = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """Send a prompt to Gemini Web via extension WS and yield typed events."""
    turn_id = internal_turn.turn_id if internal_turn else source_turn_id or "turn_" + uuid.uuid4().hex[:12]
    target = target or state.extension_target(ext)
    if state.resolve_target(target) is not ext:
        yield {"kind": "error", "code": "target_changed",
               "error": "The target Gemini conversation changed before submission.", "unknown_state": False}
        return
    session = target_session if target_session is not None else state.session_for(ext)
    conversation = target.conversation
    count_owner_turn = count_owner_turn_for(source_origin, count_in_session)
    # Apply the handoff at submission so every normal first turn uses it.
    if count_in_session and not conversation and session.pending_rotation_context:
        prompt_text = session.pending_rotation_context + prompt_text
    pending_handoff = session.pending_handoff_brief if carry_handoff else ""
    if pending_handoff:
        prompt_text = f"[Session Handoff Brief]\n{pending_handoff}\n\n[User Request]\n{prompt_text}"
    role_profile = ext.profile_id
    fresh_key = state.fresh_key(ext)
    if state.transport.turns or state.transport.needs_idle(ext):
        yield {"kind": "error", "code": "idle_unconfirmed",
               "error": "Gemini page idle state is unconfirmed."}
        return
    browser_turn = BrowserTurn(turn_id, ext)
    durable_submission = bool(internal_turn and state.internal_turns.receipt_db
                              and DISCORD_ID.fullmatch(internal_turn.client_request_id))
    if durable_submission and (not browser_turn.modern or ext.turn_journal < 2):
        yield {"kind": "error", "code": "extension_reload_required",
               "error": "这条 Gemini 线路需要重载桥接扩展，原消息没有提交。", "unknown_state": False}
        return

    mcp = state.resolve_prefix_settings(ext.profile_id)
    stream_cfg = state.config.get("stream") or {}
    media_cfg = state.config.get("media") or {}
    timeout_s = float(stream_cfg.get("turn_timeout_s") or 600)
    host = state.memory_review
    tracking = bool(source_origin and source_native_config(role_profile))
    if tracking and source_turn_id is None:
        await asyncio.to_thread(host.sources.receive, turn_id, role_profile, source_origin, source_messages or [])
    handle = None
    terminal_outcome = None
    review_required = False
    if memory_review_config is not None and source_origin == "scheduled" and (not tracking or not browser_turn.modern):
        yield {"kind": "error", "code": "native_review_binding",
               "error": "记忆整理需要已连接并载入新版扩展的 Gemini 页。"}
        return
    if memory_review_config is not None and tracking and browser_turn.modern:
        legacy_pending = bool(session.role_review and session.role_review.authorized
                              and session.role_review.rounds_started >= 2 and session.role_review.status != "rotated")
        if legacy_pending and source_origin == "scheduled":
            yield {"kind": "error", "code": "legacy_review_pending",
                   "error": "旧版整理仍待原 Markdown 哈希回执。"}
            return
        previous = review_continuation
        if previous is None and conversation and not legacy_pending:
            previous = await asyncio.to_thread(host.sources.job, role_profile, conversation)
        saving_batch = None
        if previous and previous.get("phase") == "submitting" and previous.get("cli_ticket"):
            saving_batch = previous["batch"]
            previous = None
        if previous and previous.get("phase") == "submitting" and previous.get("draft"):
            # The saved terminal may already have committed. Verify it before
            # asking the model to author any continuation.
            await host.submit_saved(memory_review_config, previous, expected=previous)
            previous = await asyncio.to_thread(host.sources.job, role_profile, conversation)
        if previous and (previous.get("phase") in ("complete", "opening", "rotated", "superseded")
                         or (previous.get("phase") == "blocked" and not previous.get("batch"))
                         or (source_origin != "scheduled" and previous.get("phase") == "scheduled"
                             and (previous.get("boundary") or "").startswith("gemini-web:idle:"))):
            previous = None
        scheduled_boundary = (previous or {}).get("boundary") or scheduled_boundary
        resume_batch = (previous or {}).get("batch")
        handle = host.sign(browser_turn, timeout_s + TURN_ACTIVITY_GRACE_S,
                           boundary=scheduled_boundary, resume_batch=resume_batch, due=source_origin == "scheduled")
        host.handles[handle].journal = previous
        host.handles[handle].saving_batch = saving_batch
        host.handles[handle].legacy_pending = legacy_pending
        prompt_text += native_review.prompt_for(handle, boundary=scheduled_boundary, resume_batch=resume_batch,
                                                language=memory_review_config.get("language", "zh"),
                                                scheduled=source_origin == "scheduled",
                                                 final_error=(previous or {}).get("final_error"))
        review_required = source_origin == "scheduled"
        if review_required:
            apply_prefix = require_native_mcp = True

    payload = {
        **browser_turn.frame("SEND_PROMPT"),
        "nativeConversationId": conversation,
        "durableSubmission": durable_submission,
        "text": prompt_text,
        "images": images,
        "strictImages": canonical_discord_answer and bool(images),
        "awaitOwnerApproval": canonical_discord_answer,
        "countOwnerTurn": count_owner_turn,
        "trackReviewSource": tracking,
        "newChat": new_chat,
        "settleMs": max(800, int(stream_cfg.get("settle_ms") or 1000)),
        "turnTimeoutS": int(timeout_s),
        "minCapturePx": int(media_cfg.get("min_capture_px") or 128),
        "preferredMode": session.new_chat_mode or str(state.config.get("gemini_mode") or "task").lower(),
        "prefixConfig": {
            "apply": apply_prefix,
            "app_name": mcp.get("app_name", "Local Shell Mcp"),
            "chip_query": mcp.get("chip_query", "Local"),
            "trigger_chip": bool(mcp.get("trigger_chip", True)),
            "require_native": require_native_mcp,
            "extra_prefix": mcp.get("extra_prefix", ""),
            "extra_prefix_scope": mcp.get("extra_prefix_scope", "first_turn"),
        },
    }

    in_tokens = estimate_tokens(prompt_text) + len(images) * 258
    out_text_acc = ""
    review_stream = ""
    emitted_tool_notice = False
    mcp_mount = None
    saved_media_recs: List[Dict[str, Any]] = []
    media_failed = False

    if internal_turn is not None:
        if internal_turn.terminal is not None:
            if handle:
                host.close(handle)
            return
        internal_turn.browser_origin = browser_turn.origin
        internal_turn.submission.update(conversationId=conversation, url=ext.url)
        state.internal_turns.save(internal_turn)
        internal_turn.stage("submitted")
    async def bind_conversation(path) -> bool:
        nonlocal conversation
        if path is None:
            return True
        found = re.fullmatch(r"/app/([A-Za-z0-9_-]+)", path) if isinstance(path, str) else None
        if found is None or (conversation and conversation != found[1]):
            return False
        native_id = found[1]
        if count_in_session:
            if not state.bind_submitted_native_turn(role_profile, fresh_key, native_id, session):
                return False
            await state.retire_rotation_handoff(role_profile, session)
            if role_memory_injected:
                state.role_bindings.add((role_profile, native_id))
                session.role_memory_sent = True
            current = browser_turn.connection
            if turn_identity(current) == browser_turn.origin and not role_rotation.current_conversation(current):
                current.url = "https://gemini.google.com/app/" + native_id
        conversation = native_id
        return True

    state.transport.turns[turn_id] = browser_turn
    wake = keep_system_awake()
    wake.__enter__()
    try:
        if sys.platform == "win32":
            await asyncio.to_thread(unfreeze_browser_window, role_profile)
        if internal_turn:
            internal_turn.stamp("ws_dispatched")
        try:
            await ext.ws.send_text(json.dumps(payload, ensure_ascii=False))
        except Exception:
            browser_turn.lose_connection(ext)
        else:
            if pending_handoff:
                session.pending_handoff_brief = ""
        deadline = time.monotonic() + timeout_s + TURN_ACTIVITY_GRACE_S
        native_bound = False
        unfreeze_at = None

        while True:
            try:
                ev = browser_turn.events.get_nowait()
            except asyncio.QueueEmpty:
                current_deadline = browser_turn.recover_by if browser_turn.recover_by is not None else deadline
                now = time.monotonic()
                remaining = current_deadline - now
                if remaining <= 0:
                    session.last_failed_prompt = prompt_text if failure_prompt is None else failure_prompt
                    state.transport.uncertain.add(browser_turn.idle_key())
                    if browser_turn.recover_by is not None:
                        yield {"kind": "error", "code": "result_unknown", "unknown_state": True,
                               "error": "Gemini submission or completion is unknown. The turn was not resent."}
                    else:
                        yield {"kind": "error", "code": "timeout", "unknown_state": True,
                               "error": f"No confirmed Gemini activity for {int(timeout_s)}s."}
                    return
                if unfreeze_at is not None and browser_turn.recover_by is None and not browser_turn.terminal_received:
                    if now >= unfreeze_at:
                        await asyncio.to_thread(unfreeze_browser_window, role_profile)
                        unfreeze_at = time.monotonic() + COMPLETION_UNFREEZE_INTERVAL_S
                        continue
                    remaining = min(remaining, unfreeze_at - now)
                try:
                    ev = await asyncio.wait_for(browser_turn.events.get(), timeout=remaining)
                except asyncio.TimeoutError:
                    continue

            ev_type = ev.get("type")
            if ev_type == "_PROGRAM_FINISHED":
                receipt = host.handles[handle].program_receipt
                idle = browser_turn.terminal_received
                if not idle and browser_turn.modern:
                    idle, _ = await request_browser_stop(browser_turn)
                if idle:
                    terminal_outcome = "program_finished"
                    if tracking and native_bound:
                        await asyncio.to_thread(host.sources.program_end, turn_id)
                    acknowledge_browser_turn(browser_turn)
                else:
                    state.transport.uncertain.add(browser_turn.idle_key())
                receipt = dict(receipt, program_finished=idle)
                text = receipt["receipt_text"]
                yield {"kind": "delta", "text": ("\n\n" if out_text_acc and not canonical_discord_answer else "") + text}
                yield {"kind": "done", "final_text": text, "memory_receipt": receipt,
                       "bound_native_id": conversation, "generated_files": [], "tool_cards": 0,
                       "in_tokens": in_tokens, "out_tokens": estimate_tokens(text)}
                return
            if ev_type == "_WAKE":
                continue
            if ev_type == "_RESULT_UNKNOWN":
                state.transport.uncertain.add(browser_turn.idle_key())
                yield {"kind": "error", "code": "result_unknown", "unknown_state": True,
                       "error": "Gemini submission or completion is unknown. The turn was not resent."}
                return
            if ev_type == "_STOPPED":
                yield {"kind": "error", "code": ev["code"], "error": ev["error"], "unknown_state": not ev["idle"]}
                return
            if ev_type == "TURN_STAGE":
                stage = ev.get("stage", "")
                if stage == "window_completion_wait":
                    if sys.platform == "win32" and browser_turn.modern and type(ev.get("waiting")) is bool:
                        if not ev["waiting"]:
                            unfreeze_at = None
                        elif unfreeze_at is None:
                            unfreeze_at = time.monotonic() + COMPLETION_UNFREEZE_INTERVAL_S
                    continue
                if stage == "user_bound":
                    if durable_submission and (not internal_turn.submission.get("anchor")
                            or ev.get("nativeUserAnchor") != internal_turn.submission["anchor"]):
                        continue
                    if not await bind_conversation(ev.get("conversationPath")):
                        state.transport.uncertain.add(browser_turn.idle_key())
                        yield {"kind": "error", "code": "target_changed", "unknown_state": True,
                               "error": "Extension bound the turn to an unexpected Gemini conversation."}
                        return
                    native_bound = bool(ev.get("conversationPath"))
                    if tracking and native_bound:
                        await asyncio.to_thread(host.sources.bind, turn_id, role_profile, conversation,
                                                ev.get("nativeUserId"), ev.get("reviewBranch"),
                                                anchor=ev.get("nativeUserAnchor"))
                        if handle:
                            item = host.handles[handle]
                            item.observed_branch = ev.get("reviewBranch")
                            if item.boundary:
                                cutoff = (item.journal or {}).get("cutoff")
                                item.snapshot = await asyncio.to_thread(
                                    host.sources.snapshot_data, role_profile, conversation, turn_id, cutoff,
                                    observed=item.observed_branch)
                            item.bound_conversation = conversation
                if stage == "user_bound" or (stage == "native_active" and native_bound):
                    deadline = time.monotonic() + timeout_s + TURN_ACTIVITY_GRACE_S
                if stage == "user_bound" and internal_turn is not None:
                    if internal_turn.submission.get("anchor") and ev.get("nativeUserAnchor") == internal_turn.submission["anchor"]:
                        internal_turn.submission.update(conversationId=conversation,
                            url="https://gemini.google.com/app/" + conversation, nativeUserId=ev.get("nativeUserId"))
                        stamp_browser_phase(internal_turn, "web_bound", ev.get("at"))
                        state.internal_turns.save(internal_turn)
                    internal_turn.stage("running")
                if internal_turn is not None and stage in {"running", "generating", "tool_call"}:
                    if internal_turn.status == "submitted":
                        internal_turn.stage("running")
                    internal_turn.stage(stage)
                if stage == "tool_call" and not emitted_tool_notice:
                    emitted_tool_notice = True
                    if canonical_discord_answer or review_required or (handle and host.handles[handle].batch):
                        yield {"kind": "activity", "stage": "tool_call"}
                    else:
                        yield {"kind": "delta", "text": "\n> [Gemini Web: invoking MCP tool...]\n\n"}
                elif stage == "chip_fallback":
                    logger.warning("Turn %s chip fallback: %s", turn_id, ev.get("detail"))
                    mcp_mount = {"app": payload["prefixConfig"]["app_name"], "status": "option_missing"}
                elif stage == "chip_mounted":
                    logger.info("Turn %s native connector confirmed: %s", turn_id, ev.get("detail"))
            elif ev_type == "THOUGHT_DELTA":
                t_delta = ev.get("delta") or ""
                if t_delta:
                    if unfreeze_at is not None:
                        unfreeze_at = time.monotonic() + COMPLETION_UNFREEZE_INTERVAL_S
                    deadline = time.monotonic() + timeout_s + TURN_ACTIVITY_GRACE_S
                    if not review_required and not (handle and host.handles[handle].batch):
                        yield {"kind": "thought", "text": t_delta}
            elif ev_type == "STREAM_DELTA":
                delta = ev.get("delta") or ""
                if delta:
                    if unfreeze_at is not None:
                        unfreeze_at = time.monotonic() + COMPLETION_UNFREEZE_INTERVAL_S
                    deadline = time.monotonic() + timeout_s + TURN_ACTIVITY_GRACE_S
                    if handle:
                        review_stream += delta
                    else:
                        out_text_acc += delta
                    if internal_turn is not None and internal_turn.stages[-1] != "generating":
                        internal_turn.stage("running")
                        internal_turn.stage("generating")
                    if not canonical_discord_answer:
                        if handle:
                            visible = native_review.stream_reply(review_stream)
                            delta = visible[len(out_text_acc):]
                            out_text_acc = visible
                        if delta:
                            yield {"kind": "delta", "text": delta}
            elif ev_type in {"OUTPUT_IMAGES", "TURN_DONE"}:
                if ev_type == "TURN_DONE" and durable_submission and (
                    not internal_turn.submission.get("anchor")
                    or ev.get("nativeUserAnchor") != internal_turn.submission["anchor"]
                    or internal_turn.submission.get("cancelIntent")
                ):
                    yield {"kind": "error", "code": "result_unknown", "unknown_state": True,
                           "error": "Gemini completion did not match the persisted submission anchor."}
                    return
                if ev_type == "TURN_DONE" and not await bind_conversation(ev.get("conversationPath")):
                    state.transport.uncertain.add(browser_turn.idle_key())
                    yield {"kind": "error", "code": "target_changed", "unknown_state": True,
                           "error": "Extension returned a result for an unexpected Gemini conversation."}
                    return
                imgs = ev.get("images") or []
                auto_open = bool(media_cfg.get("auto_open_image", False))
                for img in imgs:
                    b64 = img.get("dataBase64")
                    if not b64:
                        continue
                    try:
                        rec = await asyncio.to_thread(
                            state.media_store.save_base64_image, b64,
                            mime_type=img.get("mimeType") or "image/png", source="gemini",
                            alt=img.get("alt") or "Generated Image",
                        )
                    except (OSError, ValueError, TypeError):
                        media_failed = True
                        continue
                    saved_media_recs.append(rec)
                    if auto_open:
                        open_local_path(Path(rec["path"]))
                    await state.broadcast_companion({"type": "MEDIA_ADDED", "item": rec})
            if ev_type == "TURN_ERROR":
                if internal_turn is None:
                    acknowledge_browser_turn(browser_turn)
                code = ev.get("code") or "turn_error"
                if native_bound and ev.get("unknownState") is not True and (
                        code in ("cancelled", "interrupted") or ev.get("reason") == "owner_web_stop"):
                    terminal_outcome = "interrupted"
                err_msg = external_error_message(ev)
                if internal_turn is not None:
                    stamp_browser_phase(internal_turn, "sw_received", ev.get("swReceivedAt"))
                if code == "stop_unconfirmed":
                    state.transport.uncertain.add(browser_turn.idle_key())
                if internal_turn is not None and ev.get("reason") == "owner_web_stop":
                    internal_turn.submission["cancelIntent"] = True
                if handle and (review_required or host.handles[handle].batch):
                    await host.event(memory_review_config, "prepare",
                                     "unavailable" if code == "mcp_unavailable" else "unverified",
                                     component="memory_mcp")
                if code not in {"cancelled", "stop_unconfirmed"}:
                    session.last_failed_prompt = prompt_text if failure_prompt is None else failure_prompt
                    session.last_error = f"[{code}] {err_msg}"
                yield {"kind": "error", "code": code, "error": err_msg,
                        "reason": ev.get("reason"),
                       "unknown_state": ev.get("unknownState") is True or code in {"timeout", "ws_disconnected"}}
                if internal_turn is not None:
                    acknowledge_browser_turn(browser_turn)
                return
            elif ev_type == "TURN_DONE":
                if native_bound and ev.get("nativeResponseId") and ev.get("conversationPath") == f"/app/{conversation}":
                    terminal_outcome = "normal"
                if internal_turn is not None:
                    stamp_browser_phase(internal_turn, "web_completed", ev.get("completedAt"))
                    stamp_browser_phase(internal_turn, "sw_received", ev.get("swReceivedAt"))
                    internal_turn.submission["nativeReplyId"] = ev.get("nativeResponseId")
                final_text = ev.get("finalText") or out_text_acc
                canonical = ev.get("finalText") if isinstance(ev.get("finalText"), str) else ""
                receipt = None
                source_final_ok = False
                if tracking and native_bound and (canonical or saved_media_recs) and ev.get("nativeResponseId"):
                    source_text = native_review.source_reply(canonical, source_origin, review=bool(handle))
                    source_final_ok = await asyncio.to_thread(
                        host.sources.finish, turn_id, canonical, source_text, ev["nativeResponseId"],
                        len(saved_media_recs), ev.get("reviewBranch"), native_user=ev.get("nativeUserId"),
                        anchor=ev.get("nativeUserAnchor"), cite_reply=source_origin not in ("care", "scheduled", "control"),
                    )
                program_reply = ""
                if handle:
                    item = host.handles[handle]
                    final_text, draft, final_error = native_review.split_final_detail(canonical)
                    if not canonical:
                        final_text = native_review.stream_reply(review_stream)
                    final_bound = bool(item.snapshot and item.journal and item.batch and native_bound and source_final_ok
                             and turn_identity(browser_turn.connection) == browser_turn.origin
                             and role_rotation.current_conversation(browser_turn.connection) == conversation
                            and ev.get("nativeResponseId") and ev.get("conversationPath") == f"/app/{conversation}")
                    if draft and final_bound and item.batch == draft["batch"]:
                        if cli_follow and source_origin == "cli":
                            receipt = await host.queue_cli(memory_review_config, item, draft)
                        else:
                            receipt = await host.submit(memory_review_config, item, draft)
                    if receipt:
                        reply = receipt.get("receipt_text")
                        verified = receipt.get("verified_receipt", receipt)
                        if reply and verified.get("complete") is True:
                            terminal_outcome = "program_finished"
                            receipt = dict(receipt, program_finished=True)
                            program_reply = reply
                        else:
                            program_reply = reply
                    elif item.program_receipt:
                        terminal_outcome = "program_finished"
                        receipt = dict(item.program_receipt, program_finished=True)
                        program_reply = receipt["receipt_text"]
                    elif (final_error and final_bound and final_error.get("batch") == item.batch
                          and not item.deferred and item.intent != "wait_for_confirmation"):
                        queued = await asyncio.to_thread(
                            host.sources.record_invalid_final, role_profile,
                            item.journal.get("job_conversation", conversation), item.journal, final_error)
                        if queued:
                            await host.event(memory_review_config, "submit", "unverified")
                        final_text = "\n\n".join(filter(None, [final_text, native_review.final_error_text(final_error),
                            "Original batch retained; repair requested." if queued == "waiting_model"
                            else "Original batch retained; automatic retry limit reached." if queued == "blocked"
                            else "Original batch status unchanged; check before retry."]))
                    elif item.batch or draft or review_required:
                        waiting = item.intent == "wait_for_confirmation"
                        if item.journal and item.batch and not item.deferred:
                            pending_lookup = item.lookup_state == "lookup_pending"
                            previous_receipt = item.journal.get("receipt", {})
                            pending = pending_lookup or previous_receipt.get("state") in ("needs_patch", "support_check_pending")
                            if pending_lookup:
                                previous_receipt = dict(previous_receipt, state="lookup_pending")
                            phase = "waiting_confirmation" if waiting else "waiting_model" if pending else "blocked"
                            await asyncio.to_thread(host.sources.save_job, role_profile,
                                                    item.journal.get("job_conversation", conversation),
                                                    dict(item.journal, phase=phase,
                                                         receipt=previous_receipt, retry_at=time.time() + 60),
                                                     expected=item.journal)
                        if not waiting and (item.intent == "submit_this_turn" or draft):
                            language = memory_review_config.get("language")
                            note = "Review awaits a verified submission." if language == "en" else "记忆整理尚无可核验的终稿。"
                            final_text = "\n\n".join(filter(None, [final_text, native_review.final_error_text(final_error), note]))
                tool_cards = int(ev.get("toolCards") or 0)
                active_model = str(ev.get("activeModel") or ext.active_model or model_alias)
                if turn_identity(browser_turn.connection) == browser_turn.origin:
                    browser_turn.connection.active_model = active_model

                # Discord sends only after completion. Angular can rewrite Markdown
                # already seen in the stream, so never concatenate that stream
                # with the settled browser response for this delivery path.
                if canonical_discord_answer:
                    if final_text:
                        yield {"kind": "delta", "text": final_text}
                elif final_text:
                    # Preserve normal CLI/API streaming and its existing tail handling.
                    if not out_text_acc:
                        out_text_acc = final_text
                        yield {"kind": "delta", "text": final_text}
                    elif final_text.startswith(out_text_acc) and len(final_text) > len(out_text_acc):
                        missing_tail = final_text[len(out_text_acc):]
                        out_text_acc = final_text
                        yield {"kind": "delta", "text": missing_tail}
                    elif len(final_text) > len(out_text_acc) + 8:
                        # Handle minor formatting reflow where final_text grew past out_text_acc
                        p = 0
                        max_p = min(len(out_text_acc), len(final_text))
                        while p < max_p and out_text_acc[p] == final_text[p]:
                            p += 1
                        missing_tail = final_text[p:]
                        if missing_tail and not out_text_acc.endswith(missing_tail):
                            out_text_acc = final_text
                            yield {"kind": "delta", "text": missing_tail}

                if program_reply:
                    separator = "\n\n" if final_text or out_text_acc else ""
                    final_text = "\n\n".join(filter(None, [final_text, program_reply]))
                    yield {"kind": "delta", "text": separator + program_reply}

                # Append saved generated image links
                if saved_media_recs and not canonical_discord_answer:
                    img_lines = ["\n"]
                    for idx, rec in enumerate(saved_media_recs, start=1):
                        img_lines.append(f"[Generated Image {idx}]({rec['file_url']})")
                    yield {"kind": "delta", "text": "\n".join(img_lines) + "\n"}

                out_tokens = estimate_tokens((canonical or review_stream) if handle else final_text)
                native_resp = str(ev.get("nativeResponseId") or "")
                known_response = bool(native_resp and native_resp in session.completed_response_ids)
                if count_owner_turn and not known_response:
                    if native_resp:
                        if len(session.completed_response_ids) >= 512:
                            session.completed_response_ids.pop()
                        session.completed_response_ids.add(native_resp)
                    session.turn_count += 1
                    session.tool_card_count += tool_cards
                    session.est_input_tokens += in_tokens
                    session.est_output_tokens += out_tokens
                    session.last_error = ""
                    memory_native_id = ""
                    if role_memory_injected and final_text and conversation:
                        memory_native_id = conversation
                        state.role_bindings.add((role_profile, memory_native_id))
                    await state.record_usage_event(
                        profile_id=ext.profile_id or state.active_profile_id(),
                        model_label=active_model,
                        tool_cards=tool_cards,
                        est_in=in_tokens,
                        est_out=out_tokens,
                        role_memory_injected=memory_native_id,
                        native_conversation_id=conversation,
                        native_response_id=native_resp,
                        session=session,
                    )

                await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                if internal_turn is None:
                    acknowledge_browser_turn(browser_turn)
                yield {
                    "kind": "done",
                    "generated_files": [record["filename"] for record in saved_media_recs] if canonical_discord_answer else [],
                    "final_text": final_text,
                    "memory_receipt": receipt,
                    "bound_native_id": conversation,
                    "native_response_id": native_resp,
                    "partial_media_warning": ev.get("partialMediaWarning")
                    or ("Some Gemini images could not be saved." if media_failed else None),
                    "mcp_mount": ev.get("mcpMount") or mcp_mount,
                    "tool_cards": tool_cards,
                    "in_tokens": in_tokens,
                    "out_tokens": out_tokens,
                }
                if internal_turn is not None:
                    acknowledge_browser_turn(browser_turn)
                return
    finally:
        wake.__exit__(None, None, None)
        if handle:
            item = host.close(handle)
            if item and terminal_outcome:
                await host.terminal(memory_review_config, item.snapshot, item.batch, turn_id, terminal_outcome)
        if terminal_outcome != "program_finished" and not browser_turn.terminal_received and browser_turn.stop_task is None:
            state.transport.uncertain.add(browser_turn.idle_key())
        state.transport.turns.pop(turn_id, None)


async def perform_handoff(
    ext: ExtensionConnection, session: SessionMetrics, target: BrowserTarget,
) -> Tuple[bool, str, str]:
    """Summarize current Gemini Web session, save handoff markdown, open fresh chat, reset counters."""
    cg = state.config.get("context_guard") or {}
    handoff_prompt = str(
        cg.get("handoff_prompt")
        or "Summarize our current session into a compact handoff brief (<1200 words) for a fresh chat. Do not call any tools."
    )

    summary_parts: List[str] = []
    final_summary = ""
    async for ev in execute_web_turn(
        ext,
        handoff_prompt,
        [],
        apply_prefix=False,
        new_chat=False,
        count_in_session=False,
        target_session=session,
        target=target,
    ):
        if ev["kind"] == "delta":
            summary_parts.append(ev["text"])
        elif ev["kind"] == "error":
            return False, f"Handoff summary failed: {ev['error']}", ""
        elif ev["kind"] == "done":
            final_summary = ev.get("final_text") or "".join(summary_parts)

    final_summary = final_summary.strip()
    if not final_summary:
        return False, "Handoff summary returned empty text.", ""

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    handoff_file = HANDOFFS_DIR / f"{stamp}.md"
    handoff_doc = (
        f"# Gemini Web Session Handoff ({stamp})\n\n"
        f"- Profile: `{ext.profile_id}`\n"
        f"- Previous turns: {session.turn_count}\n"
        f"- Previous est tokens: ~{session.total_est_tokens(int(cg.get('est_tokens_per_tool_card') or 2000)):,}\n\n"
        f"---\n\n"
        f"{final_summary}\n"
    )
    handoff_file.write_text(handoff_doc, encoding="utf-8")

    # Open a fresh chat to clear DOM bloat & reset context counters
    try:
        opened = await state.send_ext_request(ext, {"type": "NEW_CHAT"}, timeout_s=20.0, target=target)
        if not opened.get("ok"):
            raise RuntimeError("Fresh Gemini conversation was not confirmed.")
        fresh = state.mark_native_fresh(ext, opened)
    except (RuntimeError, asyncio.TimeoutError) as exc:
        return False, str(exc), str(handoff_file.resolve())

    fresh.pending_handoff_brief = final_summary
    fresh.last_handoff_path = str(handoff_file.resolve())
    await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
    return True, final_summary, str(handoff_file.resolve())


def _role_at_waterline(cfg, **kwargs) -> bool:
    try:
        return role_rotation.at_waterline(cfg, **kwargs)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        logger.warning("MEMORY_ALERT component=gemini_web stage=rotation status=failed error_type=%s",
                       type(exc).__name__)
        return False


def role_config_for(profile: str) -> Optional[Dict[str, Any]]:
    config = state.config.get("role_memory") or {}
    profiles = config.get("profiles")
    additional = isinstance(profiles, list) and profile in profiles
    if config.get("enabled") is True and (profile == config.get("profile") or additional):
        return config
    return None


def source_native_config(profile):
    config = role_config_for(profile)
    if config and config.get("core_root") and config.get("native_review") is not False:
        language = (state.config.get("ui") or {}).get("language") or config.get("language")
        return dict(config, language=language)
    return None


def owner_source_messages(text, count, originals=None):
    if originals:
        return [(row["messageId"], row["text"], {"count": row["attachmentCount"], "state": "submitted"})
                for row in originals]
    return [(None, text, {"count": count, "state": "submitted"})]


async def native_review_status(profile, conversation, config, batch=None):
    from bridge.features.native_review_source import thread_id

    snap = dict(thread=thread_id(profile, conversation or "_fresh"), turn="status", call="",
                control_item="", host="gemini_web", messages=[], gaps=0, manual=False)
    host = state.memory_review
    report = await asyncio.to_thread(host.core, config, "status", {"batch": batch} if batch else {}, snap)
    if not batch and conversation:
        job = await asyncio.to_thread(host.sources.job, profile, conversation)
        if job:
            receipt = job.get("receipt") or {}
            report["host_review"] = {key: value for key, value in {
                "phase": job["phase"], "batch": job.get("batch"), "boundary": job.get("boundary"),
                "state": receipt.get("state"), "source_gaps": receipt.get("source_gaps", job.get("source_gaps")),
            }.items() if value is not None}
    return report


@app.post("/internal/memory-review/cli-receipt")
async def cli_review_receipt(request: Request):
    verify_api_auth(request)
    ticket = request.headers.get("x-review-ticket", "")
    if not native_review.HANDLE.fullmatch(ticket):
        raise HTTPException(status_code=400, detail="Invalid review ticket.")
    profile = state.active_profile_id()
    row = await asyncio.to_thread(state.memory_review.sources.cli_receipt, profile, ticket)
    if not row or profile != state.active_profile_id():
        raise HTTPException(status_code=404, detail="No receipt in this profile.")
    return row


@app.post("/internal/memory-review/source")
async def internal_memory_review_source(request: Request):
    if (request.client is None or request.client.host not in ("127.0.0.1", "::1")
            or request.headers.get("origin") or request.headers.get("sec-fetch-site")):
        raise HTTPException(status_code=403, detail="Local Memory Control callback required.")
    verify_api_auth(request)
    token = request.headers.get("x-gemini-review-handle", "")
    item = state.memory_review.live(state, token) if native_review.HANDLE.fullmatch(token) else None
    config = source_native_config(item.browser.origin[0]) if item else None
    if config is None:
        raise HTTPException(status_code=403, detail="Memory Control handle expired or unavailable.")
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 32768:
            raise HTTPException(status_code=413, detail="Memory Control request too large.")
    try:
        result = await state.memory_review.callback(state, config, token, json.loads(raw))
        response = JSONResponse(result)
        if len(response.body) > native_review.MAX_FRAME - 4096:
            raise HTTPException(status_code=413, detail="Request fewer Memory Control sources at once.")
        return response
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (ValueError, KeyError, OSError, asyncio.TimeoutError, subprocess.SubprocessError) as exc:
        logger.warning("Gemini MC2.1 callback failed: %s", type(exc).__name__)
        detail = str(exc) if isinstance(exc, ValueError) else "Memory Control source unavailable."
        raise HTTPException(status_code=409, detail=detail) from exc


async def prepare_role_turn(ext, session, config, prompt, source, query) -> Tuple[str, bool]:
    conversation = role_rotation.current_conversation(ext)
    recall = ""
    if query:
        previous_message = ""
        if conversation:
            try:
                target = state.extension_target(ext)
                observed = await state.send_ext_request(ext, {"type": "INSPECT_DOM", "action": "review_branch"},
                                                        timeout_s=2, target=target)
                shown = observed.get("data") or {}
                if observed.get("type") == "DOM_INSPECT_RESULT" and shown.get("url") == ext.url:
                    previous_message = await asyncio.to_thread(state.memory_review.sources.previous_user_message,
                                                               target.profile, conversation, shown.get("reviewBranch"))
            except (KeyError, OSError, ValueError, RuntimeError, asyncio.TimeoutError):
                pass
        try:
            recall = await role_memory.prefetch(config, session.role_memory_session, source, query,
                                                previous_message=previous_message)
        except (KeyError, OSError, ValueError, RuntimeError, asyncio.TimeoutError, subprocess.SubprocessError):
            await state.memory_review.event(config, "recall", "unavailable", component="recall")
    fresh = not session.role_memory_sent and session.turn_count == 0 and not conversation
    prompt, hot_count = await role_memory.build_role_prompt(prompt, config, fresh=fresh, recall=recall)
    logger.info("Role memory prepared; origin=%s fresh=%s hot_count=%d recall_injected=%s",
                source, fresh, hot_count, bool(recall))
    return prompt, fresh


async def waterline_reached(config, session, conversation) -> bool:
    # Resumed native chats can have valid accumulated usage without ever receiving
    # the fresh-chat memory prompt. Injection provenance only controls injection.
    if config is None or not conversation or session.role_review is not None:
        return False
    tokens_per_tool = int((state.config.get("context_guard") or {}).get("est_tokens_per_tool_card") or 2000)
    return await asyncio.to_thread(
        _role_at_waterline, config,
        estimated_tokens=session.total_est_tokens(tokens_per_tool), turns=session.turn_count,
    )


async def open_verified_review_page(ext, target, remember_attempt, clear_attempt, *, rotation_key=None):
    if state.resolve_target(target) is not ext or state.browser.waiting():
        return None
    await remember_attempt()
    if state.resolve_target(target) is not ext or state.browser.waiting():
        await clear_attempt()
        return None
    command = {"type": "NEW_CHAT"}
    if rotation_key:
        command["rotationKey"] = rotation_key
    opened = await state.send_ext_request(ext, command, timeout_s=30.0, target=target)
    if opened.get("type") == "NEW_CHAT_DONE" and opened.get("ok") is True:
        return opened
    if role_rotation.current_conversation(ext) == target.conversation and opened.get("ok") is False:
        await clear_attempt()
    return None


async def proven_fresh_page(ext, target):
    url = ext.url
    if not re.fullmatch(r"https://gemini\.google\.com/app/?(?:[?#].*)?", url):
        return False
    observed = await state.send_ext_request(
        ext, {"type": "INSPECT_DOM", "action": "summary"}, timeout_s=8.0, target=target,
    )
    data = observed.get("data") or {}
    return (observed.get("type") == "DOM_INSPECT_RESULT" and data.get("url") == url
            and data.get("userTurnCount") == 0 and not data.get("stopVisible")
            and not data.get("activeCards") and not data.get("spinning")
            and ext.url == url and state.resolve_target(target) is ext)


async def rotate_verified_review(ext, session, config, review) -> bool:
    target = state.extension_target(ext)
    if (
        not review.authorized or review.status != "submitted" or review.rotation_tab_id is not None
        or type(ext.tab_id) is not int or target.conversation != review.conversation
    ):
        return False
    if not await asyncio.to_thread(role_rotation.confirmed, config, review):
        return False
    await state.load_rotation_dialogue(ext.profile_id, review.conversation, session)
    context = session.recent_discord.context(ext.profile_id, review.conversation)

    async def remember():
        review.rotation_tab_id = ext.tab_id
        review.rotation_doc_id = target.doc_id
        try:
            await state.record_native_review(ext.profile_id, review)
        except OSError:
            review.rotation_tab_id = None
            review.rotation_doc_id = ""
            raise

    async def clear():
        review.rotation_tab_id = None
        review.rotation_doc_id = ""
        await state.record_native_review(ext.profile_id, review)

    opened = await open_verified_review_page(ext, target, remember, clear)
    if opened is None:
        return False
    state.mark_native_fresh(
        ext, opened, context, review if context else None,
    )
    review.status = "rotated"
    review.handoff_pending = bool(context)
    try:
        await state.record_native_review(ext.profile_id, review)
    except OSError:
        review.status = "submitted"
        raise
    return True


async def reconcile_pending_rotation(ext) -> bool:
    config = role_config_for(ext.profile_id)
    if not config or role_rotation.current_conversation(ext) or not ext.editor_ready or ext.tab_id is None:
        return False
    if not re.fullmatch(r"https://gemini\.google\.com/app/?(?:[?#].*)?", ext.url):
        return False
    fresh = state.fresh_sessions.get(state.fresh_key(ext))
    if fresh is not None and (fresh.rotation_source is not None or fresh.native_rotation_source is not None):
        return True
    if source_native_config(ext.profile_id) and await reconcile_native_rotation(ext):
        return True
    candidates = [
        session
        for (profile, _), session in state.native_sessions.items()
        if profile == ext.profile_id and session.role_review is not None
        and (session.role_review.status == "submitted"
             or (session.role_review.status == "rotated" and session.role_review.handoff_pending))
        and session.role_review.authorized
        and session.role_review.rotation_tab_id == ext.tab_id
        and bool(ext.doc_id) and session.role_review.rotation_doc_id == ext.doc_id
    ]
    if len(candidates) != 1:
        return False
    original = candidates[0]
    review = original.role_review
    current_url = ext.url
    target = state.extension_target(ext)
    try:
        if review.status == "submitted" and not await asyncio.to_thread(role_rotation.confirmed, config, review):
            return False
        if not await proven_fresh_page(ext, target):
            return False
        await state.load_rotation_dialogue(ext.profile_id, review.conversation, original)
        if state.resolve_target(target) is not ext:
            return False
        context = original.recent_discord.context(ext.profile_id, review.conversation)
        if review.status == "submitted":
            review.status = "rotated"
            review.handoff_pending = bool(context)
            try:
                await state.record_native_review(ext.profile_id, review)
            except OSError:
                review.status = "submitted"
                raise
        state.mark_native_fresh(ext, {"url": current_url}, context, review if context else None)
        return True
    except (OSError, RuntimeError, ValueError, asyncio.TimeoutError):
        logger.warning("Could not reconcile a pending Gemini conversation rotation.")
        return False


async def native_recent_context(profile, conversation):
    try:
        recent, _, _ = await asyncio.to_thread(state.rotation_dialogue.read, profile, conversation)
        recent.rows = recent.rows[-3:]
        context = recent.context(profile, conversation)
    except (OSError, sqlite3.Error, ValueError):
        logger.warning("Could not read the local rotation dialogue for native handoff.")
        context = ""
    if context:
        return context
    return await asyncio.to_thread(state.memory_review.sources.recent_cli, profile, conversation)


async def mark_native_review_rotated(ext, conversation, opened, job):
    profile = ext.profile_id
    context = await native_recent_context(profile, conversation)
    job = dict(job, phase="rotated", handoff_pending=bool(context), fresh_doc=ext.doc_id)
    await asyncio.to_thread(state.memory_review.sources.save_job, profile, conversation, job)
    session = state.mark_native_fresh(ext, opened, context)
    if context:
        session.native_rotation_source = (profile, conversation)


async def reconcile_native_rotation(ext):
    ledger = state.memory_review.sources
    candidates = [(conversation, job) for conversation, job in await asyncio.to_thread(ledger.jobs, ext.profile_id)
                  if ((job.get("phase") == "opening" or
                       (job.get("phase") == "rotated" and job.get("handoff_pending"))) and
                      ((ext.rotation_proof and job.get("boundary") == ext.rotation_proof) or
                       (job.get("rotation_tab") == ext.tab_id and
                        job.get("fresh_doc" if job.get("phase") == "rotated" else "rotation_doc") == ext.doc_id)))]
    if len(candidates) != 1:
        return False
    conversation, job = candidates[0]
    if role_rotation.current_conversation(ext):
        return False
    if (job["phase"] == "rotated"
            and state.snapshot_session(ext).native_rotation_source == (ext.profile_id, conversation)):
        return True
    if await proven_fresh_page(ext, state.extension_target(ext)):
        await mark_native_review_rotated(ext, conversation, {"url": ext.url}, job)
        return True
    return False


async def rotate_native_review(ext, target, config, job):
    host = state.memory_review
    profile, conversation = target.profile, target.conversation
    if job.get("phase") in ("opening", "rotated"):
        await reconcile_native_rotation(ext)
        return
    verified = job.get("receipt", {}).get("verified_receipt", {})
    if not job.get("boundary") or not verified.get("complete") or not verified.get("coverage_complete"):
        return
    latest, _, _ = await asyncio.to_thread(host.sources.activity, profile, conversation)
    if latest > job["cutoff"]:
        await asyncio.to_thread(host.sources.save_job, profile, conversation, dict(job, phase="superseded"))
        return
    old_branch = await asyncio.to_thread(host.sources.branch, job["turn"])
    observed = await state.send_ext_request(ext, {"type": "INSPECT_DOM", "action": "review_branch"},
                                            timeout_s=8, target=target)
    shown = observed.get("data") or {}
    signature = native_review_source.branch_signature(old_branch)
    if (not signature or observed.get("type") != "DOM_INSPECT_RESULT" or shown.get("url") != ext.url
            or native_review_source.branch_signature(shown.get("reviewBranch")) != signature):
        await asyncio.to_thread(host.sources.save_job, profile, conversation, dict(job, phase="blocked"))
        await host.event(config, "verify", "invalid_sample")
        return

    async def remember():
        await asyncio.to_thread(host.sources.save_job, profile, conversation,
                                dict(job, phase="opening", rotation_tab=ext.tab_id, rotation_doc=ext.doc_id))

    async def clear():
        await asyncio.to_thread(host.sources.save_job, profile, conversation,
                                dict(job, retry_at=time.time() + 60))

    try:
        opened = await open_verified_review_page(ext, target, remember, clear, rotation_key=job["boundary"])
        if opened is not None:
            await mark_native_review_rotated(ext, conversation, opened,
                                             dict(job, rotation_tab=ext.tab_id, rotation_doc=target.doc_id))
            await host.event(config, "verify", "unverified", "recovered")
            await host.event(config, "waterline", "unverified", "recovered")
    except (OSError, RuntimeError, ValueError, asyncio.TimeoutError, sqlite3.Error):
        await host.event(config, "verify", "unverified")


async def schedule_native_review(ext, session, config, reason):
    conversation = role_rotation.current_conversation(ext)
    if not conversation:
        return
    host = state.memory_review
    profile = ext.profile_id
    latest, last, covered = await asyncio.to_thread(host.sources.activity, profile, conversation)
    if not last or last <= covered or latest != last:
        return
    job = await asyncio.to_thread(host.sources.job, profile, conversation)
    if job and ((job.get("phase") == "blocked" and job.get("batch"))
                or job.get("phase") not in ("complete", "rotated", "superseded", "blocked")
                or last <= job.get("cutoff", 0)):
        return
    if reason == "idle":
        if config.get("idle") is not True:
            return
        idle_seconds, minimum = await asyncio.to_thread(role_rotation.idle_policy, config)
        if time.time() - last < idle_seconds:
            return
        count, finished = await asyncio.to_thread(host.sources.idle_activity, profile, conversation, covered, last)
        if count < minimum or not finished or time.time() - finished < idle_seconds:
            return
    if reason == "waterline" and (config.get("waterline") is False
                                  or not await waterline_reached(config, session, conversation)):
        return
    boundary = f"gemini-web:{reason}:{uuid.uuid4().hex}"
    await asyncio.to_thread(host.sources.save_job, profile, conversation,
                            dict(boundary=boundary, cutoff=last, phase="scheduled", retry_at=0), reserve=True)


async def checkpoint_waterline(ext, session, config):
    try:
        await schedule_native_review(ext, session, config, "waterline")
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        await state.memory_review.event(config, "waterline", "unverified")


async def scheduled_page_idle(ext, target):
    result = await state.send_ext_request(ext, {"type": "INSPECT_DOM", "action": "turn_gate"},
                                          timeout_s=8, target=target)
    data = result.get("data") or {}
    composer = data.get("composer") or {}
    return (result.get("type") == "DOM_INSPECT_RESULT" and data.get("url") == ext.url
            and composer.get("pageIdle") is True and composer.get("chars") == 0
            and composer.get("previews") == 0 and not composer.get("uploadSpinner")
            and state.resolve_target(target) is ext and not state.browser.waiting())


async def recover_review_final(ext, config, job):
    host = state.memory_review
    if job.get("tab") != ext.tab_id or job.get("doc") != ext.doc_id or not job.get("snapshot"):
        return False
    if job["snapshot"].get("thread") != "gemini_web:" + ext.profile_id + ":" + role_rotation.current_conversation(ext):
        return False
    replay = BrowserTurn(job["turn"], ext)
    replay.lose_connection(ext)
    frame = replay.begin_replay(ext)
    if not frame:
        return False
    state.transport.turns[replay.turn_id] = replay
    try:
        await send_browser_frame(ext, frame)
        while True:
            event = await asyncio.wait_for(replay.events.get(), timeout=8)
            if event["type"] in ("_WAKE",):
                continue
            if (event["type"] != "TURN_DONE" or not isinstance(event.get("finalText"), str)
                    or not event.get("nativeResponseId")
                    or event.get("conversationPath") != "/app/" + role_rotation.current_conversation(ext)):
                return False
            await host.terminal(config, job["snapshot"], job["batch"], replay.turn_id, "normal")
            raw = event["finalText"]
            answer, draft, final_error = native_review.split_final_detail(raw)
            raw_saved = await asyncio.to_thread(host.sources.finish, replay.turn_id, raw, answer,
                                    event["nativeResponseId"], 0, event.get("reviewBranch"),
                                    native_user=event.get("nativeUserId"), anchor=event.get("nativeUserAnchor"),
                                    cite_reply=not job.get("boundary"))
            if not raw_saved:
                return False
            if not draft or draft["batch"] != job["batch"]:
                if not final_error or final_error.get("batch") != job["batch"]:
                    return False
                _, profile, conversation = job["snapshot"]["thread"].split(":")
                queued = await asyncio.to_thread(host.sources.record_invalid_final, profile,
                                                 job.get("job_conversation", conversation), job, final_error)
                if queued:
                    await host.event(config, "submit", "unverified")
                acknowledge_browser_turn(replay)
                return True
            current = await asyncio.to_thread(host.sources.job, ext.profile_id,
                                              job.get("job_conversation", role_rotation.current_conversation(ext)))
            if current != job or current.get("draft") is not None or current.get("phase") != "awaiting_final":
                acknowledge_browser_turn(replay)
                return True
            await host.submit_saved(config, dict(job, draft=draft, phase="submitting", retry_at=time.time() + 60), expected=job)
            acknowledge_browser_turn(replay)
            return True
    except asyncio.TimeoutError:
        return False
    finally:
        state.transport.turns.pop(replay.turn_id, None)


async def run_scheduled_reviews(bridge):
    if bridge is not state:
        return
    profiles = (bridge.config.get("profiles") or {}).get("items", {})
    for profile in profiles:
        config = source_native_config(profile)
        if config is None:
            continue
        host = state.memory_review
        try:
            # Saved drafts belong to the original CLI, even after a tab change or restart.
            for conversation, saved in await asyncio.to_thread(host.sources.pending_cli, profile):
                if (profile, conversation) not in host.saving:
                    bridge.start_turn_task(host.resume_cli(config, profile, conversation, saved))
            if bridge.browser.busy():
                continue
            async with state.browser.lease(background=True) as acquired:
                if not acquired:
                    return
                ext = state.get_extension(profile)
                if ext is None or state.transport.turns or state.transport.needs_idle(ext) or not ext.doc_id:
                    continue
                target = state.extension_target(ext)
                if not target.conversation:
                    await reconcile_native_rotation(ext)
                    continue
                session = state.observe_native_metrics(ext)
                if session.role_review and session.role_review.status == "submitted":
                    await finish_authorized_review_if_ready(ext, session, config)
                    continue
                if session.role_review and session.role_review.authorized and session.role_review.rounds_started >= 2:
                    continue
                await schedule_native_review(ext, session, config, "waterline")
                await schedule_native_review(ext, session, config, "idle")
                job = await asyncio.to_thread(host.sources.job, profile, target.conversation)
                if not job or job.get("retry_at", 0) > time.time():
                    continue
                phase = job.get("phase")
                if phase == "submitting" and job.get("draft"):
                    if not job.get("cli_ticket"):
                        await host.submit_saved(config, job, expected=job)
                    continue
                if phase == "awaiting_final":
                    if not await recover_review_final(ext, config, job):
                        current = await asyncio.to_thread(host.sources.job, profile, target.conversation)
                        if current == job:
                            saved = await asyncio.to_thread(host.sources.save_job, profile, target.conversation,
                                                            dict(job, phase="blocked"), expected=job)
                            if saved:
                                await host.event(config, "verify", "unverified")
                    continue
                model_resume = phase == "waiting_model" and job.get("batch")
                if not (job.get("boundary") or model_resume) or phase not in ("scheduled", "waiting_model", "complete"):
                    continue
                latest, last, covered = await asyncio.to_thread(host.sources.activity, profile, target.conversation)
                if (phase == "scheduled" and job["boundary"].startswith("gemini-web:idle:")
                        and (config.get("idle") is not True or latest != job["cutoff"] or last <= covered)):
                    await asyncio.to_thread(host.sources.save_job, profile, target.conversation,
                                            dict(job, phase="superseded"))
                    continue
                if not await scheduled_page_idle(ext, target):
                    continue
                if phase == "complete":
                    await rotate_native_review(ext, target, config, job)
                    continue
                if model_resume and job.get("model_attempts", 0) >= 2:
                    await asyncio.to_thread(host.sources.save_job, profile, target.conversation,
                                            dict(job, phase="blocked", auto_wake_stopped=True))
                    continue
                if model_resume:
                    job = dict(job, model_attempts=job.get("model_attempts", 0) + 1)
                    await asyncio.to_thread(host.sources.save_job, profile, target.conversation, job)
                outcome = await run_native_review_turn(ext, config, target, job)
                if not outcome.get("memory_receipt"):
                    saved = await asyncio.to_thread(host.sources.job, profile, target.conversation)
                    if saved and not saved.get("batch"):
                        await asyncio.to_thread(host.sources.save_job, profile, target.conversation,
                                                dict(saved, phase="blocked"))
        except (OSError, RuntimeError, ValueError, sqlite3.Error, asyncio.TimeoutError, subprocess.SubprocessError):
            await host.event(config, "waterline", "unverified")


async def run_native_review_turn(ext, config, target, job=None):
    result = {}
    async for event in execute_web_turn(
        ext, "请整理当前会话的记忆。", [], apply_prefix=True, count_in_session=False,
        canonical_discord_answer=True, target=target, source_origin="scheduled",
        memory_review_config=config, scheduled_boundary=(job or {}).get("boundary"),
        review_continuation=job,
    ):
        if event["kind"] in ("done", "error"):
            result = event
    return result


async def review_conversation(ext, session, conversation_id: str, confirm_outline: bool) -> Dict[str, Any]:
    config = role_config_for(ext.profile_id)
    if not config or not conversation_id or role_rotation.current_conversation(ext) != conversation_id:
        raise HTTPException(status_code=409, detail="The Gemini memory conversation is unavailable.")
    review = session.role_review
    if review and review.status == "submitted" and review.conversation == conversation_id:
        rotated = await rotate_verified_review(ext, session, config, review)
        return {"reviewStatus": review.status, "reviewText": "", "resetHandoffCursor": rotated,
                "conversationId": None if rotated else conversation_id}
    if review and review.authorized and review.rounds_started >= 2 and review.status != "rotated":
        raise HTTPException(status_code=409, detail="The old Markdown review needs its original artifact receipt.")
    if confirm_outline:
        if review and review.conversation == conversation_id and review.status == "awaiting_artifact":
            await state.load_rotation_dialogue(ext.profile_id, conversation_id, session)
            if session.review_outline:
                return {"reviewStatus": "awaiting_artifact", "reviewText": "",
                        "conversationId": conversation_id, "resetHandoffCursor": False}
        raise HTTPException(status_code=409, detail="confirm 只适用于已送达的旧版整理提纲。请直接用 /gemini review。")
    config = source_native_config(ext.profile_id)
    if config is None:
        raise HTTPException(status_code=409, detail="Native Memory Control is unavailable for this profile.")
    outcome = await run_native_review_turn(ext, config, state.extension_target(ext))
    receipt = outcome.get("memory_receipt") or {}
    job = await asyncio.to_thread(state.memory_review.sources.job, ext.profile_id, conversation_id)
    receipt = native_review.public_review_receipt(receipt, job)
    return {"ok": outcome.get("kind") == "done" or bool(job),
            "reviewStatus": "complete" if receipt["complete"] else "pending",
            "reviewText": outcome.get("final_text") or outcome.get("error", ""), "memoryReceipt": receipt,
            "resetHandoffCursor": False, "conversationId": conversation_id}


async def finish_authorized_review_if_ready(ext, session, config) -> bool:
    review = session.role_review
    if config is None or review is None or state.browser.waiting():
        return False
    try:
        return await rotate_verified_review(ext, session, config, review)
    except (OSError, RuntimeError, ValueError, asyncio.TimeoutError):
        logger.warning("Could not finish a submitted Gemini memory review.")
        return False


def context_guard_footer(session: SessionMetrics) -> str:
    cg = state.config.get("context_guard") or {}
    t_per_card = int(cg.get("est_tokens_per_tool_card") or 2000)
    est_total = session.total_est_tokens(t_per_card)
    soft_turns = int(cg.get("soft_warn_turns") or 30)
    soft_tok = int(cg.get("soft_warn_tokens") or 120000)
    hard_turns = int(cg.get("hard_warn_turns") or 60)
    hard_tok = int(cg.get("hard_warn_tokens") or 250000)

    if session.turn_count >= hard_turns or est_total >= hard_tok:
        return (
            f"\n\n> [Context HARD limit: ~{est_total // 1000}K est / {session.turn_count} turns — "
            f"strongly recommend running `/handoff` now to roll over to a fresh chat]"
        )
    if session.turn_count >= soft_turns or est_total >= soft_tok:
        return (
            f"\n\n> [Context: ~{est_total // 1000}K est / {session.turn_count} turns — "
            f"run `/handoff` to roll over to a fresh chat]"
        )
    return ""


async def stream_turn_chunks(
    body: Dict[str, Any],
    model_alias: str,
) -> AsyncGenerator[Dict[str, Any], None]:
    """Core turn processor yielding Gemini GenerateContentResponse chunks."""
    parsed = extract_latest_user_turn(body)
    if parsed.dropped_bytes:
        logger.info("Dropped %d bytes of agy tools/systemInstruction for model=%s", parsed.dropped_bytes, model_alias)
    # agy interactive TUI fires a parallel background request on gemini-*-flash-lite-* (e.g.
    # gemini-3.1-flash-lite-preview) for title/summary generation ~500ms before the real user turn.
    # Short-circuit it before requesting browser ownership.
    if parsed.is_agy_aux_request or "flash-lite" in model_alias.lower():
        logger.info("Short-circuited agy internal auxiliary request (model=%s, len=%d)", model_alias, len(parsed.text))
        title_snippet = (parsed.text or "Gemini Web Session").strip().splitlines()[0][:40]
        yield build_gemini_chunk(
            title_snippet or "Gemini Web Session",
            finish_reason="STOP",
            usage_metadata={"promptTokenCount": 8, "candidatesTokenCount": 4, "totalTokenCount": 12},
            model_version=model_alias,
        )
        return
    logger.info("Extracted latest user text (len=%d)", len(parsed.text))

    directive = parse_slash_directive(parsed.text)
    pilot_meta = body.get("bridgeRoleMemory") or {}
    pilot_origin = pilot_meta.get("origin") if isinstance(pilot_meta, dict) else None
    pilot_query = pilot_meta.get("query") if isinstance(pilot_meta, dict) else None
    owner_text = pilot_query if isinstance(pilot_query, str) else ""
    owner_directive = parse_slash_directive(owner_text)
    if owner_directive.command:
        owner_text = owner_directive.arg
    new_mode = re.fullmatch(r"--mode=(chat|task)", directive.arg) if directive.command == "new" else None
    new_prompt = directive.arg if directive.command == "new" and not new_mode else ""
    if new_prompt and owner_directive.command == "new":
        pilot_query = owner_text
    expected_profile = pilot_meta.get("expected_profile") if isinstance(pilot_meta, dict) else None
    active_profile = state.active_profile_id()
    if expected_profile is not None and expected_profile != active_profile:
        yield build_gemini_chunk("**Gemini Web Error: selected profile changed.**", finish_reason="STOP", model_version=model_alias)
        return
    pilot_config = role_config_for(active_profile)
    pilot_profile = pilot_config is not None
    pilot_turn = (
        pilot_profile and isinstance(pilot_origin, str) and pilot_origin in role_memory.ORIGINS
        and isinstance(pilot_query, str) and bool(pilot_query.strip())
        and not pilot_query.lstrip().startswith("/")
        and (not directive.command or bool(new_prompt))
    )
    source_config = source_native_config(active_profile)
    tracked_origin = ""
    source_turn_id = None
    originals = None

    # 1) /status — instant local report, does not touch Gemini Web
    if directive.command == "status":
        md = format_status_markdown()
        yield build_gemini_chunk(
            md,
            finish_reason="STOP",
            usage_metadata={"promptTokenCount": estimate_tokens(parsed.text), "candidatesTokenCount": estimate_tokens(md), "totalTokenCount": estimate_tokens(parsed.text) + estimate_tokens(md)},
            model_version=model_alias,
        )
        return

    if directive.command == "memory-status":
        if source_config is None:
            md = "此 Gemini profile 尚无原生整理账本。"
        else:
            try:
                report = await native_review_status(active_profile, state.capture_target(active_profile).conversation,
                                                    source_config, directive.arg or None)
                md = json.dumps(report, ensure_ascii=False, indent=2)
            except (OSError, ValueError, subprocess.SubprocessError):
                md = "此 Gemini profile 查不到该整理回执。"
        yield build_gemini_chunk(md, finish_reason="STOP", model_version=model_alias)
        return

    control_only = directive.command and directive.command not in {"new", "handoff", "raw", "web", "mcp"}
    if source_config and pilot_origin in role_memory.ORIGINS and not control_only:
        if not directive.command or (directive.arg and not new_mode) or parsed.images:
            source_turn_id = "turn_" + uuid.uuid4().hex[:12]
            tracked_origin = pilot_origin if owner_text.strip() or parsed.images else "control"
            originals = owner_source_messages(owner_text, len(parsed.images)) if tracked_origin != "control" else []
            if originals and parsed.image_errors:
                originals = [(None, owner_text, {"count": len(parsed.images) + len(parsed.image_errors),
                                                 "state": "attachment_read_failed"})]
            await asyncio.to_thread(state.memory_review.sources.receive, source_turn_id,
                                    active_profile, tracked_origin, originals)

    if parsed.image_errors:
        err_md = "**Image attachment error:**\n" + "\n".join(f"- {e}" for e in parsed.image_errors)
        yield build_gemini_chunk(err_md, finish_reason="STOP", model_version=model_alias)
        return

    target = state.capture_target(active_profile)
    async with state.browser.lease():
        if state.active_profile_id() != active_profile:
            yield build_gemini_chunk("**Gemini Web Error: selected profile changed.**", finish_reason="STOP", model_version=model_alias)
            return
        ext = state.resolve_target(target)
        if ext is None and target.client_id is not None:
            yield build_gemini_chunk("**Gemini Web Error: selected conversation changed.**", finish_reason="STOP", model_version=model_alias)
            return

        # 2) /usage — pull official Gemini Web Usage limits if connected + local ledger
        if directive.command == "usage":
            official_override = None
            if ext is not None:
                try:
                    resp = await state.send_ext_request(ext, {"type": "FETCH_OFFICIAL_USAGE"}, timeout_s=35.0)
                    if resp and resp.get("type") == "OFFICIAL_USAGE":
                        official_override = resp
                        state.official_usage[ext.profile_id] = resp
                        await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                except Exception as exc:
                    logger.warning("FETCH_OFFICIAL_USAGE failed: %s", exc)
            md = format_usage_markdown(official_override)
            yield build_gemini_chunk(md, finish_reason="STOP", model_version=model_alias)
            return

        if ext is None:
            msg = (
                "**Gemini Web Bridge is not connected to Chrome extension.**\n\n"
                "1. Start the dedicated browser with `Open-Browser.cmd`.\n"
                "2. Load the extension from this CLI profile and open Gemini in that browser.\n"
                "3. Run `Status.cmd` to verify connection."
            )
            yield build_gemini_chunk(msg, finish_reason="STOP", model_version=model_alias)
            return

        # 3) /model or /model <name>
        if directive.command == "model":
            if not directive.arg:
                try:
                    resp = await state.send_ext_request(ext, {"type": "LIST_MODELS"}, timeout_s=15.0)
                    active_m = resp.get("activeModel") or ext.active_model or "Unknown"
                    models = resp.get("models") or ext.available_models or []
                    err = resp.get("error") or ""
                    lines = [f"**Active Gemini Web Model**: `{active_m}`"]
                    if models:
                        lines.append("\n**Available Models:**")
                        for m in models:
                            marker = " *(active)*" if m.lower() == active_m.lower() else ""
                            lines.append(f"- `{m}`{marker}")
                    if err:
                        lines.append(f"\n> Note: {err}")
                    lines.append("\nUse `/model <name>` (fuzzy match, e.g. `/model Pro` or `/model Thinking`) to switch.")
                    yield build_gemini_chunk("\n".join(lines), finish_reason="STOP", model_version=model_alias)
                except Exception as exc:
                    yield build_gemini_chunk(f"Failed to query models: `{exc}`", finish_reason="STOP", model_version=model_alias)
                return
            else:
                try:
                    resp = await state.send_ext_request(
                        ext,
                        {"type": "SWITCH_MODEL", "target": directive.arg},
                        timeout_s=15.0,
                    )
                    if resp.get("switched"):
                        ext.active_model = resp.get("activeModel") or directive.arg
                        await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                        yield build_gemini_chunk(
                            f"Switched Gemini Web model to **`{ext.active_model}`**.",
                            finish_reason="STOP",
                            model_version=model_alias,
                        )
                    else:
                        yield build_gemini_chunk(
                            f"Could not switch model to `{directive.arg}`: {resp.get('error') or 'no matching option'}",
                            finish_reason="STOP",
                            model_version=model_alias,
                        )
                except Exception as exc:
                    yield build_gemini_chunk(f"Model switch failed: `{exc}`", finish_reason="STOP", model_version=model_alias)
                return

        # 3.4) /think or /think <level> (Low / Medium / High / Max / Auto)
        if directive.command == "think":
            target_lvl = directive.arg.strip()
            try:
                resp = await state.send_ext_request(
                    ext,
                    {"type": "SWITCH_THINKING", "target": target_lvl},
                    timeout_s=15.0,
                )
                ext.thinking_level = str(resp.get("thinkingLevel") or "")
                if resp.get("activeModel"):
                    ext.active_model = str(resp["activeModel"])
                if isinstance(resp.get("levels"), list):
                    ext.available_thinking_levels = [str(x) for x in resp["levels"]]
                await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})

                if not target_lvl:
                    lines = [
                        f"**Active Thinking Level**: `{ext.thinking_level or 'Default'}` (Model: `{ext.active_model or 'Unknown'}`)"
                    ]
                    lvls = ext.available_thinking_levels
                    if lvls:
                        lines.append("\n**Available Thinking Levels:**")
                        for lv in lvls:
                            mark = " *(active)*" if lv.lower() == (ext.thinking_level or "").lower() else ""
                            lines.append(f"- `{lv}`{mark}")
                    lines.append("\nUse `/think low`, `/think medium`, or `/think high` (or `!think ...` in TUI) to switch.")
                    yield build_gemini_chunk("\n".join(lines), finish_reason="STOP", model_version=model_alias)
                elif resp.get("switched"):
                    yield build_gemini_chunk(
                        f"Switched Thinking Level to **`{ext.thinking_level}`** (Model: `{ext.active_model}`).",
                        finish_reason="STOP",
                        model_version=model_alias,
                    )
                else:
                    yield build_gemini_chunk(
                        f"Could not switch Thinking Level to `{target_lvl}`: {resp.get('error') or 'no matching option'}",
                        finish_reason="STOP",
                        model_version=model_alias,
                    )
            except Exception as exc:
                yield build_gemini_chunk(f"Thinking level command failed: `{exc}`", finish_reason="STOP", model_version=model_alias)
            return

        # 3.5) /mode or /mode chat|task
        if directive.command == "mode":
            target_mode = directive.arg.strip().lower()
            if not target_mode:
                yield build_gemini_chunk(
                    f"**Active Gemini Web Mode**: `{ext.chat_mode or 'Chat'}` (default: `{state.config.get('gemini_mode', 'chat')}`).\n\nUse `/mode chat` or `/mode task` (or `!mode chat` / `!mode task`) to switch.",
                    finish_reason="STOP",
                    model_version=model_alias,
                )
                return
            if target_mode not in {"chat", "task"}:
                yield build_gemini_chunk(
                    f"Unsupported mode `{directive.arg}`. Use `chat` or `task`.",
                    finish_reason="STOP",
                    model_version=model_alias,
                )
                return
            try:
                resp = await state.send_ext_request(ext, {"type": "SWITCH_CHAT_MODE", "target": target_mode}, timeout_s=12.0)
                if resp.get("ok"):
                    ext.chat_mode = resp.get("chatMode") or target_mode.title()
                    state.config["gemini_mode"] = target_mode
                    save_config(state.config)
                    await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                    yield build_gemini_chunk(
                        f"Switched Gemini Web mode to **`{ext.chat_mode}`**.",
                        finish_reason="STOP",
                        model_version=model_alias,
                    )
                else:
                    yield build_gemini_chunk(
                        f"Could not switch mode to `{target_mode}`: {resp.get('error') or 'toggle button not found on page'}",
                        finish_reason="STOP",
                        model_version=model_alias,
                    )
            except Exception as exc:
                yield build_gemini_chunk(f"Mode switch failed: `{exc}`", finish_reason="STOP", model_version=model_alias)
            return

        # 3.6) /history (aliases /chats, /resume) — list or switch to a historical Gemini Web conversation
        if directive.command == "history":
            target_chat = directive.arg.strip()
            if not target_chat:
                try:
                    resp = await state.send_ext_request(ext, {"type": "LIST_CONVERSATIONS"}, timeout_s=15.0)
                    items = resp.get("items") or []
                    if not items:
                        yield build_gemini_chunk(
                            "未在左侧边栏找到历史会话（请确认已登录 `https://gemini.google.com/app` 且至少有一条历史对话）。",
                            finish_reason="STOP",
                            model_version=model_alias,
                        )
                        return
                    lines = ["**Gemini 网页端最近历史会话：**\n"]
                    for idx, it in enumerate(items, start=1):
                        mark = " *(当前)*" if it.get("active") else ""
                        title = str(it.get("title") or it.get("id") or "Untitled")
                        lines.append(f"{idx}. **{title}**{mark}")
                    lines.append("\n输入 `/history <序号>`（例如 `/history 2`）或 `/resume <关键词>` 即可切换并续接该历史会话。")
                    yield build_gemini_chunk("\n".join(lines), finish_reason="STOP", model_version=model_alias)
                except Exception as exc:
                    yield build_gemini_chunk(f"获取历史会话列表失败: `{exc}`", finish_reason="STOP", model_version=model_alias)
                return
            else:
                try:
                    resp = await state.send_ext_request(
                        ext,
                        {"type": "OPEN_CONVERSATION", "target": target_chat},
                        timeout_s=25.0,
                    )
                    if resp.get("ok"):
                        item = resp.get("item") or {}
                        if resp.get("url") or item.get("url"):
                            ext.url = str(resp.get("url") or item["url"])
                        await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                        yield build_gemini_chunk(
                            f"已切换到历史会话：**{item.get('title') or target_chat}**\n\n接下来直接输入消息即可在该历史会话中继续对话。",
                            finish_reason="STOP",
                            model_version=model_alias,
                        )
                    else:
                        yield build_gemini_chunk(
                            f"切换历史会话失败：{resp.get('error') or '未找到匹配会话'}",
                            finish_reason="STOP",
                            model_version=model_alias,
                        )
                except Exception as exc:
                    yield build_gemini_chunk(f"切换历史会话失败: `{exc}`", finish_reason="STOP", model_version=model_alias)
                return

        if not role_rotation.current_conversation(ext):
            await reconcile_pending_rotation(ext)
        session = state.observe_native_metrics(ext)
        # 4) /new or /new <prompt>
        if directive.command == "new":
            chosen_mode = new_mode.group(1) if new_mode else ""
            try:
                opened = await state.send_ext_request(ext, {"type": "NEW_CHAT"}, timeout_s=45.0)
                if opened.get("type") != "NEW_CHAT_DONE" or not opened.get("ok"):
                    detail = str(opened.get("error") or "Could not open a fresh Gemini Web conversation.")[:200]
                    yield build_gemini_chunk(f"Failed to open new chat: {detail}", finish_reason="STOP", model_version=model_alias)
                    return
                await state.retire_rotation_handoff(ext.profile_id, session)
                session = state.mark_native_fresh(ext, opened)
                target = state.extension_target(ext)
                if chosen_mode:
                    result = await state.send_ext_request(
                        ext, {"type": "SWITCH_CHAT_MODE", "target": chosen_mode}, timeout_s=12.0
                    )
                    if not result.get("ok") or str(result.get("chatMode") or "").lower() != chosen_mode:
                        raise RuntimeError("Fresh chat opened, but the chosen mode was not confirmed.")
                    live = await state.send_ext_request(
                        ext, {"type": "INSPECT_DOM", "action": "summary"}, timeout_s=8.0
                    )
                    observed = live.get("data") or {}
                    if (observed.get("url") != opened.get("url")
                            or observed.get("userTurnCount") != 0
                            or str(observed.get("chatMode") or "").lower() != chosen_mode):
                        raise RuntimeError("The new tab did not show the chosen mode.")
                    session.new_chat_mode = chosen_mode
            except Exception as exc:
                yield build_gemini_chunk(f"Failed to open new chat: `{exc}`", finish_reason="STOP", model_version=model_alias)
                return
            await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
            if not new_prompt and not parsed.images:
                yield build_gemini_chunk("Opened a fresh Gemini Web chat and reset session counters to 0.", finish_reason="STOP", model_version=model_alias)
                return
            # Fall through to send the remaining prompt
            prompt_to_send = new_prompt
            apply_prefix = _should_apply_prefix(None, ext.profile_id, session)
        # 5) /handoff or /handoff <next_prompt>
        elif directive.command == "handoff":
            yield build_gemini_chunk("> [Handoff: summarizing current chat before rolling over...]\n\n", model_version=model_alias)
            ok, summary_or_err, handoff_path = await perform_handoff(ext, session, target)
            if not ok:
                yield build_gemini_chunk(f"**Handoff failed:** {summary_or_err}", finish_reason="STOP", model_version=model_alias)
                return
            file_link = f"file:///{Path(handoff_path).as_posix()}"
            if not directive.arg and not parsed.images:
                msg = (
                    f"### Session Handoff Complete\n"
                    f"- Saved brief: [{Path(handoff_path).name}]({file_link})\n"
                    f"- Opened a fresh Gemini Web chat and reset counters to `0`.\n"
                    f"- Your next turn will automatically receive this handoff brief.\n\n"
                    f"---\n{summary_or_err}"
                )
                yield build_gemini_chunk(msg, finish_reason="STOP", model_version=model_alias)
                return
            # Immediately seed the fresh chat with brief + next_prompt
            yield build_gemini_chunk(
                f"> [Handoff saved to [{Path(handoff_path).name}]({file_link}); continuing in fresh chat...]\n\n",
                model_version=model_alias,
            )
            target = state.extension_target(ext)
            session = state.session_for(ext)
            brief = session.pending_handoff_brief
            session.pending_handoff_brief = ""
            prompt_to_send = f"[Session Handoff Brief]\n{brief}\n\n[User Request]\n{directive.arg}"
            apply_prefix = _should_apply_prefix(None, ext.profile_id, session)
        else:
            # Normal turn or /raw, /web, /mcp
            if directive.command == "raw":
                prompt_to_send = directive.arg
                apply_prefix = False
            elif directive.command == "web":
                prompt_to_send = (
                    "Use native Google Search to find accurate, up-to-date information and include clickable "
                    "Markdown citation links for your sources.\n\n"
                    f"{directive.arg}"
                )
                apply_prefix = False
            elif directive.command == "mcp":
                prompt_to_send = directive.arg
                apply_prefix = True
            else:
                prompt_to_send = parsed.text
                apply_prefix = pilot_turn or _should_apply_prefix(None, ext.profile_id, session)

            # Optional auto_handoff if hard limit reached before a normal turn
            cg = state.config.get("context_guard") or {}
            t_per_card = int(cg.get("est_tokens_per_tool_card") or 2000)
            est_now = session.total_est_tokens(t_per_card)
            hard_turns = int(cg.get("hard_warn_turns") or 60)
            hard_tok = int(cg.get("hard_warn_tokens") or 250000)
            if cg.get("auto_handoff") and not pilot_profile and (
                session.turn_count >= hard_turns
                or est_now >= hard_tok
            ):
                yield build_gemini_chunk(
                    f"> [Auto-Handoff: context limit reached ({session.turn_count} turns / ~{est_now // 1000}K est tok) — summarizing and rolling over to a fresh chat...]\n\n",
                    model_version=model_alias,
                )
                ok, _, h_path = await perform_handoff(ext, session, target)
                if ok:
                    target = state.extension_target(ext)
                    session = state.session_for(ext)
                    h_link = f"file:///{Path(h_path).as_posix()}"
                    yield build_gemini_chunk(
                        f"> [Auto-Handoff complete: saved [{Path(h_path).name}]({h_link}), opened fresh chat & reset counters to 0. Continuing your request...]\n\n",
                        model_version=model_alias,
                    )
                else:
                    yield build_gemini_chunk("> [Auto-Handoff skipped due to summary error; continuing current chat.]\n\n", model_version=model_alias)

            # Preserve external client context (e.g. T3 Code / stateless API clients):
            # - Inject concise systemInstruction on turn 0 (or whenever full history is re-seeded)
            # - Inject prior conversation history when client sends multi-turn contents into a
            #   fresh or out-of-sync Gemini Web chat
            context_blocks: List[str] = []
            need_history = bool(
                parsed.history_text
                and (session.turn_count == 0 or parsed.history_turns > session.turn_count * 2 + 1)
            )
            if parsed.system_text and (session.turn_count == 0 or need_history):
                context_blocks.append(f"[System Context]\n{parsed.system_text}")
            if need_history:
                context_blocks.append(f"[Previous Conversation Context]\n{parsed.history_text}")
            if context_blocks:
                prompt_to_send = "\n\n".join(context_blocks) + f"\n\n[Current User Request]\n{prompt_to_send}"

            # If a previous /handoff queued a brief, prepend it once on the fresh chat
            if session.pending_handoff_brief:
                brief = session.pending_handoff_brief
                session.pending_handoff_brief = ""
                prompt_to_send = f"[Session Handoff Brief]\n{brief}\n\n[User Request]\n{prompt_to_send}"

        role_memory_fresh = False
        if pilot_turn:
            try:
                prompt_to_send, role_memory_fresh = await prepare_role_turn(
                    ext, session, pilot_config, prompt_to_send, pilot_origin, pilot_query,
                )
            except (KeyError, OSError, ValueError, RuntimeError, asyncio.TimeoutError, subprocess.SubprocessError) as exc:
                logger.warning("MEMORY_ALERT component=gemini_web stage=prepare status=failed error_type=%s", type(exc).__name__)
                yield build_gemini_chunk(
                    "**Gemini Web Error (role_memory):** 记忆加载或召回失败；原会话保留，可重试。",
                    finish_reason="STOP", model_version=model_alias,
                )
                return
        # Execute the turn on Gemini Web
        usage_meta = {"promptTokenCount": estimate_tokens(prompt_to_send), "candidatesTokenCount": 0, "totalTokenCount": estimate_tokens(prompt_to_send)}
        async for ev in execute_web_turn(
            ext,
            prompt_to_send,
            parsed.images,
            apply_prefix=apply_prefix,
            new_chat=False,
            model_alias=model_alias,
            failure_prompt=parsed.text if pilot_turn else None,
            role_memory_injected=role_memory_fresh,
            canonical_discord_answer=(pilot_profile and pilot_origin == "discord"),
            target_session=session,
            target=target,
            require_native_mcp=directive.command == "mcp",
            source_origin=tracked_origin,
            source_messages=originals,
            source_turn_id=source_turn_id,
            cli_follow=tracked_origin == "cli" and pilot_meta.get("follow_review") is True,
            memory_review_config=source_config if tracked_origin in role_memory.ORIGINS else None,
        ):
            if ev["kind"] == "thought":
                yield build_gemini_chunk(ev["text"], thought=True, model_version=model_alias)
            elif ev["kind"] == "delta":
                yield build_gemini_chunk(ev["text"], model_version=model_alias)
            elif ev["kind"] == "activity":
                frame = build_gemini_chunk("", model_version=model_alias)
                frame["bridgeActivity"] = ev["stage"]
                yield frame
            elif ev["kind"] == "error":
                code = ev.get("code", "error")
                hint = ""
                if code == "context_limit":
                    hint = "\n\n> Your last prompt was cached. Run `/handoff` or `/new` to open a fresh chat and continue cleanly."
                yield build_gemini_chunk(
                    f"\n\n**Gemini Web Error (`{code}`):** {ev.get('error')}{hint}",
                    finish_reason="STOP",
                    usage_metadata=usage_meta,
                    model_version=model_alias,
                )
                return
            elif ev["kind"] == "done":
                if pilot_turn and pilot_origin == "discord":
                    await state.remember_discord_turn(
                        active_profile, ev.get("bound_native_id") or "",
                        session, pilot_query, ev.get("final_text") or "",
                        owner_files=len(parsed.images), reply_files=len(ev.get("generated_files") or []),
                    )
                in_t = int(ev.get("in_tokens") or 0)
                out_t = int(ev.get("out_tokens") or 0)
                usage_meta = {
                    "promptTokenCount": in_t,
                    "candidatesTokenCount": out_t,
                    "totalTokenCount": in_t + out_t,
                }
                footer = context_guard_footer(session)
                frame = build_gemini_chunk(
                    footer,
                    finish_reason="STOP",
                    usage_metadata=usage_meta,
                    model_version=model_alias,
                )
                if ev.get("generated_files"):
                    frame["bridgeGeneratedFiles"] = ev["generated_files"]
                if ev.get("native_response_id") and ev.get("bound_native_id"):
                    frame["bridgeNativeReplyId"] = ":".join((ext.profile_id, ev["bound_native_id"], ev["native_response_id"]))
                if pilot_turn and pilot_origin == "discord":
                    frame["bridgeWaterlineReached"] = False
                if ev.get("memory_receipt"):
                    frame["bridgeMemoryReceipt"] = ev["memory_receipt"]
                if source_config and tracked_origin in role_memory.ORIGINS and not ev.get("memory_receipt"):
                    await checkpoint_waterline(ext, session, source_config)
                yield frame
                if pilot_turn and pilot_origin == "discord":
                    await finish_authorized_review_if_ready(ext, session, pilot_config)
                return


def _should_apply_prefix(override: Optional[bool], profile: str, session: SessionMetrics) -> bool:
    if override is not None:
        return override
    mcp = state.resolve_prefix_settings(profile)
    mode = str(mcp.get("mode") or "always").lower()
    if mode == "always":
        return True
    if mode == "first_turn":
        return session.turn_count == 0
    return False


# ------------------------------------------------------------------ Gemini API


@app.get("/v1beta/models")
async def list_gemini_models_v1beta(request: Request) -> JSONResponse:
    verify_api_auth(request)
    return JSONResponse({"models": DEFAULT_MODELS})


@app.get("/v1/models")
async def list_models_v1(request: Request) -> JSONResponse:
    verify_api_auth(request)
    # Return standard OpenAI format for Bearer-auth clients (Cline, Aider, Cherry Studio, etc.);
    # keep Gemini format when explicitly called with x-goog-api-key.
    if request.headers.get("x-goog-api-key") and not request.headers.get("authorization"):
        return JSONResponse({"models": DEFAULT_MODELS})
    return JSONResponse(build_openai_models_response())


@app.post("/v1/chat/completions")
async def openai_chat_completions(request: Request):
    verify_api_auth(request)
    body = await request.json()
    model_name = str(body.get("model") or "gemini-web").strip() or "gemini-web"
    stream = bool(body.get("stream", False))
    stream_opts = body.get("stream_options") or {}
    include_usage = bool(isinstance(stream_opts, dict) and stream_opts.get("include_usage"))

    gemini_body = openai_chat_to_gemini_body(body)
    completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())

    if stream:
        async def openai_sse_gen() -> AsyncGenerator[str, None]:
            sent_role = False
            last_usage: Optional[Dict[str, int]] = None
            async for chunk in stream_turn_chunks(gemini_body, model_name):
                if chunk.get("usageMetadata"):
                    last_usage = chunk["usageMetadata"]
                cands = chunk.get("candidates") or []
                if not cands:
                    continue
                parts = (cands[0].get("content") or {}).get("parts") or []
                for p in parts:
                    if not isinstance(p, dict):
                        continue
                    txt = p.get("text") or ""
                    if not txt:
                        continue
                    role_val = "assistant" if not sent_role else None
                    sent_role = True
                    if p.get("thought"):
                        frame = build_openai_stream_chunk(
                            completion_id,
                            model_name,
                            created,
                            reasoning_content=txt,
                            role=role_val,
                        )
                    else:
                        frame = build_openai_stream_chunk(
                            completion_id,
                            model_name,
                            created,
                            content=txt,
                            role=role_val,
                        )
                    yield format_openai_sse_frame(frame)

            yield format_openai_sse_frame(
                build_openai_stream_chunk(
                    completion_id,
                    model_name,
                    created,
                    finish_reason="stop",
                    usage_metadata=last_usage if include_usage else None,
                )
            )
            yield format_openai_sse_done()

        return StreamingResponse(
            openai_sse_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    answer_parts: List[str] = []
    thought_parts: List[str] = []
    last_usage: Optional[Dict[str, int]] = None
    async for chunk in stream_turn_chunks(gemini_body, model_name):
        if chunk.get("usageMetadata"):
            last_usage = chunk["usageMetadata"]
        cands = chunk.get("candidates") or []
        if not cands:
            continue
        parts = (cands[0].get("content") or {}).get("parts") or []
        for p in parts:
            if not isinstance(p, dict):
                continue
            txt = p.get("text") or ""
            if not txt:
                continue
            if p.get("thought"):
                thought_parts.append(txt)
            else:
                answer_parts.append(txt)

    return JSONResponse(
        build_openai_chat_completion(
            model=model_name,
            content="".join(answer_parts),
            reasoning_content="".join(thought_parts),
            usage_metadata=last_usage,
            completion_id=completion_id,
        )
    )


@app.get("/v1beta/models/{model_name}")
@app.get("/v1/models/{model_name}")
async def get_gemini_model(model_name: str, request: Request) -> JSONResponse:
    verify_api_auth(request)
    for m in DEFAULT_MODELS:
        if m["name"] == f"models/{model_name}" or m["name"] == model_name:
            return JSONResponse(m)
    return JSONResponse(
        {
            "name": f"models/{model_name}",
            "version": "1.0",
            "displayName": f"Gemini Web Bridge ({model_name})",
            "inputTokenLimit": 1048576,
            "outputTokenLimit": 65536,
            "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"],
        }
    )


@app.post("/v1beta/models/{model_action:path}")
@app.post("/v1/models/{model_action:path}")
async def handle_gemini_model_action(model_action: str, request: Request):
    verify_api_auth(request)
    if ":" not in model_action:
        raise HTTPException(status_code=404, detail="Unsupported model endpoint.")
    model_name, action = model_action.rsplit(":", 1)
    body = await request.json()

    if action == "countTokens":
        parsed = extract_latest_user_turn(body)
        return JSONResponse({"totalTokens": estimate_tokens(parsed.text) + len(parsed.images) * 258})

    if action == "streamGenerateContent":
        alt = (request.query_params.get("alt") or "").lower()
        if alt == "sse":
            async def sse_gen() -> AsyncGenerator[str, None]:
                async for chunk in stream_turn_chunks(body, model_name):
                    yield format_sse_frame(chunk)

            return StreamingResponse(
                sse_gen(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        else:
            # JSON array stream fallback
            async def json_arr_gen() -> AsyncGenerator[str, None]:
                yield "["
                first = True
                async for chunk in stream_turn_chunks(body, model_name):
                    if not first:
                        yield ",\n"
                    first = False
                    yield json.dumps(chunk, ensure_ascii=False)
                yield "]"

            return StreamingResponse(json_arr_gen(), media_type="application/json")

    if action == "generateContent":
        texts: List[str] = []
        last_usage: Optional[Dict[str, int]] = None
        async for chunk in stream_turn_chunks(body, model_name):
            cands = chunk.get("candidates") or []
            if cands:
                parts = (cands[0].get("content") or {}).get("parts") or []
                for p in parts:
                    if isinstance(p, dict) and p.get("text") and not p.get("thought"):
                        texts.append(p["text"])
            if chunk.get("usageMetadata"):
                last_usage = chunk["usageMetadata"]
        return JSONResponse(
            build_gemini_chunk(
                "".join(texts),
                finish_reason="STOP",
                usage_metadata=last_usage,
                model_version=model_name,
            )
        )

    raise HTTPException(status_code=404, detail=f"Unknown Gemini action: {action}")


# --------------------------------------------------------------- Extension WS


async def send_browser_frame(connection: ExtensionConnection, frame: Dict[str, Any]) -> None:
    try:
        await connection.ws.send_text(json.dumps(frame, ensure_ascii=False))
    except Exception:
        state.disconnect_transport(connection)


def acknowledge_browser_turn(turn: BrowserTurn) -> None:
    if turn.modern:
        state.transport.remember_ack(turn)
        state.start_turn_task(send_browser_frame(turn.connection, {**turn.frame("TURN_ACK"),
                                                                  "swReceivedAt": turn.terminal_marker}))


def stamp_browser_phase(turn: InternalTurn, phase: str, timestamp) -> None:
    if type(timestamp) in (int, float) and 0 < timestamp <= (time.time() + 60) * 1000:
        turn.stamp(phase, timestamp / 1000)


async def record_browser_submission(conn, msg, browser_turn) -> None:
    if (browser_turn is None or not browser_turn.matches(conn, msg) or browser_turn.connection is not conn
            or browser_turn.terminal_received):
        return
    turn = state.internal_turns.active.get(browser_turn.turn_id)
    if turn is None or turn.terminal is not None:
        return
    if msg["type"] == "TURN_CANCEL_INTENT":
        turn.submission["cancelIntent"] = True
        state.internal_turns.save(turn)
        return
    anchor, path = msg.get("anchor"), msg.get("conversationPath")
    native = turn.submission.get("conversationId") or ""
    if (not isinstance(anchor, str) or not re.fullmatch(r"\[turn:[0-9a-f]{6}\]", anchor)
            or path != ("/app/" + native if native else "/app")
            or turn.submission.get("anchor", anchor) != anchor or turn.submission.get("cancelIntent")):
        return
    turn.submission.update(anchor=anchor, cancelIntent=False)
    state.internal_turns.save(turn)
    await send_browser_frame(conn, browser_turn.frame("TURN_PREPARE_ACK"))


async def accept_late_browser_terminal(conn, msg) -> None:
    turn = state.internal_turns.get(msg["turnId"])
    if turn is None and msg.get("type") == "TURN_ERROR":
        # A service restart can strand a CLI error in the extension's replay queue.
        # Only acknowledge the exact error frame after independent, successful resumption.
        # The extension may relay a terminal from an earlier document of this tab.
        # Compare the original document with the persisted job, never the new page.
        if (conn.doc_id and isinstance(msg.get("docId"), str) and msg["docId"]
                and msg.get("profileId") == conn.profile_id
                and msg.get("tabId") == conn.tab_id and msg.get("connEpoch") == conn.conn_epoch
                and type(msg.get("swReceivedAt")) is int and msg["swReceivedAt"] > 0
                and await asyncio.to_thread(state.memory_review.sources.completed_retry,
                                           conn.profile_id, conn.tab_id, msg["docId"], msg["turnId"])):
            await send_browser_frame(conn, {"type": "TURN_ACK", **{key: msg[key] for key in
                ("turnId", "profileId", "tabId", "docId", "connEpoch", "swReceivedAt")}})
        return
    if (turn is None or not turn.terminal or not turn.browser_origin or not turn.submission.get("anchor")
            or turn.browser_origin != (conn.profile_id, conn.tab_id, msg.get("docId"))
            or msg.get("profileId") != conn.profile_id or msg.get("tabId") != conn.tab_id
            or msg.get("connEpoch") != conn.conn_epoch):
        return
    ack = {"type": "TURN_ACK", **{key: msg.get(key) for key in
           ("turnId", "profileId", "tabId", "docId", "connEpoch", "swReceivedAt")}}
    code = turn.terminal[1].get("code")
    recoverable = turn.status == "unknown" and code in {
        "engine_restart", "timeout", "ws_disconnected", "result_unknown", "bridge_error", "stop_unconfirmed",
    } and turn.terminal[1].get("reason") != "owner_web_stop"
    if not recoverable:
        await send_browser_frame(conn, ack)
        return
    web_stop = msg["type"] == "TURN_ERROR" and msg.get("reason") == "owner_web_stop"
    if web_stop and msg.get("code") in {"cancelled", "stop_unconfirmed"}:
        code = msg["code"]
        turn.submission["cancelIntent"] = True
        state.internal_turns.finish_late(turn, "cancelled" if code == "cancelled" else "unknown", "error",
            {"code": code, "reason": "owner_web_stop", "unknownState": code != "cancelled"})
    elif msg["type"] == "TURN_DONE" and not turn.submission.get("cancelIntent"):
        path, user, reply = msg.get("conversationPath"), msg.get("nativeUserId"), msg.get("nativeResponseId")
        native = turn.submission.get("conversationId")
        final = msg.get("finalText")
        if (not isinstance(path, str) or not re.fullmatch(r"/app/[A-Za-z0-9_-]+", path)
                or (native and path != "/app/" + native) or turn.submission["anchor"] != msg.get("nativeUserAnchor")
                or (turn.submission.get("nativeUserId") and turn.submission["nativeUserId"] != user)
                or not isinstance(reply, str) or not reply or not isinstance(final, str)):
            return
        files = []
        for image in msg.get("images") or []:
            try:
                record = await asyncio.to_thread(state.media_store.save_base64_image, image.get("dataBase64"),
                    mime_type=image.get("mimeType") or "image/png", source="gemini", alt=image.get("alt") or "Generated Image")
                files.append(record["filename"])
            except (OSError, ValueError, TypeError):
                logger.warning("Late Gemini media could not be saved for %s", turn.turn_id)
        text, _ = native_review.split_final(final)
        if not text.strip() and not files:
            return
        native = path.removeprefix("/app/")
        turn.submission.update(conversationId=native, url="https://gemini.google.com" + path, nativeUserId=user, nativeReplyId=reply)
        stamp_browser_phase(turn, "web_completed", msg.get("completedAt"))
        stamp_browser_phase(turn, "web_bound", msg.get("webBoundAt"))
        stamp_browser_phase(turn, "sw_received", msg.get("swReceivedAt"))
        state.internal_turns.finish_late(turn, "completed_late", "done", {"text": text,
            "files": files, "nativeReplyId": ":".join((turn.profile, native, reply)),
            "conversationId": native, "partialMediaWarning": msg.get("partialMediaWarning")})
        logger.info("Discord turn %s recovered by its original submission anchor", turn.turn_id)
    elif msg["type"] == "TURN_ERROR":
        pass  # The extension may keep a read-only witness after a timeout.
    else:
        return
    await send_browser_frame(conn, ack)


async def request_browser_stop(turn: BrowserTurn) -> tuple[bool, bool]:
    ext = turn.connection
    idle = False
    clicked = False
    try:
        if turn.recover_by is None:
            response = await asyncio.wait_for(
                state.send_ext_request(ext, turn.frame("STOP_TURN"), timeout_s=STOP_TIMEOUT_S),
                timeout=STOP_TIMEOUT_S,
            )
            clicked = bool(response.get("clickedStop"))
            idle = turn.modern and response.get("type") == "STOP_TURN_RESULT" and response.get("idle") is True
    except Exception as exc:
        logger.debug("Gemini stop confirmation unavailable: %s", type(exc).__name__)
    return idle, clicked


async def _stop_browser_turn(turn: BrowserTurn) -> Dict[str, Any]:
    idle, clicked = await request_browser_stop(turn)
    status = "cancelled" if idle else "unknown"
    code = "cancelled" if idle else "stop_unconfirmed"
    message = "Interrupted by the user." if idle else "Gemini page idle state could not be confirmed."
    if not idle:
        state.transport.uncertain.add(turn.idle_key())
    internal = state.internal_turns.active.get(turn.turn_id)
    if internal is not None:
        state.internal_turns.finish(internal, status, "error", {
            "code": code, "message": message, "unknownState": not idle,
        })
    if idle:
        acknowledge_browser_turn(turn)
    turn.events.put_nowait({"type": "_STOPPED", "code": code, "error": message, "idle": idle})
    return {"status": status, "idle": idle, "clickedStop": clicked}


async def abort_browser_turn(turn: BrowserTurn, *, allow_legacy: bool = False) -> Dict[str, Any]:
    if turn.terminal_received:
        return {"status": "terminal_pending"}
    if not turn.modern and not allow_legacy:
        return {"status": "unsupported", "idle": False}
    if turn.stop_task is None:
        turn.stop_task = state.start_turn_task(_stop_browser_turn(turn))
    return await asyncio.shield(turn.stop_task)


async def confirm_unknown_turn_idle(origin: tuple[str, int | None, str] | None, *, allow_new_document=False) -> bool:
    if not origin or origin[1] is None or not origin[2]:
        return False
    async with state.browser.lease(background=True) as acquired:
        if not acquired or state.transport.turns or state.internal_turns.active:
            return False
        ext = next((peer for peer in state.extensions.values()
                    if peer.hello_received and not peer.superseded and turn_identity(peer) == origin), None)
        if ext is None and allow_new_document:
            latest = state.get_extension(origin[0])
            if latest and turn_identity(latest)[:2] == origin[:2]:
                ext = latest
        if ext is None:
            return False
        expected = turn_identity(ext)
        scope = state.extension_target(ext)
        epoch = ext.conn_epoch
        try:
            observed = await asyncio.wait_for(
                state.send_ext_request(ext, {"type": "GET_STATUS"}, timeout_s=2.0, target=scope), timeout=2.0,
            )
        except (OSError, RuntimeError, asyncio.TimeoutError, WebSocketDisconnect):
            return False
        return (
            state.resolve_target(scope) is ext and turn_identity(ext) == expected
            and state.latest_tab_epoch.get(origin[:2]) == epoch
            and not state.browser.waiting() and not state.transport.turns and not state.internal_turns.active
            and observed.get("type") == "HELLO" and observed.get("pageIdle") is True
            and (observed.get("profileId"), observed.get("tabId"), observed.get("docId")) == expected
        )


@app.get("/internal/discord-deliveries/{channel_id}")
async def internal_pending_discord_deliveries(channel_id: str, request: Request):
    verify_api_auth(request)
    if not re.fullmatch(r"\d{17,22}", channel_id):
        raise HTTPException(status_code=422, detail="Invalid Discord channel ID.")
    return [{
        "turnId": turn.turn_id, "clientRequestId": turn.client_request_id, "profile": turn.profile,
        **turn.terminal[1],
    } for turn in state.internal_turns.undelivered(channel_id)]


@app.get("/internal/turns/{turn_id}/idle")
async def internal_observe_turn_idle(turn_id: str, request: Request):
    verify_api_auth(request)
    turn = state.internal_turns.get(turn_id)
    if turn and turn.status in {"completed", "completed_late", "cancelled"}:
        return {"turnId": turn_id, "idle": True}
    origin = turn.browser_origin if turn and turn.status == "unknown" else state.internal_turns.recovery_origin(turn_id)
    return {"turnId": turn_id, "idle": await confirm_unknown_turn_idle(
        origin, allow_new_document=bool(turn and turn.submission.get("anchor")))}


@app.post("/internal/turns/{turn_id}/abort")
async def internal_abort_turn(turn_id: str, request: Request):
    verify_api_auth(request)
    turn = state.internal_turns.get(turn_id)
    if turn is None:
        origin = state.internal_turns.recovery_origin(turn_id)
        if not origin:
            raise HTTPException(status_code=404, detail="Turn is unavailable.")
        return {"turnId": turn_id, "status": "unknown", "idle": await confirm_unknown_turn_idle(origin)}
    if turn.terminal is None:
        browser_turn = state.transport.turns.get(turn_id)
        if browser_turn is None and turn.status == "queued":
            turn.not_submitted = True
            state.internal_turns.finish(turn, "cancelled", "error", {
                "code": "cancelled", "message": "Interrupted by the user.", "unknownState": False,
            })
            if turn.task is not None:
                turn.task.cancel()
            return {"turnId": turn_id, "status": "cancelled", "idle": False, "notSubmitted": True}
        if browser_turn is not None:
            result = await abort_browser_turn(browser_turn)
            if result["status"] == "unsupported":
                return JSONResponse({"turnId": turn_id, "status": "unsupported", "idle": False}, status_code=409)
            if result["status"] == "terminal_pending":
                try:
                    await asyncio.wait_for(turn.finished.wait(), timeout=STOP_TIMEOUT_S)
                except asyncio.TimeoutError:
                    return {"turnId": turn_id, "status": "terminal_pending", "idle": False}
            return {
                "turnId": turn_id, "status": turn.status,
                "idle": result.get("idle", turn.status == "completed"),
            }
    if turn.not_submitted:
        return {"turnId": turn_id, "status": turn.status, "idle": False, "notSubmitted": True}
    if turn.status == "unknown":
        return {"turnId": turn_id, "status": turn.status, "idle": await confirm_unknown_turn_idle(turn.browser_origin)}
    return {"turnId": turn_id, "status": turn.status, "idle": turn.status in {"completed", "cancelled"}}


def discord_role_prompt(owner_text: str, reply_guide: str, turn_count: int) -> str:
    if not reply_guide:
        return owner_text
    prompt = f"User message\n{owner_text}"
    if turn_count % 20 == 0:
        return f"{prompt}\n\nDiscord 回复方式\n{reply_guide}"
    return prompt


async def run_internal_turn(
    turn: InternalTurn, target: BrowserTarget, owner_text: str, reply_guide: str,
    images: List[Dict[str, Any]], source: str, handoff: list[dict[str, Any]], source_messages=None,
) -> None:
    try:
        async with state.browser.lease():
            if turn.terminal is not None:
                return
            ext = state.resolve_target(target)
            if ext is None and target.client_id is None:
                state.internal_turns.finish(turn, "failed", "error", {
                    "code": "profile_offline", "message": "The target Gemini Profile is offline.",
                    "unknownState": False,
                })
                return
            if ext is None:
                state.internal_turns.finish(turn, "failed", "error", {
                    "code": "target_changed", "message": "The target Gemini conversation changed while queued.",
                    "unknownState": False,
                })
                return
            if not target.conversation:
                await reconcile_pending_rotation(ext)
            session = state.observe_native_metrics(ext)
            owner_turn = source == "discord" and bool(owner_text.strip() or images)
            config = role_config_for(turn.profile)
            native_config = source_native_config(turn.profile)
            prompt = owner_text if owner_text.strip() else "请查看本条消息的附件。"
            if reply_guide:
                if config is not None and source == "discord":
                    if owner_text.strip():
                        prompt = discord_role_prompt(owner_text, reply_guide, session.turn_count)
                    elif session.turn_count % 20 == 0:
                        prompt += "\n\nDiscord 回复方式\n" + reply_guide
                elif config is not None:
                    prompt = f"User message\n{prompt}\n\nDiscord 回复方式\n{reply_guide}"
                else:
                    prompt = "\n\n".join(part for part in (prompt, reply_guide) if part)
            if handoff and source == "discord":
                prompt += "\n\n[同一 Gemini 后端的前序会话参考]\n" + json.dumps(handoff, ensure_ascii=False)
            fresh = False
            if config is not None:
                try:
                    prompt, fresh = await prepare_role_turn(
                        ext, session, config, prompt, source, owner_text if owner_turn else "",
                    )
                except (KeyError, OSError, ValueError, RuntimeError, asyncio.TimeoutError, subprocess.SubprocessError):
                    state.internal_turns.finish(turn, "failed", "error", {
                        "code": "role_memory", "message": "记忆加载或召回失败；原会话保留，可重试。", "unknownState": False,
                    })
                    return
            if state.resolve_target(target) is not ext:
                state.internal_turns.finish(turn, "failed", "error", {
                    "code": "target_changed", "message": "The target Gemini conversation changed before submission.",
                    "unknownState": False,
                })
                return
            async for event in execute_web_turn(
                ext, prompt, images, apply_prefix=True, canonical_discord_answer=True,
                internal_turn=turn, target_session=session, role_memory_injected=fresh, target=target,
                carry_handoff=owner_turn,
                source_origin=source,
                source_messages=owner_source_messages(owner_text, len(images), source_messages) if owner_turn else [],
                memory_review_config=native_config if owner_turn else None,
            ):
                if event["kind"] == "error":
                    code = event["code"]
                    unknown = event.get("unknown_state", code in {"timeout", "ws_disconnected"})
                    status = "cancelled" if code == "cancelled" else "unknown" if unknown else "failed"
                    state.internal_turns.finish(turn, status, "error", {
                        "code": code, "message": event["error"], "unknownState": unknown, "reason": event.get("reason"),
                    })
                elif event["kind"] == "done":
                    native_reply = None
                    conversation = event["bound_native_id"]
                    if conversation and event["native_response_id"]:
                        native_reply = ":".join((turn.profile, conversation, event["native_response_id"]))
                    if owner_turn and config is not None:
                        await state.remember_discord_turn(
                            turn.profile, conversation, session, owner_text, event["final_text"],
                            owner_files=len(images), reply_files=len(event["generated_files"]),
                            source_messages=source_messages,
                        )
                    result = {
                        "text": event["final_text"],
                        "files": event["generated_files"],
                        "nativeReplyId": native_reply,
                        "conversationId": conversation or None,
                        "waterlineReached": False,
                        "partialMediaWarning": event["partial_media_warning"],
                    }
                    if event.get("mcp_mount"):
                        result["mcpMount"] = event["mcp_mount"]
                    if event.get("memory_receipt"):
                        result["memoryReceipt"] = event["memory_receipt"]
                    state.internal_turns.finish(turn, "completed", "done", result)
                    if owner_turn and native_config and not event.get("memory_receipt"):
                        await checkpoint_waterline(ext, session, native_config)
            if owner_turn and config is not None and turn.status == "completed":
                await finish_authorized_review_if_ready(ext, session, config)
    except Exception as exc:
        logger.warning("Internal turn failed: %s", type(exc).__name__)
        unknown = turn.status != "queued"
        state.internal_turns.finish(turn, "unknown" if unknown else "failed", "error", {
            "code": "bridge_error", "message": "Gemini bridge could not finish the turn.", "unknownState": unknown,
        })


@app.post("/internal/turns", status_code=202)
async def internal_create_turn(request: Request):
    verify_api_auth(request)
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON request.") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="A turn object is required.")
    client_request_id = body.get("clientRequestId")
    profile = body.get("profile")
    owner_text = body.get("ownerText")
    reply_guide = body.get("replyGuide", "")
    images = body.get("attachments", [])
    handoff = body.get("handoff", [])
    source_messages = body.get("sourceMessages")
    source = body.get("source")
    if not (
        isinstance(client_request_id, str) and 0 < len(client_request_id.strip()) <= 256
        and isinstance(profile, str) and bool(profile)
        and isinstance(owner_text, str) and isinstance(reply_guide, str)
        and isinstance(handoff, list) and len(handoff) <= 100
        and all(isinstance(line, dict) and line.get("role") in ("user", "assistant")
                and isinstance(line.get("content"), str) for line in handoff)
        and sum(len(line["content"]) for line in handoff) <= 35_000
        and isinstance(images, list) and (owner_text.strip() or images)
        and isinstance(source, str) and source in {"discord", "care"}
        and all(isinstance(image, dict) and isinstance(image.get("dataBase64"), str)
                and isinstance(image.get("mimeType"), str)
                and bool(re.fullmatch(r"[A-Za-z0-9.+_-]+/[A-Za-z0-9.+_-]+", image["mimeType"]))
                and isinstance(image.get("filename"), str)
                and bool(image["filename"]) and image["filename"] not in (".", "..")
                and not any(ch in image["filename"] for ch in "/\\\x00")
                and (source == "discord" or image["mimeType"].startswith("image/"))
                for image in images)
    ):
        raise HTTPException(status_code=422, detail="Invalid internal turn fields.")
    if source_messages is not None:
        if not (source == "discord" and isinstance(source_messages, list) and source_messages
                and all(isinstance(m, dict) and isinstance(m.get("messageId"), str) and m["messageId"]
                        and isinstance(m.get("text"), str) and type(m.get("attachmentCount")) is int
                        and m["attachmentCount"] >= 0 for m in source_messages)
                and len({m["messageId"] for m in source_messages}) == len(source_messages)
                and client_request_id.rsplit(":", 1)[-1] == source_messages[0]["messageId"]
                and "\n\n".join(m["text"] for m in source_messages if m["text"]) == owner_text
                and sum(m["attachmentCount"] for m in source_messages) == len(images)):
            raise HTTPException(status_code=422, detail="Discord source messages do not match this turn.")
    profiles = (state.config.get("profiles") or {}).get("items") or {}
    if profile not in profiles and profile != state.active_profile_id():
        raise HTTPException(status_code=404, detail="Unknown Gemini Profile.")
    try:
        receipt, turn = state.internal_turns.submit(profile, client_request_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="This request ID targets another Gemini Profile.") from exc
    if turn is not None:
        received = body.get("discordReceivedAt")
        stamp_browser_phase(turn, "discord_received", received)
        turn.stamp("http_accepted")
        state.internal_turns.save(turn)
        if source_native_config(profile):
            originals = owner_source_messages(owner_text, len(images), source_messages) if source == "discord" else []
            await asyncio.to_thread(state.memory_review.sources.receive, turn.turn_id, profile, source, originals)
        target = state.capture_target(profile)
        turn.task = state.start_turn_task(run_internal_turn(
            turn, target, owner_text, reply_guide, images, source, handoff, source_messages))
    return receipt


@app.get("/internal/turns")
async def internal_lookup_turn_receipt(request: Request):
    verify_api_auth(request)
    profile = request.query_params.get("profile")
    request_id = request.query_params.get("clientRequestId")
    if not profile or not request_id or len(request_id) > 256:
        raise HTTPException(status_code=422, detail="Profile and client request ID are required.")
    receipt = state.internal_turns.lookup_receipt(profile, request_id)
    if receipt is None:
        raise HTTPException(status_code=404, detail="Original turn receipt is unavailable.")
    return receipt


def internal_turn_for_request(request: Request, turn_id: str) -> InternalTurn:
    verify_api_auth(request)
    turn = state.internal_turns.get(turn_id)
    if turn is None:
        raise HTTPException(status_code=404, detail="Turn is unavailable.")
    return turn


@app.get("/internal/turns/{turn_id}")
async def internal_get_turn(turn_id: str, request: Request):
    turn = internal_turn_for_request(request, turn_id)
    if turn.terminal is not None:
        event, payload = turn.terminal
        receipt = {"status": turn.status, "event": event, "phases": turn.phases, **payload}
        if turn.delivery is not None:
            receipt["delivery"] = turn.delivery
        return receipt
    return {"turnId": turn_id, "status": turn.status}


@app.put("/internal/turns/{turn_id}/delivery")
async def internal_record_delivery(turn_id: str, request: Request):
    turn = internal_turn_for_request(request, turn_id)
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON request.") from exc
    if not isinstance(body, dict) or body.get("clientRequestId") != turn.client_request_id:
        raise HTTPException(status_code=409, detail="Delivery does not match the original request.")
    status = body.get("status")
    if status not in ("delivered", "partial", "unconfirmed", "skipped"):
        raise HTTPException(status_code=422, detail="Invalid Discord delivery state.")
    if turn.status not in ("completed", "completed_late"):
        raise HTTPException(status_code=409, detail="The original answer has not completed.")
    if status == "delivered" and turn.delivery_plan and any(
            turn.delivery_parts.get(item["piece"], {}).get("status") != "sent" for item in turn.delivery_plan):
        raise HTTPException(status_code=409, detail="Discord still has an unconfirmed delivery piece.")
    # Receipts must not regress if an older response arrives after a completed delivery.
    if turn.delivery not in ("delivered", "skipped") and not (turn.delivery == "partial" and status == "unconfirmed"):
        turn.delivery = status
    if turn.delivery == "delivered":
        turn.stamp("discord_delivered")
    state.internal_turns.save(turn)
    return {"turnId": turn_id, "delivery": turn.delivery}


@app.get("/internal/turns/{turn_id}/delivery")
async def internal_get_delivery(turn_id: str, request: Request):
    turn = internal_turn_for_request(request, turn_id)
    if request.query_params.get("clientRequestId") != turn.client_request_id:
        raise HTTPException(status_code=409, detail="Delivery does not match the original request.")
    return {"turnId": turn_id, "parts": turn.delivery_parts, "sticker": turn.delivery_sticker,
            "voice": turn.delivery_voice, "plan": turn.delivery_plan}


@app.put("/internal/turns/{turn_id}/delivery/plan")
async def internal_freeze_delivery_plan(turn_id: str, request: Request):
    verify_api_auth(request)
    body = await request.json()
    turn = internal_turn_for_request(request, turn_id)
    if (not isinstance(body, dict) or body.get("clientRequestId") != turn.client_request_id
            or turn.status not in ("completed", "completed_late")):
        raise HTTPException(status_code=409, detail="Delivery plan does not match the completed request.")
    if turn.delivery_plan is None:
        plan = body.get("plan")
        if not isinstance(plan, list) or len(plan) > 5000:
            raise HTTPException(status_code=422, detail="Invalid Discord delivery plan.")
        keys = set()
        for item in plan:
            if (not isinstance(item, dict) or not all(isinstance(value, str) for value in item.values())
                    or item.get("kind") not in {"text", "voice", "sticker", "image"}
                    or not re.fullmatch(r"(?:text|voice|sticker|image):(?:\d{1,5}(?::\d{1,5})?|[a-f0-9]{16})", item.get("piece", ""))
                    or not re.fullmatch(r"[a-f0-9]{24}", item.get("nonce", ""))
                    or not re.fullmatch(r"[a-f0-9]{64}", item.get("fingerprint", ""))
                    or item["piece"] in keys
                    or (item["kind"] == "text" and not 0 < len(item.get("content", "")) <= 2000)
                    or (item["kind"] != "text" and (not item.get("path") or not item.get("filename")))):
                raise HTTPException(status_code=422, detail="Invalid Discord delivery plan piece.")
            keys.add(item["piece"])
        if not set(turn.delivery_parts).issubset(keys):
            raise HTTPException(status_code=409, detail="The previous pieces do not fit this delivery plan.")
        state.internal_turns.checkpoint_delivery(turn, "delivery_plan", plan)
    return {"turnId": turn_id, "plan": turn.delivery_plan}

@app.put("/internal/turns/{turn_id}/delivery/piece")
async def internal_update_delivery_piece(turn_id: str, request: Request):
    verify_api_auth(request)
    body = await request.json()
    turn = internal_turn_for_request(request, turn_id)
    if not isinstance(body, dict) or body.get("clientRequestId") != turn.client_request_id or turn.status not in ("completed", "completed_late"):
        raise HTTPException(status_code=409, detail="Delivery does not match a completed original request.")
    piece = body.get("piece")
    status = body.get("status")
    attempt = body.get("attempt")
    if not isinstance(piece, str) or not re.fullmatch(r"(?:(?:text|voice|image|sticker|notice|dispatch):\d{1,5}(?::\d{1,5})?|image:[0-9a-f]{16})", piece):
        raise HTTPException(status_code=422, detail="Invalid Discord delivery piece.")
    if status not in ("start", "sent"):
        raise HTTPException(status_code=422, detail="Invalid Discord delivery piece status.")
    if attempt is not None and (not isinstance(attempt, str) or not re.fullmatch(r"[a-f0-9-]{36}", attempt)):
        raise HTTPException(status_code=422, detail="Invalid Discord delivery attempt.")
    if status == "start" and piece not in turn.delivery_parts:
        if turn.delivery_plan is not None:
            next_piece = next((item["piece"] for item in turn.delivery_plan
                               if turn.delivery_parts.get(item["piece"], {}).get("status") != "sent"), None)
            if piece != next_piece:
                raise HTTPException(status_code=409, detail="An earlier Discord piece needs confirmation.")
        entry = {"status": "sending"}
        if attempt:
            entry["attempt"] = attempt
        state.internal_turns.checkpoint_delivery(turn, "delivery_parts", {**turn.delivery_parts, piece: entry})
        return {"turnId": turn_id, "state": "start"}
    current = turn.delivery_parts.get(piece, {})
    if status == "start" and attempt and attempt == current.get("attempt") and current.get("status") == "sending":
        return {"turnId": turn_id, "state": "start"}
    if status == "sent" and current.get("status") == "sending":
        message_id = body.get("messageId")
        if not isinstance(message_id, str) or not re.fullmatch(r"\d{17,22}", message_id):
            raise HTTPException(status_code=422, detail="Invalid Discord message receipt.")
        if any(other != piece and value.get("messageId") == message_id for other, value in turn.delivery_parts.items()):
            raise HTTPException(status_code=409, detail="Discord message already confirms another piece.")
        state.internal_turns.checkpoint_delivery(turn, "delivery_parts", {
            **turn.delivery_parts, piece: {"status": "sent", "messageId": message_id},
        })
    return {"turnId": turn_id, "state": turn.delivery_parts.get(piece, {}).get("status", "missing")}

@app.put("/internal/turns/{turn_id}/delivery/sticker")
async def internal_choose_delivery_sticker(turn_id: str, request: Request):
    verify_api_auth(request)
    body = await request.json()
    turn = internal_turn_for_request(request, turn_id)
    if not isinstance(body, dict) or body.get("clientRequestId") != turn.client_request_id or turn.status not in ("completed", "completed_late"):
        raise HTTPException(status_code=409, detail="Sticker does not match a completed original request.")
    sticker = body.get("sticker")
    if not isinstance(sticker, str) or len(sticker) > 4096:
        raise HTTPException(status_code=422, detail="Invalid Discord sticker.")
    if turn.delivery_sticker is None:
        turn.delivery_sticker = sticker
        state.internal_turns.save(turn)
    return {"turnId": turn_id, "sticker": turn.delivery_sticker}


@app.put("/internal/turns/{turn_id}/delivery/voice")
async def internal_choose_delivery_voice(turn_id: str, request: Request):
    verify_api_auth(request)
    body = await request.json()
    turn = internal_turn_for_request(request, turn_id)
    if not isinstance(body, dict) or body.get("clientRequestId") != turn.client_request_id or turn.status not in ("completed", "completed_late"):
        raise HTTPException(status_code=409, detail="Voice does not match a completed original request.")
    index = body.get("index")
    choice = body.get("choice")
    if type(index) is not int or not 0 <= index <= 1000 or choice not in ("voice", "text"):
        raise HTTPException(status_code=422, detail="Invalid Discord voice fallback.")
    key = str(index)
    if key not in turn.delivery_voice:
        turn.delivery_voice[key] = choice
        state.internal_turns.save(turn)
    return {"turnId": turn_id, "choice": turn.delivery_voice[key]}


def internal_sse(event: str, payload: Dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@app.get("/internal/turns/{turn_id}/events")
async def internal_turn_events(turn_id: str, request: Request):
    turn = internal_turn_for_request(request, turn_id)

    async def event_stream():
        stage_index = 0
        while True:
            if turn.terminal is not None:
                yield internal_sse(*turn.terminal)
                return
            turn.changed.clear()
            for stage in turn.stages[stage_index:]:
                stage_index += 1
                yield internal_sse("stage", {"turnId": turn_id, "stage": stage})
            if turn.terminal is not None:
                continue
            try:
                await asyncio.wait_for(turn.changed.wait(), timeout=15)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"

    return StreamingResponse(
        event_stream(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/internal/control")
async def internal_control(request: Request):
    verify_api_auth(request)
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON request.") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="A control object is required.")
    action = body.get("action")
    profile = body.get("profile", state.active_profile_id())
    target = body.get("target", "")
    conversation_id = body.get("conversationId", "")
    launch = body.get("launch", True)
    confirm_outline = body.get("confirmOutline", False)
    if not (isinstance(action, str) and isinstance(profile, str) and isinstance(target, str)
            and isinstance(conversation_id, str) and type(launch) is bool and type(confirm_outline) is bool):
        raise HTTPException(status_code=422, detail="Invalid internal control fields.")
    profiles = (state.config.get("profiles") or {}).get("items") or {}
    if profile not in profiles and profile != state.active_profile_id():
        raise HTTPException(status_code=404, detail="Unknown Gemini Profile.")
    selected = state.capture_target(profile)
    result = {"ok": True, "profile": profile, "conversationId": selected.conversation or None,
              "resetHandoffCursor": False}
    if action == "stop_bridge":
        if not hasattr(state, "request_shutdown") or state.browser.busy():
            raise HTTPException(status_code=409, detail="The bridge has an active operation.")
        state.request_shutdown()
        return result
    if action == "memory_status":
        config = source_native_config(profile)
        if config is None:
            raise HTTPException(status_code=404, detail="Native Memory Control is unavailable.")
        try:
            report = await native_review_status(profile, selected.conversation, config, target or None)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise HTTPException(status_code=404, detail="Memory Control receipt is unavailable.") from exc
        return {**result, **report}
    if action == "status":
        ext = state.resolve_target(selected)
        session = state.snapshot_session(ext)
        config = role_config_for(profile) if ext is not None else None
        tokens_per_tool = int((state.config.get("context_guard") or {}).get("est_tokens_per_tool_card") or 2000)
        return {**result, "connected": ext is not None, "editorReady": bool(ext and ext.editor_ready),
                "activeProfile": state.active_profile_id(), "busy": state.browser.busy(),
                "countedTurns": session.turn_count, "estimatedTokens": session.total_est_tokens(tokens_per_tool),
                "waterlineReached": False,
                "reviewStatus": session.role_review.status if session.role_review else None}
    if action == "profile" and not target:
        memory = state.config.get("role_memory") or {}
        legacy = {memory.get("profile") or "default", *(memory.get("profiles") or [])}
        accounts = []
        for pid, info in profiles.items():
            extension = state.get_extension(pid)
            label = info.get("display_name") or info.get("label") or pid
            accounts.append({"id": pid, "label": label, "display_name": label,
                             "aliases": info.get("aliases") or [pid],
                             "discord_enabled": info.get("discord_enabled", pid in legacy) is True,
                             "editorReady": bool(extension and extension.editor_ready)})
        return {**result, "activeProfile": state.active_profile_id(),
                "profiles": accounts}
    if action == "prepare_profile":
        if target != profile:
            raise HTTPException(status_code=422, detail="Profile preparation must match the requested account.")
        return {**result, **await switch_profile(profile, launch, persist=False)}

    async with state.browser.lease():
        try:
            if action == "profile":
                changed = target != state.active_profile_id()
                switched = await switch_profile(target, launch)
                return {**result, **switched, "profile": target, "resetHandoffCursor": changed,
                        "conversationId": state.capture_target(target).conversation or None}
            ext = state.resolve_target(selected)
            if ext is None:
                if action == "usage" and selected.client_id is None:
                    return {**result, "usage": state.summarize_usage(profile)}
                code = 409 if selected.client_id is not None else 503
                raise HTTPException(status_code=code, detail="Target Gemini conversation is unavailable.")
            if conversation_id and conversation_id != selected.conversation:
                raise HTTPException(status_code=409, detail="Target Gemini conversation does not match.")
            data = await control_browser(ext, action, target, conversation_id, confirm_outline, selected)
        except asyncio.TimeoutError as exc:
            raise HTTPException(status_code=504, detail="The Gemini browser did not confirm this control.") from exc
        except (RuntimeError, OSError, ValueError) as exc:
            logger.warning("Structured browser control failed: %s", type(exc).__name__)
            raise HTTPException(status_code=502, detail="The Gemini browser could not complete this control.") from exc
        return {**result, "conversationId": role_rotation.current_conversation(ext) or None, **data}


async def control_browser(
    ext, action: str, target: str, conversation_id: str, confirm_outline: bool, scope: BrowserTarget,
) -> Dict[str, Any]:
    if action == "usage":
        await state.send_ext_request(ext, {"type": "FETCH_OFFICIAL_USAGE"}, timeout_s=35, target=scope)
        return {"usage": state.summarize_usage(ext.profile_id)}
    if action == "review":
        return await review_conversation(ext, state.observe_native_metrics(ext), conversation_id, confirm_outline)
    if action == "handoff":
        ok, summary, path = await perform_handoff(ext, state.observe_native_metrics(ext), scope)
        return {"ok": ok, "summary": summary if ok else "", "handoffPath": path,
                "error": "" if ok else summary, "resetHandoffCursor": ok}
    if action == "restore_conversation":
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", target):
            raise HTTPException(status_code=422, detail="Invalid native conversation ID.")
        if scope.conversation == target:
            return {"ok": True, "conversationId": target}
        url = "https://gemini.google.com/app/" + target
        result = await state.send_ext_request(ext, {"type": "OPEN_CONVERSATION", "target": url},
                                              timeout_s=25, target=scope)
        opened_url = str(result.get("url") or "").split("?")[0].split("#")[0].rstrip("/")
        if not result.get("ok") or opened_url != url:
            return {"ok": False, "error": "上次确认的 Gemini 会话未能打开，请核对原会话。"}
        ext.url = result["url"]
        return {"ok": True, "conversationId": target}
    if action == "new":
        if target not in {"", "chat", "task"}:
            raise HTTPException(status_code=400, detail="Mode must be 'chat' or 'task'.")
        previous = state.session_for(ext)
        opened = await state.send_ext_request(ext, {"type": "NEW_CHAT"}, timeout_s=45, target=scope)
        if not opened.get("ok"):
            return {"ok": False, "error": opened.get("error") or "Fresh Gemini conversation was not confirmed."}
        await state.retire_rotation_handoff(ext.profile_id, previous)
        session = state.mark_native_fresh(ext, opened)
        data = {"resetHandoffCursor": True}
        if target:
            scope = state.extension_target(ext)
            changed = await state.send_ext_request(ext, {"type": "SWITCH_CHAT_MODE", "target": target}, timeout_s=12, target=scope)
            if not changed.get("ok") or str(changed.get("chatMode") or "").lower() != target:
                data.update(ok=False, error="Fresh chat opened, but mode change was not confirmed.")
            else:
                session.new_chat_mode = target
                data["chatMode"] = changed["chatMode"]
        return data
    commands = {
        "model": ("SWITCH_MODEL" if target else "LIST_MODELS", 15),
        "think": ("SWITCH_THINKING", 15),
        "mode": ("SWITCH_CHAT_MODE", 12),
        "history": ("OPEN_CONVERSATION" if target else "LIST_CONVERSATIONS", 25),
    }
    if action not in commands:
        raise HTTPException(status_code=400, detail="Unsupported browser control action.")
    if action == "mode":
        if not target:
            return {"chatMode": ext.chat_mode, "defaultMode": state.config.get("gemini_mode") or "task"}
        if target not in {"chat", "task"}:
            raise HTTPException(status_code=400, detail="Mode must be 'chat' or 'task'.")
    command, timeout = commands[action]
    response = await state.send_ext_request(ext, {"type": command, "target": target}, timeout_s=timeout, target=scope)
    data = {key: response[key] for key in (
        "activeModel", "models", "thinkingLevel", "levels", "chatMode", "switched", "items", "item", "error",
    ) if key in response}
    data["ok"] = bool(response.get("ok", not response.get("error")))
    if action == "model" and target:
        data["ok"] = bool(response.get("switched"))
    if action == "mode" and data["ok"]:
        ext.chat_mode = str(response.get("chatMode") or target.title())
        state.config["gemini_mode"] = target
        await asyncio.to_thread(save_config, state.config)
    if action == "history" and target and data["ok"]:
        ext.url = str(response.get("url") or (response.get("item") or {}).get("url") or ext.url)
        data["resetHandoffCursor"] = True
    return data


@app.websocket("/ws/extension")
async def extension_websocket(ws: WebSocket) -> None:
    token = ws.query_params.get("token") or ""
    if not token or not secrets.compare_digest(token.encode(), state.token.encode()):
        await ws.close(code=4001, reason="Unauthorized")
        return

    profile_id = ws.query_params.get("profileId") or state.active_profile_id()
    state.next_conn_epoch += 1
    epoch = state.next_conn_epoch
    await ws.accept()
    conn = ExtensionConnection(
        ws=ws,
        conn_epoch=epoch,
        client_id="ext_" + uuid.uuid4().hex[:8],
        profile_id=profile_id,
    )
    state.extensions[conn.client_id] = conn
    logger.info("Extension connected: client_id=%s profile_id=%s", conn.client_id, conn.profile_id)
    await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})

    # Post-connect automation:
    # 1) Immediately switch to configured default mode (e.g. Task) on a fresh /app page
    # 2) Auto-sync official Gemini Web Usage limits shortly after connect
    async def _initial_post_connect_sync(c: ExtensionConnection) -> None:
        # Wait briefly for initial HELLO/editor_ready
        for _ in range(15):
            await asyncio.sleep(0.4)
            if c.client_id not in state.extensions:
                return
            if c.editor_ready or c.url:
                break

        if not c.hello_received:
            return
        async with state.browser.lease(background=True) as acquired:
            if acquired and c.client_id in state.extensions and not c.superseded:
                await reconcile_pending_rotation(c)
                desired_mode = state.session_for(c).new_chat_mode or str(state.config.get("gemini_mode") or "task").lower()
                if (
                    desired_mode in {"chat", "task"}
                    and c.chat_mode.lower() != desired_mode
                    and (not c.url or c.url.rstrip("/").endswith("/app"))
                ):
                    for _attempt in range(4):
                        if c.client_id not in state.extensions:
                            break
                        if c.chat_mode.lower() == desired_mode:
                            break
                        try:
                            logger.info("Auto-switching fresh Gemini Web tab to default mode=%s (attempt %d)", desired_mode, _attempt + 1)
                            resp = await state.send_ext_request(c, {"type": "SWITCH_CHAT_MODE", "target": desired_mode}, timeout_s=12.0)
                            if resp and resp.get("ok"):
                                c.chat_mode = str(resp.get("chatMode") or desired_mode.title())
                                await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                                break
                        except Exception as exc:
                            logger.debug("Initial auto mode switch attempt failed: %s", exc)
                        await asyncio.sleep(1.2)

        await asyncio.sleep(2.5)
        if c.client_id not in state.extensions:
            return
        if (state.config.get("usage") or {}).get("auto_sync_enabled") is False:
            return
        pid = c.profile_id or state.active_profile_id()
        if pid in state.official_usage:
            return
        await background_usage_sync(pid, c)

    asyncio.create_task(_initial_post_connect_sync(conn))

    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                continue

            if not isinstance(msg, dict) or conn.superseded:
                continue
            conn.last_seen = time.time()
            mtype = msg.get("type")
            if mtype != "PING":
                logger.info("WS <- ext (%s): type=%s req=%s turn=%s", conn.client_id, mtype, msg.get("requestId"), msg.get("turnId"))

            if mtype == "PING":
                await ws.send_text(json.dumps({"type": "PONG", "ts": time.time()}))
                continue

            if mtype == "HELLO":
                if msg.get("clientId"):
                    # Keep key stable in dict while updating metadata
                    conn.version = str(msg.get("version") or conn.version)
                    fingerprint = msg.get("buildFingerprint")
                    if isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint):
                        if fingerprint != conn.build_fingerprint:
                            logger.info("Gemini extension build profile=%s sha256=%s", conn.profile_id, fingerprint)
                        conn.build_fingerprint = fingerprint
                if msg.get("profileId") is not None and msg["profileId"] != conn.profile_id:
                    await ws.close(code=4001, reason="Profile identity mismatch")
                    return
                if msg.get("turnJournal") == 2:
                    conn.turn_journal = 2
                proof = msg.get("rotationProof")
                conn.rotation_proof = proof if isinstance(proof, str) and re.fullmatch(
                    r"gemini-web:(idle|waterline):[0-9a-f]{32}", proof) else ""
                former_identity = turn_identity(conn)
                tab = msg.get("tabId")
                doc = msg.get("docId")
                modern = type(tab) is int and tab >= 0 and isinstance(doc, str) and 0 < len(doc) <= 128
                if conn.doc_id and not modern:
                    continue
                tab_id = tab if type(tab) is int and tab >= 0 else None
                peers = [
                    peer for peer in state.extensions.values()
                    if peer is not conn and peer.hello_received and not peer.superseded
                    and tab_id is not None and (peer.profile_id, peer.tab_id) == (conn.profile_id, tab_id)
                ]
                tab_scope = (conn.profile_id, tab_id) if tab_id is not None else None
                latest_epoch = state.latest_tab_epoch.get(tab_scope, 0) if tab_scope else 0
                if latest_epoch > conn.conn_epoch or any(
                    peer.conn_epoch > conn.conn_epoch or (peer.doc_id and not modern) for peer in peers
                ):
                    conn.superseded = True
                    await ws.close(code=4009, reason="A newer Gemini browser connection owns this tab")
                    return
                if modern and tab_scope is not None:
                    state.latest_tab_epoch[tab_scope] = conn.conn_epoch
                conn.tab_id = tab_id
                conn.doc_id = doc if modern else ""
                changed = not conn.hello_received or former_identity != turn_identity(conn)
                navigation_reply = None
                request_id = msg.get("requestId")
                pending = state.pending_requests.get(request_id) if isinstance(request_id, str) else None
                url = str(msg.get("url") or "")
                if (pending and pending[0] is conn and modern and conn.hello_received
                        and former_identity[:2] == turn_identity(conn)[:2]
                        and msg.get("editorReady") is True):
                    if (pending[2] == "NEW_CHAT" and msg.get("newChatReady") is True
                            and msg.get("pageIdle") is True and msg.get("userTurns") == 0
                            and re.fullmatch(r"https://gemini\.google\.com/app/?(?:[?#].*)?", url)):
                        navigation_reply = {"type": "NEW_CHAT_DONE"}
                    item = msg.get("resumedItem")
                    if (pending[2] == "OPEN_CONVERSATION" and isinstance(item, dict)
                            and isinstance(item.get("title"), str)
                            and re.fullmatch(r"https://gemini\.google\.com/app/[A-Za-z0-9_-]+/?(?:[?#].*)?", url)
                            and str(item.get("url") or "").split("?")[0].split("#")[0].rstrip("/")
                            == url.split("?")[0].split("#")[0].rstrip("/")):
                        navigation_reply = {"type": "CONVERSATION_OPENED", "item": {"title": item["title"], "url": url}}
                if changed and modern:
                    if conn.hello_received:
                        state.disconnect_transport(conn, preserve_request_id=request_id if navigation_reply else "")
                    for peer in peers:
                        peer.superseded = True
                        state.disconnect_transport(peer)
                    for key in tuple(state.transport.uncertain):
                        if key[:2] == turn_identity(conn)[:2] and key[2] != conn.doc_id:
                            state.transport.uncertain.discard(key)
                conn.hello_received = True
                if modern and msg.get("pageIdle") is True:
                    state.transport.uncertain.discard(state.transport.idle_key(conn))
                if msg.get("url") is not None:
                    conn.url = str(msg.get("url") or "")
                if msg.get("activeModel") is not None:
                    conn.active_model = str(msg.get("activeModel") or "")
                if msg.get("thinkingLevel") is not None:
                    conn.thinking_level = str(msg.get("thinkingLevel") or "")
                if msg.get("chatMode"):
                    incoming_mode = str(msg.get("chatMode"))
                    # Never let a stale fallback "Chat" overwrite "Task" while inside a /app/<id> conversation
                    if not (
                        conn.chat_mode == "Task"
                        and incoming_mode == "Chat"
                        and conn.url
                        and not conn.url.rstrip("/").endswith("/app")
                    ):
                        conn.chat_mode = incoming_mode
                if isinstance(msg.get("availableModels"), list) and msg["availableModels"]:
                    conn.available_models = [str(x) for x in msg["availableModels"]]
                if isinstance(msg.get("availableThinkingLevels"), list):
                    conn.available_thinking_levels = [str(x) for x in msg["availableThinkingLevels"]]
                if isinstance(msg.get("aaStats"), dict):
                    conn.aa_stats = msg["aaStats"]
                native_id = role_rotation.current_conversation(conn)
                if (msg.get('userTurnCountMode') == 'distinct-owner-query-v2' and native_id
                        and msg.get('pageIdle') is True
                        and type(msg.get('userTurns')) is int and msg['userTurns'] >= 0):
                    conn.owner_turn_snapshot = (native_id, msg["userTurns"])
                conn.editor_ready = bool(msg.get("editorReady", conn.editor_ready))
                if not state.browser.busy():
                    state.observe_native_metrics(conn)
                    if state.get_active_extension() is conn:
                        apply_startup_turn_handoff(state, conn)
                if changed and modern:
                    await send_browser_frame(conn, {"type": "HELLO_ACK", "connEpoch": conn.conn_epoch})
                    for browser_turn in tuple(state.transport.turns.values()):
                        fetch = browser_turn.begin_replay(conn)
                        if fetch is not None:
                            await send_browser_frame(conn, fetch)
                if navigation_reply:
                    state.resolve_ext_request(conn, {**navigation_reply, "requestId": request_id,
                                                     "ok": True, "url": conn.url})
                elif msg.get("newChatReady") is not True and msg.get("resumedItem") is None:
                    state.resolve_ext_request(conn, msg)
                await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                continue

            if not conn.hello_received:
                continue

            if mtype == "OFFICIAL_USAGE":
                pid = conn.profile_id or state.active_profile_id()
                state.official_usage[pid] = msg
                state.resolve_ext_request(conn, msg)
                await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                continue

            if mtype == "QUOTA_NOTICE":
                pid = conn.profile_id or state.active_profile_id()
                state.quota_notices[pid] = {
                    "message": msg.get("message", ""),
                    "resetAt": msg.get("resetAt", ""),
                    "ts": datetime.now().isoformat(timespec="seconds"),
                }
                await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                continue

            if mtype in {"MODELS_LIST", "THINKING_RESULT", "CHAT_MODE_RESULT", "CONVERSATIONS_LIST", "CONVERSATION_OPENED", "STOP_TURN_RESULT", "DOM_INSPECT_RESULT", "NEW_CHAT_DONE", "UPLOAD_RESULT", "RELOAD_ACK", "COMMAND_ERROR"}:
                if mtype == "MODELS_LIST":
                    if msg.get("activeModel"):
                        conn.active_model = str(msg["activeModel"])
                    if isinstance(msg.get("models"), list) and msg["models"]:
                        conn.available_models = [str(x) for x in msg["models"]]
                elif mtype == "THINKING_RESULT":
                    conn.thinking_level = str(msg.get("thinkingLevel") or "")
                    if msg.get("activeModel"):
                        conn.active_model = str(msg["activeModel"])
                    if isinstance(msg.get("levels"), list):
                        conn.available_thinking_levels = [str(x) for x in msg["levels"]]
                elif mtype == "CHAT_MODE_RESULT" and msg.get("chatMode"):
                    conn.chat_mode = str(msg["chatMode"])
                if mtype == "STOP_TURN_RESULT" and conn.doc_id:
                    turn_id = msg.get("turnId")
                    stopped = state.transport.turns.get(turn_id) if isinstance(turn_id, str) else None
                    if stopped is None or not stopped.matches(conn, msg):
                        continue
                state.resolve_ext_request(conn, msg)
                await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
                continue

            turn_id = msg.get("turnId")
            if not isinstance(turn_id, str):
                continue
            if mtype in TERMINAL_EVENTS:
                ack = state.transport.repeat_ack(conn, msg)
                if ack is not None:
                    await send_browser_frame(conn, ack)
                    continue
            browser_turn = state.transport.turns.get(turn_id)
            try:
                if mtype in {"TURN_PREPARE", "TURN_CANCEL_INTENT"}:
                    await record_browser_submission(conn, msg, browser_turn)
                elif browser_turn is not None:
                    browser_turn.receive(conn, msg)
                elif mtype in TERMINAL_EVENTS:
                    await accept_late_browser_terminal(conn, msg)
            except (OSError, sqlite3.Error):
                logger.warning("Browser receipt persistence failed for %s; extension keeps the frame", turn_id)

    except WebSocketDisconnect:
        logger.info("Extension disconnected: client_id=%s", conn.client_id)
    except Exception as exc:
        logger.warning("Extension WS error (%s): %s", conn.client_id, exc)
    finally:
        state.extensions.pop(conn.client_id, None)
        state.disconnect_transport(conn)
        await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})


# --------------------------------------------------------------- Companion UI


@app.get("/")
async def companion_index() -> FileResponse:
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Companion UI not built yet.")
    return FileResponse(str(index_file))


@app.get("/media/{filename}")
async def serve_media(filename: str) -> FileResponse:
    target = state.media_store.resolve_safe_path(filename)
    if not target:
        raise HTTPException(status_code=404, detail="Media file not found.")
    return FileResponse(str(target))


@app.websocket("/ws/companion")
async def companion_websocket(ws: WebSocket) -> None:
    origin = ws.headers.get("origin")
    if origin and not _trusted_companion_origin(origin):
        await ws.close(code=1008)
        return
    await ws.accept()
    state.companions.append(ws)
    try:
        await ws.send_text(json.dumps({"type": "STATE", "state": state.snapshot()}, ensure_ascii=False))
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        if ws in state.companions:
            state.companions.remove(ws)


@app.get("/api/health")
async def api_health() -> JSONResponse:
    return JSONResponse(
        {
            "ok": True,
            "version": BRIDGE_VERSION,
            "min_extension_version": MIN_EXTENSION_VERSION,
            "extension_connected": state.get_active_extension() is not None,
            "active_profile": state.active_profile_id(),
            "uptime_s": int(time.time() - state.started_at),
        }
    )


@app.get("/api/update/check")
async def api_update_check(force: bool = False) -> JSONResponse:
    res = await asyncio.to_thread(
        check_for_updates,
        PROJECT_ROOT,
        current_version=BRIDGE_VERSION,
        config=state.config,
        force=force,
    )
    return JSONResponse(res.to_dict())


@asynccontextmanager
async def companion_browser():
    target = state.capture_target(state.active_profile_id())
    async with state.browser.lease():
        ext = state.resolve_target(target)
        if ext is None:
            code = 409 if target.client_id is not None else 503
            raise HTTPException(status_code=code, detail="Target Gemini conversation is unavailable.")
        yield ext, target


@app.post("/api/extension/reload")
async def api_reload_extension() -> JSONResponse:
    async with companion_browser() as (ext, scope):
        old_client_id = ext.client_id
        old_version = ext.version
        try:
            resp = await state.send_ext_request(ext, {"type": "RELOAD_EXTENSION"}, timeout_s=5.0, target=scope)
        except Exception as exc:
            return JSONResponse(
                {
                    "ok": False,
                    "reloaded": False,
                    "reconnected": False,
                    "old_version": old_version,
                    "new_version": "",
                    "error": f"扩展重载请求失败或超时: {exc}（可手动在 edge://extensions 点击刷新）",
                }
            )
        if not resp.get("ok"):
            return JSONResponse(
                {
                    "ok": False,
                    "reloaded": False,
                    "reconnected": False,
                    "old_version": old_version,
                    "new_version": "",
                    "error": str(resp.get("error") or "Extension rejected reload request."),
                }
            )

        deadline = time.monotonic() + 10.0
        reconnected = None
        while time.monotonic() < deadline:
            await asyncio.sleep(0.2)
            cur = state.get_active_extension()
            if cur is not None and cur.client_id != old_client_id and cur.version and cur.version != "unknown":
                reconnected = cur
                break

        if reconnected is not None:
            await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
            return JSONResponse(
                {
                    "ok": True,
                    "reloaded": True,
                    "reconnected": True,
                    "old_version": old_version,
                    "new_version": reconnected.version,
                    "extension_outdated": is_extension_outdated(reconnected.version, MIN_EXTENSION_VERSION),
                }
            )
        return JSONResponse(
            {
                "ok": True,
                "reloaded": True,
                "reconnected": False,
                "old_version": old_version,
                "new_version": "",
                "error": "已触发扩展重载，但 10 秒内尚未检测到重连；请稍等数秒或检查扩展页。",
            }
        )


@app.get("/api/state")
async def api_state() -> JSONResponse:
    return JSONResponse(state.snapshot())


@app.post("/api/config")
async def api_update_config(request: Request) -> JSONResponse:
    patch = await request.json()
    if not isinstance(patch, dict):
        raise HTTPException(status_code=400, detail="Expected JSON object.")

    for section in ("mcp_prefix", "media", "stream", "context_guard", "ui"):
        if section in patch and isinstance(patch[section], dict):
            cur = dict(state.config.get(section) or {})
            cur.update(patch[section])
            state.config[section] = cur
    if "gemini_mode" in patch and str(patch["gemini_mode"]).lower() in {"chat", "task", "keep"}:
        state.config["gemini_mode"] = str(patch["gemini_mode"]).lower()

    # Keep active profile's app_name/chip_query aligned if edited
    if "mcp_prefix" in patch:
        pid = state.active_profile_id()
        items = (state.config.get("profiles") or {}).get("items") or {}
        if pid in items and isinstance(items[pid], dict):
            if "app_name" in patch["mcp_prefix"]:
                items[pid]["mcp_app_name"] = patch["mcp_prefix"]["app_name"]
            if "chip_query" in patch["mcp_prefix"]:
                items[pid]["chip_query"] = patch["mcp_prefix"]["chip_query"]

    save_config(state.config)
    snap = state.snapshot()
    await state.broadcast_companion({"type": "STATE", "state": snap})
    return JSONResponse(snap)


@app.post("/api/profiles/add")
async def api_add_profile(request: Request) -> JSONResponse:
    body = await request.json()
    raw_id = str(body.get("id") or "").strip()
    label = str(body.get("label") or raw_id).strip()
    if not raw_id or not re.match(r"^[a-zA-Z0-9_-]{1,32}$", raw_id):
        raise HTTPException(status_code=400, detail="Profile ID must match ^[a-zA-Z0-9_-]{1,32}$.")

    profiles = state.config.setdefault("profiles", {"root_dir": str(PROFILES_DIR), "active": "default", "items": {}})
    items = profiles.setdefault("items", {})
    mcp = state.config.get("mcp_prefix") or {}
    items[raw_id] = {
        "label": label or raw_id,
        "mcp_app_name": str(body.get("mcp_app_name") or mcp.get("app_name") or "Local Shell Mcp"),
        "chip_query": str(body.get("chip_query") or mcp.get("chip_query") or "Local"),
    }
    (PROFILES_DIR / raw_id).mkdir(parents=True, exist_ok=True)
    save_config(state.config)
    snap = state.snapshot()
    await state.broadcast_companion({"type": "STATE", "state": snap})
    return JSONResponse(snap)


@app.post("/api/profiles/switch")
async def api_switch_profile(request: Request) -> JSONResponse:
    body = await request.json()
    profile_id = str(body.get("id") or "").strip()
    launch_browser = bool(body.get("launch", True))
    async with state.browser.lease():
        data = await switch_profile(profile_id, launch_browser)
        return JSONResponse({**data, "state": state.snapshot()})


async def switch_profile(profile_id: str, launch_browser: bool, *, persist=True) -> Dict[str, Any]:
    profiles = state.config.get("profiles") or {}
    items = profiles.get("items") or {}
    if profile_id not in items:
        raise HTTPException(status_code=404, detail=f"Unknown profile '{profile_id}'.")

    if persist:
        profiles["active"] = profile_id
        state.config["profiles"] = profiles
        (PROFILES_DIR / profile_id).mkdir(parents=True, exist_ok=True)
        save_config(state.config)

    launched = False
    if launch_browser and sys.platform == "darwin":
        switch_script = PROJECT_ROOT / "scripts" / "mac" / "switch-profile.sh"
        if switch_script.exists():
            try:
                subprocess.Popen(
                    [
                        "bash",
                        str(switch_script),
                        "--profile",
                        profile_id,
                        "--skip-config-write",
                    ],
                    cwd=str(PROJECT_ROOT),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                launched = True
            except Exception as exc:
                logger.warning("Failed to launch switch-profile.sh: %s", exc)
    else:
        switch_script = PROJECT_ROOT / "scripts" / "Switch-Profile.ps1"
        if launch_browser and switch_script.exists():
            try:
                subprocess.Popen(
                    [
                        "powershell",
                        "-NoProfile",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-File",
                        str(switch_script),
                        "-Profile",
                        profile_id,
                        "-SkipConfigWrite",
                    ],
                    cwd=str(PROJECT_ROOT),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                launched = True
            except Exception as exc:
                logger.warning("Failed to launch Switch-Profile.ps1: %s", exc)

    if persist:
        await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
    return {"ok": True, "launched": launched}


@app.post("/api/models/list")
async def api_list_models() -> JSONResponse:
    async with companion_browser() as (ext, scope):
        resp = await state.send_ext_request(ext, {"type": "LIST_MODELS"}, timeout_s=15.0, target=scope)
        return JSONResponse({"ok": True, "result": resp, "state": state.snapshot()})


@app.post("/api/models/switch")
async def api_switch_model(request: Request) -> JSONResponse:
    async with companion_browser() as (ext, scope):
        body = await request.json()
        target = str(body.get("target") or "").strip()
        if not target:
            raise HTTPException(status_code=400, detail="Missing target model name.")
        resp = await state.send_ext_request(ext, {"type": "SWITCH_MODEL", "target": target}, timeout_s=15.0, target=scope)
        return JSONResponse({"ok": bool(resp.get("switched")), "result": resp, "state": state.snapshot()})


@app.post("/api/thinking/switch")
async def api_switch_thinking(request: Request) -> JSONResponse:
    async with companion_browser() as (ext, scope):
        body = await request.json() if request.headers.get("content-length") else {}
        target = str(body.get("target") or "").strip()
        resp = await state.send_ext_request(ext, {"type": "SWITCH_THINKING", "target": target}, timeout_s=15.0, target=scope)
        return JSONResponse({"ok": bool(resp.get("ok")), "result": resp, "state": state.snapshot()})


@app.post("/api/mode/switch")
async def api_switch_chat_mode(request: Request) -> JSONResponse:
    async with companion_browser() as (ext, scope):
        body = await request.json()
        target = str(body.get("target") or "").strip().lower()
        if target not in {"chat", "task"}:
            raise HTTPException(status_code=400, detail="Mode must be 'chat' or 'task'.")
        resp = await state.send_ext_request(ext, {"type": "SWITCH_CHAT_MODE", "target": target}, timeout_s=12.0, target=scope)
        if resp.get("ok"):
            ext.chat_mode = str(resp.get("chatMode") or target.title())
            state.config["gemini_mode"] = target
            save_config(state.config)
            await state.broadcast_companion({"type": "STATE", "state": state.snapshot()})
        return JSONResponse({"ok": bool(resp.get("ok")), "result": resp, "state": state.snapshot()})


def unfreeze_browser_window(profile_id: str) -> int:
    """Return the number of dedicated browser frames restored without a focus change."""
    if sys.platform != "win32" or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", profile_id):
        return 0

    try:
        from bridge.windows_browser import WindowsChrome
        chrome = WindowsChrome()
        frames = chrome.minimized_frames()
        if not frames:
            return 0
        configured = (state.config.get("profiles") or {})
        if profile_id not in (configured.get("items") or {}):
            return 0
        root = str(configured.get("root_dir") or "").strip()
        profile_dir = ((Path(root) if root else PROFILES_DIR) / profile_id).resolve()
        pids = chrome.profile_pids(str(profile_dir), set(frames.values()))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        logger.warning("[window_unfreeze] profile=%s window discovery failed: %s", profile_id, type(exc).__name__)
        return 0

    restored = 0
    for hwnd, pid in frames.items():
        if pid not in pids or chrome.owner_pid(hwnd) != pid or not chrome.user.IsIconic(hwnd):
            continue
        foreground = chrome.user.GetForegroundWindow()
        if foreground == hwnd:
            continue
        try:
            chrome.restore_offscreen(hwnd)
        except OSError as exc:
            logger.warning("[window_unfreeze] profile=%s hwnd=%s restore failed: %s", profile_id, hwnd, exc)
            continue
        if chrome.user.GetForegroundWindow() != foreground:
            logger.warning("[window_unfreeze] profile=%s hwnd=%s action=foreground_changed", profile_id, hwnd)
            continue
        logger.info("[window_unfreeze] profile=%s hwnd=%s action=offscreen_show_noactivate", profile_id, hwnd)
        restored += 1
    return restored


def _find_macos_browser_pids(profile_dir: str) -> List[int]:
    """Find main browser PIDs strictly matching --user-data-dir=<profile_dir> without --type=."""
    from bridge.mac_proc import find_browser_pids_from_ps

    try:
        proc = subprocess.run(
            ["ps", "-ax", "-o", "pid=,command="],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception as exc:
        logger.warning("Failed to list processes on macOS: %s", exc)
        return []

    return find_browser_pids_from_ps(proc.stdout or "", profile_dir=Path(profile_dir))


def _control_macos_browser_visibility(profile_dir: str, action: str) -> Dict[str, Any]:
    """Hide/show/toggle dedicated Gemini browser windows on macOS via AppleScript (System Events)."""
    pids = _find_macos_browser_pids(profile_dir)
    if not pids:
        return {
            "ok": False,
            "windows": 0,
            "hidden": False,
            "error": "未找到当前账号对应的专用 Gemini 浏览器进程。(No matching Gemini browser process found.)",
        }

    pid_list_as = ", ".join(str(p) for p in pids)
    applescript = f"""
set targetPids to {{{pid_list_as}}}
set act to "{action}"
set matchedProcs to 0
set winCount to 0
set hiddenNow to false
tell application "System Events"
    set matchingProcesses to {{}}
    repeat with pidRef in targetPids
        set targetPid to contents of pidRef
        set matchingProcesses to matchingProcesses & (every application process whose unix id is targetPid)
    end repeat
    repeat with p in matchingProcesses
        set matchedProcs to matchedProcs + 1
        set isVis to visible of p
        if act is "hide" or (act is "toggle" and isVis is true) then
            set winCount to winCount + (count of windows of p)
            set visible of p to false
            set hiddenNow to true
        else
            set visible of p to true
            set frontmost of p to true
            set winCount to winCount + (count of windows of p)
            try
                repeat with w in windows of p
                    set pos to position of w
                    if (item 1 of pos) < -500 or (item 2 of pos) < -500 then
                        set position of w to {{120, 60}}
                    end if
                end repeat
            end try
            set hiddenNow to false
        end if
    end repeat
end tell
return "PROCS=" & matchedProcs & ";COUNT=" & winCount & ";HIDDEN=" & hiddenNow
"""
    try:
        proc = subprocess.run(
            ["osascript", "-e", applescript],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception as exc:
        return {"ok": False, "windows": 0, "hidden": False, "error": str(exc)}

    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0:
        low_err = stderr.lower()
        if any(
            tok in low_err
            for tok in ("-1719", "-25211", "not allowed assistive access", "assistive", "1002")
        ):
            return {
                "ok": False,
                "windows": 0,
                "hidden": False,
                "error": (
                    "macOS 辅助功能权限未授权：请在「系统设置 -> 隐私与安全性 -> 辅助功能」"
                    "中勾选当前终端（Terminal / iTerm2）或 Python 后重试。"
                    " (macOS Accessibility permission required in System Settings -> Privacy & Security -> Accessibility.)"
                ),
            }
        if any(tok in low_err for tok in ("-1743", "not authorized to send apple events", "not permitted")):
            return {
                "ok": False,
                "windows": 0,
                "hidden": False,
                "error": (
                    "macOS 自动化权限未授权：请在「系统设置 -> 隐私与安全性 -> 自动化」"
                    "中允许当前终端（Terminal / iTerm2）或 Python 控制 System Events 后重试。"
                    " (macOS Automation permission required for System Events in System Settings -> Privacy & Security -> Automation.)"
                ),
            }
        return {
            "ok": False,
            "windows": 0,
            "hidden": False,
            "error": stderr or f"osascript exited with code {proc.returncode}",
        }

    out = (proc.stdout or "").strip()
    m_procs = re.search(r"PROCS=(\d+)", out)
    m_cnt = re.search(r"COUNT=(\d+)", out)
    m_hid = re.search(r"HIDDEN=(true|false)", out, re.IGNORECASE)
    procs = int(m_procs.group(1)) if m_procs else (int(m_cnt.group(1)) if m_cnt else 0)
    win_count = int(m_cnt.group(1)) if m_cnt else 0
    hidden = (m_hid.group(1).lower() == "true") if m_hid else False

    if procs == 0:
        return {
            "ok": False,
            "windows": 0,
            "hidden": False,
            "error": "未在 System Events 中找到对应的专用浏览器图形进程。(No controllable GUI browser process found.)",
        }
    if win_count == 0:
        return {
            "ok": False,
            "windows": 0,
            "hidden": hidden,
            "error": "专用浏览器进程正在运行，但当前没有可控制的可见窗口（可能仍在启动中或已关闭全部窗口）。(Browser process is running, but no controllable window was found.)",
        }
    return {
        "ok": True,
        "windows": win_count,
        "hidden": hidden,
        "error": "",
    }


@app.post("/api/browser/visibility")
async def api_browser_visibility(request: Request) -> JSONResponse:
    """Hide or show the dedicated Gemini Engine browser window (Win32 on Windows, AppleScript on macOS)."""
    body = await request.json() if request.headers.get("content-length") else {}
    action = str(body.get("action") or "toggle").lower()
    if action not in {"hide", "show", "toggle"}:
        raise HTTPException(status_code=400, detail="action must be hide, show, or toggle")

    profile_id = state.active_profile_id()
    configured_root = str((state.config.get("profiles") or {}).get("root_dir") or "").strip()
    profiles_base = Path(configured_root) if configured_root else PROFILES_DIR
    profile_dir = str((profiles_base / profile_id).resolve())

    async with state.browser.lease():
        return JSONResponse(await asyncio.to_thread(control_browser_visibility, profile_dir, action))


def control_browser_visibility(profile_dir: str, action: str) -> Dict[str, Any]:
    if sys.platform == "darwin":
        return _control_macos_browser_visibility(profile_dir, action)

    if os.name != "nt":
        return {"ok": False, "windows": 0, "hidden": False, "error": "Window visibility control is supported on Windows and macOS only."}

    # Find top-level windows belonging to msedge/chrome processes launched with this profile dir
    ps_code = f"""
$ErrorActionPreference = 'SilentlyContinue'
Add-Type @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
public class WinVis {{
    public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
    [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll", EntryPoint="GetWindowLongPtr")] public static extern IntPtr GetWindowLongPtr64(IntPtr hWnd, int nIndex);
    [DllImport("user32.dll", EntryPoint="SetWindowLongPtr")] public static extern IntPtr SetWindowLongPtr64(IntPtr hWnd, int nIndex, IntPtr dwNewLong);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowTextLength(IntPtr hWnd);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr hWnd, StringBuilder lpClassName, int nMaxCount);
    [DllImport("user32.dll")] public static extern IntPtr GetWindow(IntPtr hWnd, uint uCmd);
    public struct RECT {{ public int Left; public int Top; public int Right; public int Bottom; }}
    public static void SetTaskbarVisible(IntPtr hWnd, bool showOnTaskbar) {{
        const int GWL_EXSTYLE = -20;
        const long WS_EX_TOOLWINDOW = 0x00000080L;
        const long WS_EX_APPWINDOW = 0x00040000L;
        long ex = GetWindowLongPtr64(hWnd, GWL_EXSTYLE).ToInt64();
        if (showOnTaskbar) {{
            ex = (ex & ~WS_EX_TOOLWINDOW) | WS_EX_APPWINDOW;
        }} else {{
            ex = (ex & ~WS_EX_APPWINDOW) | WS_EX_TOOLWINDOW;
        }}
        ShowWindow(hWnd, 0);
        SetWindowLongPtr64(hWnd, GWL_EXSTYLE, new IntPtr(ex));
        ShowWindow(hWnd, showOnTaskbar ? 9 : 4);
    }}
    public static List<IntPtr> FindForPids(HashSet<uint> pids) {{
        var res = new List<IntPtr>();
        EnumWindows((hWnd, lp) => {{
            uint pid;
            GetWindowThreadProcessId(hWnd, out pid);
            if (pids.Contains(pid) && GetWindow(hWnd, 4) == IntPtr.Zero && GetWindowTextLength(hWnd) > 0) {{
                var cls = new StringBuilder(128);
                GetClassName(hWnd, cls, cls.Capacity);
                if (!string.Equals(cls.ToString(), "Chrome_WidgetWin_1", StringComparison.Ordinal)) {{
                    return true;
                }}
                // Require standard top-level frame style (WS_CAPTION) to exclude borderless IME/helper overlays
                const int GWL_STYLE = -16;
                const long WS_CAPTION = 0x00C00000L;
                if ((GetWindowLongPtr64(hWnd, GWL_STYLE).ToInt64() & WS_CAPTION) != WS_CAPTION) {{
                    return true;
                }}
                var title = new StringBuilder(256);
                GetWindowText(hWnd, title, title.Capacity);
                var titleStr = title.ToString();
                if (titleStr.IndexOf("UIProxy", StringComparison.OrdinalIgnoreCase) >= 0 ||
                    titleStr.IndexOf("Default IME", StringComparison.OrdinalIgnoreCase) >= 0 ||
                    titleStr.IndexOf("MSCTFIME", StringComparison.OrdinalIgnoreCase) >= 0) {{
                    return true;
                }}
                res.Add(hWnd);
            }}
            return true;
        }}, IntPtr.Zero);
        return res;
    }}
}}
"@
$target = '{profile_dir.replace("'", "''")}'
$targetRe = [regex]::Escape($target) + '(?=["\\s]|$)'
$pids = New-Object 'System.Collections.Generic.HashSet[uint32]'
Get-CimInstance Win32_Process -Filter "Name='msedge.exe' OR Name='chrome.exe'" | Where-Object {{
    $_.CommandLine -and ($_.CommandLine -imatch $targetRe) -and $_.CommandLine -notlike '*--type=*'
}} | ForEach-Object {{ [void]$pids.Add([uint32]$_.ProcessId) }}
$wins = [WinVis]::FindForPids($pids)
$act = '{action}'
$shouldHide = ($act -eq 'hide')
if ($act -eq 'toggle') {{
    $anyOnScreen = $false
    foreach ($h in $wins) {{
        $r = New-Object WinVis+RECT
        [void][WinVis]::GetWindowRect($h, [ref]$r)
        # Only treat as off-screen when BOTH X and Y are pushed far negative (safe with left-side secondary monitors)
        $isOffScreen = ($r.Left -lt -2000) -and ($r.Top -lt -2000)
        if ((-not $isOffScreen) -and [WinVis]::IsWindowVisible($h)) {{
            $anyOnScreen = $true
            break
        }}
    }}
    $shouldHide = $anyOnScreen
}}
$hiddenNow = $false
foreach ($h in $wins) {{
    if ($shouldHide) {{
        # Hide completely from desktop AND Windows Taskbar (WS_EX_TOOLWINDOW) while keeping non-minimized/visible off-screen
        # so Chromium stays 100% unthrottled in the background!
        [WinVis]::SetTaskbarVisible($h, $false)
        [void][WinVis]::SetWindowPos($h, [IntPtr]::Zero, -2400, -2400, 1280, 900, 0x0014)
        $hiddenNow = $true
    }} else {{
        [WinVis]::SetTaskbarVisible($h, $true)
        [void][WinVis]::SetWindowPos($h, [IntPtr]::Zero, 120, 60, 1280, 900, 0x0040)
        [void][WinVis]::SetForegroundWindow($h)
        $hiddenNow = $false
    }}
}}
Write-Output ("COUNT=" + $wins.Count + ";HIDDEN=" + $hiddenNow)
"""
    try:
        # Use UTF-16LE Base64 -EncodedCommand so Chinese paths (e.g. 网页端) are 100% encoding-safe on Windows
        encoded = base64.b64encode(ps_code.encode("utf-16-le")).decode("ascii")
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = (proc.stdout or "").strip()
        m_cnt = re.search(r"COUNT=(\d+)", out)
        m_hid = re.search(r"HIDDEN=(True|False)", out, re.IGNORECASE)
        count = int(m_cnt.group(1)) if m_cnt else 0
        hidden = (m_hid.group(1).lower() == "true") if m_hid else False
        return {"ok": count > 0, "windows": count, "hidden": hidden, "error": "" if count > 0 else "No matching Gemini browser window found."}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


@app.post("/api/turn/stop")
async def api_stop_turn() -> JSONResponse:
    ext = state.get_active_extension()
    selected = next((turn for turn in state.transport.turns.values() if turn.connection is ext), None)
    if selected is None:
        return JSONResponse({"ok": False, "clicked_stop": False, "idle": False})
    result = await abort_browser_turn(selected, allow_legacy=True)
    return JSONResponse({"ok": result["status"] != "unsupported",
                         "clicked_stop": result.get("clickedStop", False), "idle": result.get("idle", False)})


@app.post("/api/debug/dom")
async def api_debug_dom(request: Request) -> JSONResponse:
    async with companion_browser() as (ext, scope):
        body = await request.json() if request.headers.get("content-length") else {}
        resp = await state.send_ext_request(ext, {"type": "INSPECT_DOM", "action": body.get("action", "summary")}, timeout_s=15.0, target=scope)
        return JSONResponse(resp)


@app.post("/api/usage/refresh")
async def api_refresh_usage() -> JSONResponse:
    async with companion_browser() as (ext, scope):
        resp = await state.send_ext_request(ext, {"type": "FETCH_OFFICIAL_USAGE"}, timeout_s=35.0, target=scope)
        return JSONResponse({"ok": True, "official_usage": resp, "state": state.snapshot()})


@app.post("/api/session/new")
async def api_new_chat() -> JSONResponse:
    async with companion_browser() as (ext, scope):
        previous = state.session_for(ext)
        resp = await state.send_ext_request(ext, {"type": "NEW_CHAT"}, timeout_s=20.0, target=scope)
        if resp.get("ok"):
            await state.retire_rotation_handoff(ext.profile_id, previous)
            state.mark_native_fresh(ext, resp)
        snap = state.snapshot()
    await state.broadcast_companion({"type": "STATE", "state": snap})
    return JSONResponse({"ok": bool(resp.get("ok")), "state": snap})


@app.post("/api/session/handoff")
async def api_handoff() -> JSONResponse:
    async with companion_browser() as (ext, scope):
        ok, summary_or_err, handoff_path = await perform_handoff(ext, state.observe_native_metrics(ext), scope)
    return JSONResponse({
        "ok": ok,
        "summary": summary_or_err if ok else "",
        "error": "" if ok else summary_or_err,
        "handoff_path": handoff_path,
        "state": state.snapshot(),
    })


@app.get("/api/media")
async def api_list_media() -> JSONResponse:
    return JSONResponse({"items": state.media_store.list_media()})


@app.post("/api/media/upload")
async def api_upload_media(
    file: UploadFile = File(...),
    inject: bool = Form(True),
) -> JSONResponse:
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Empty upload.")
    mime = file.content_type or "image/png"
    rec = state.media_store.save_bytes(raw, mime_type=mime, source="upload", alt=file.filename or "upload")
    await state.broadcast_companion({"type": "MEDIA_ADDED", "item": rec})

    injected = False
    inject_error = ""
    if inject:
        try:
            async with companion_browser() as (ext, scope):
                resp = await state.send_ext_request(
                    ext,
                    {
                        "type": "UPLOAD_ONLY",
                        "images": [
                            {
                                "mimeType": mime,
                                "dataBase64": base64.b64encode(raw).decode("ascii"),
                                "filename": rec["filename"],
                            }
                        ],
                    },
                    timeout_s=25.0,
                    target=scope,
                )
                injected = bool(resp.get("ok"))
                inject_error = str(resp.get("error") or "")
        except HTTPException as exc:
            inject_error = str(exc.detail)
        except Exception as exc:
            inject_error = str(exc)

    path_str = rec["path"]
    directive = f'@img:"{path_str}"' if " " in path_str else f"@img:{path_str}"
    return JSONResponse(
        {
            "ok": True,
            "item": rec,
            "injected": injected,
            "inject_error": inject_error,
            "img_directive": directive,
        }
    )


def open_local_path(path: Path) -> Tuple[bool, str]:
    """Cross-platform helper to open a local file with the OS default application."""
    try:
        if sys.platform == "darwin":
            subprocess.Popen(
                ["open", str(path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True, ""
        if os.name == "nt" or hasattr(os, "startfile"):
            os.startfile(str(path))  # type: ignore[attr-defined]
            return True, ""
        if sys.platform.startswith("linux"):
            subprocess.Popen(
                ["xdg-open", str(path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True, ""
        return False, f"Unsupported platform for opening local files: {sys.platform}"
    except Exception as exc:
        return False, str(exc)


@app.post("/api/media/open")
async def api_open_media(request: Request) -> JSONResponse:
    body = await request.json()
    filename = str(body.get("filename") or "")
    target = state.media_store.resolve_safe_path(filename)
    if not target:
        raise HTTPException(status_code=404, detail="Media file not found.")
    ok, err = open_local_path(target)
    if ok:
        return JSONResponse({"ok": True})
    return JSONResponse({"ok": False, "error": err or "Failed to open media file"})


if __name__ == "__main__":
    import uvicorn

    cfg = load_config()
    host = "127.0.0.1"
    port = int(cfg.get("port") or 18765)
    pid_path = LOGS_DIR / "bridge.pid"
    if sys.platform == "win32":
        from ctypes import POINTER, byref, windll
        from ctypes.wintypes import BOOL, FILETIME, HANDLE

        created, exited, kernel, user = FILETIME(), FILETIME(), FILETIME(), FILETIME()
        api = windll.kernel32
        api.GetCurrentProcess.restype = HANDLE
        api.GetProcessTimes.argtypes = [HANDLE, *([POINTER(FILETIME)] * 4)]
        api.GetProcessTimes.restype = BOOL
        if api.GetProcessTimes(api.GetCurrentProcess(), byref(created), byref(exited), byref(kernel), byref(user)):
            pid_path.with_name("bridge.process.json").write_text(json.dumps({
                "pid": os.getpid(),
                "created_filetime": (created.dwHighDateTime << 32) | created.dwLowDateTime,
            }), encoding="utf-8")
    pid_path.write_text(str(os.getpid()), encoding="utf-8")
    # Disable Uvicorn access_log so WebSocket URLs containing ?token=... are never logged.
    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False)
