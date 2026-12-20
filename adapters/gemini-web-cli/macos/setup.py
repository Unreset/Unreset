"""Register a locally managed Gemini Web CLI profile."""
from hashlib import sha256
import json
from pathlib import Path
import secrets
import socket
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gemini-app"))
from setup import launch_command, read, save, write


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def install(root, host, role, python, *, options=None):
    root, host = root.resolve(), host.resolve()
    adapter = root / "adapters/gemini-web-cli"
    core = root / "core"
    marker = host / "gemini-web-cli-binding.json"
    binding = {"schema": 1, "root": str(root), "role": role}
    previous = read(marker)
    if previous is not None and previous != binding:
        raise ValueError("This Gemini Web CLI profile belongs to another installation or role.")
    if previous is None and host.is_dir() and any(host.iterdir()):
        raise ValueError("Choose an empty Gemini Web CLI profile directory.")
    save(marker, binding)
    from webdeps import activate
    activate(host)
    # Check both CLI and server imports before claiming the profile is ready.
    import fastapi, httpx, multipart, prompt_toolkit, rich, uvicorn, websockets
    config_file = host / "config.json"
    existing = read(config_file, {})
    port = existing.get("port") or free_port()
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("Invalid Gemini Web CLI port.")
    profile = read(core / "config/roles.json")[role]
    policy = read(core / "config/policy.json")
    language = policy.get("language", "zh")
    memory = existing.setdefault("role_memory", {})
    for key, option, default in (("waterline", "watermark", True), ("idle", "idle", False),
                                 ("receipt", "receipt", "summary")):
        memory.setdefault(key, default)
        if options and option in options:
            memory[key] = options[option]
    if any(type(memory[key]) is not bool for key in ("waterline", "idle")):
        raise ValueError("Use true/false for the trigger options.")
    if memory["receipt"] not in ("summary", "detailed"):
        raise ValueError("Use summary or detailed for the review receipt.")
    event_dir = core / "state/runtime-alerts"
    secrets_file = host / "secrets.json"
    if not secrets_file.exists():
        save(secrets_file, {"bridge_token": "gwb_" + secrets.token_urlsafe(32)})
    token = read(secrets_file)["bridge_token"]
    prefix = existing.setdefault("mcp_prefix", {})
    app = prefix.setdefault("app_name", "Local Shell Mcp")
    query = prefix.setdefault("chip_query", "Local")
    prefix.setdefault("mode", "always")
    prefix.setdefault("trigger_chip", True)
    profiles = existing.setdefault("profiles", {})
    profiles.setdefault("active", "default")
    profiles.setdefault("root_dir", str(host / "profiles"))
    profiles.setdefault("items", {"default": {"label": "Gemini", "mcp_app_name": app, "chip_query": query}})
    existing.update(host="127.0.0.1", port=port)
    existing.setdefault("check_updates", False)
    existing.setdefault("ui", {})["language"] = language
    existing.setdefault("gemini_mode", "chat")
    existing.setdefault("usage", {}).setdefault("auto_sync_enabled", False)
    existing.setdefault("context_guard", {}).setdefault("auto_handoff", False)
    memory.setdefault("profile", "default")
    memory.update(enabled=True, native_review=True, core_root=str(core), core_python=str(python),
                  role=role, bank=profile["bank_id"], runtime_event_dir=str(event_dir),
                  runtime_binding="web_" + sha256(token.encode()).hexdigest()[:16], language=language)
    save(config_file, existing)
    extension = host / "extension"
    for src in (adapter / "extension").rglob("*"):
        if src.is_file():
            write(extension / src.relative_to(adapter / "extension"), src.read_bytes())
    manifest = read(extension / "manifest.json")
    local = f"http://127.0.0.1:{port}"
    manifest["host_permissions"] = [item for item in manifest["host_permissions"] if not item.startswith("http://127.0.0.1:")]
    manifest["host_permissions"].append(local + "/*")
    save(extension / "manifest.json", manifest)
    bootstrap = dict(wsUrl=f"ws://127.0.0.1:{port}/ws/extension", httpUrl=local, token=token, profileId="default")
    write(extension / "src/shared/bridge-bootstrap.js",
          ("globalThis.GEMINI_BRIDGE_BOOTSTRAP = " + json.dumps(bootstrap) + ";\n").encode())
    write(host / "guide.md", (adapter / ("guide.en.md" if language == "en" else "guide.md")).read_bytes())
    for action, label in (("browser", "Open-Browser"), ("chat", "Gemini-Web-CLI"), ("status", "Status"), ("stop", "Stop")):
        write(host / (label + ".command"), launch_command(python, adapter / "launch.py", host, action))

        (host / (label + ".command")).chmod(0o700)
