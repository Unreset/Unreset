"""Merge the existing Codex MCP server, native hooks and guidance into CODEX_HOME."""
import base64
from hashlib import sha256
import json
import os
import sys
from pathlib import Path
import re
import time
from uuid import uuid4

import tomlkit


PROMPTS = json.loads(Path(__file__).with_name("prompts.json").read_bytes())

def write(path, text):
    data = text.encode("utf-8")
    if path.is_file() and path.read_bytes() == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    temporary.write_bytes(data)
    temporary.replace(path)


def read(path):
    return path.read_text(encoding="utf-8-sig") if path.is_file() else ""


def json_text(data):
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def windows_command(argv):
    # Direct executable tokens avoid an extra PowerShell process on ordinary
    # paths. Complex paths retain the proven encoded literal launcher.
    if all(re.fullmatch(r"[\w.:/\\-]+", str(arg)) for arg in argv):
        return " ".join(map(str, argv))
    # Codex versions have used both cmd.exe and PowerShell for command hooks.
    # Send the same literal arguments through both, including paths with spaces.
    parts = ["'" + str(arg).replace("'", "''") + "'" for arg in argv]
    script = "& " + " ".join(parts) + "\nexit $LASTEXITCODE"
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    return "powershell.exe -NoLogo -NoProfile -NonInteractive -EncodedCommand " + encoded


def previous_hook(command, action, current):
    if command == current:
        return True
    if not isinstance(command, str):
        return False
    prefix = " -EncodedCommand "
    if prefix in command:
        try:
            command = base64.b64decode(command.split(prefix, 1)[1], validate=True).decode("utf-16le")
        except (ValueError, UnicodeError):
            return False
    command = command.replace("\\", "/").casefold()
    legacy = "/codex-memory-control/" + ("hook.py" if action == "opening" else "entry.py")
    return (action != "settle" and legacy in command) or (
        "/adapters/codex/launcher.py" in command and command.rstrip().endswith(
            f"'{action}'\nexit $lastexitcode") or
        "/adapters/codex/launcher.py" in command and command.rstrip().endswith(" "+action))


def merge_hooks(source, argv, *, watermark=False):
    config = json.loads(source) if source.strip() else {}
    events = config.setdefault("hooks", {})
    for event, action, timeout in (("SessionStart", "opening", 15), ("SessionStart", "settle", 12),
                                   ("UserPromptSubmit", "opening", 30),
                                   ("Stop", "stop", 210), ("Stop", "settle", 20),
                                   ("Interrupt", "settle", 3), ("SessionEnd", "settle", 3),
                                   ("PreCompact", "stop", 30)):
        command = windows_command([*argv, action])
        groups = events.setdefault(event, [])
        matches = [hook for group in groups for hook in group["hooks"]
                   if hook.get("type") == "command" and
                   any(previous_hook(hook.get(key), action, command)
                       for key in ("command", "commandWindows", "command_windows"))]
        if event == "PreCompact" and not watermark:
            for group in groups:
                group["hooks"] = [hook for hook in group["hooks"] if not any(hook is match for match in matches)]
            groups[:] = [group for group in groups if group["hooks"]]
            if not groups:
                events.pop(event, None)
            continue
        if len(matches) > 1:
            raise ValueError(f"Multiple existing Codex Memory Control hooks for {event}")
        settings = {"command": command, "timeout": timeout}
        if event in ("SessionStart", "Stop") and action == "settle":
            settings["async"] = True
        if matches:
            target = matches[0]
            for key in ("commandWindows", "command_windows"):
                if key in target:
                    target[key] = command
            target.update(settings)
        else:
            groups.append({"hooks": [{"type": "command", **settings}]})
    return json_text(config)


def merge_guidance(source, instruction, policy, role, settings):
    begin = "<!-- BEGIN MEMORY CORE DESKTOP -->"
    end = "<!-- END MEMORY CORE DESKTOP -->"
    # policy remains part of the signature used to recognize generated guidance on upgrades.
    block = PROMPTS["host_guidance"].format(begin, role, instruction.name, instruction.as_posix(), policy.as_posix(), end)
    if begin in source or end in source:
        pattern = re.compile(re.escape(begin) + ".*?" + re.escape(end), re.S)
        if source.count(begin) != 1 or source.count(end) != 1 or not pattern.search(source):
            raise ValueError("Incomplete Memory Core guidance block in AGENTS.md")
        original = pattern.search(source).group()
        canonical = original
        for old, new in ((begin, "{0}"), (end, "{5}"), (f"`{role}`", "`{1}`"),
                         (instruction.as_posix(), "{3}"), (policy.as_posix(), "{4}"), (instruction.name, "{2}")):
            canonical = canonical.replace(old, new)
        if (original != block and sha256(original.encode()).hexdigest() != settings.get("guidance_sha256")
                and sha256(canonical.encode()).hexdigest() != "cb53a1f2531ed89caadc1e09eb5198b1dabb1ff967a8a6f8a1d8da93b45ad239"):
            return source
        settings["guidance_sha256"] = sha256(block.encode()).hexdigest()
        return pattern.sub(lambda _: block, source)
    settings["guidance_sha256"] = sha256(block.encode()).hexdigest()
    return source + ("\n" if source.endswith("\n") else "\n\n" if source else "") + block + "\n"


def install(root: Path, host: Path, role: str, python: Path, *, options=None):
    root, host, python = root.resolve(), host.resolve(), python.absolute()
    adapter = root / "adapters/codex"
    sys.path.insert(0, str(root / "core/src"))
    from memory_core.host_switch import settings_path
    settings = settings_path(root / "core", "codex", host, role)
    options = dict(options or {})
    switch_from = options.pop("_switch_from", None)
    cutoff = options.pop("_role_switch_at", None)
    previous = read(settings)
    profile_settings = (json.loads(previous) if previous else
                        {"role": role, "codex": str(host), "installed": int(time.time()),
                         "desktop_review21": True, "desktop_receipt": True})
    if profile_settings["role"] != role or Path(profile_settings["codex"]) != host:
        raise ValueError("This Codex profile is already bound to a different role or host")

    if switch_from is not None:
        former = json.loads(settings_path(root / "core", "codex", host, switch_from).read_bytes())
        if former.get("role") != switch_from:
            raise ValueError("Previous role binding changed")
        if former.get("guidance_sha256"):
            profile_settings["guidance_sha256"] = former["guidance_sha256"]
        profile_settings["role_switch_at"] = cutoff
    profile_settings.update(options or {})
    config = host / "config.toml"
    document = tomlkit.parse(read(config))
    servers = document.setdefault("mcp_servers", tomlkit.table())
    server_ids = [name for name in ("codex-memory-control", "codex_memory_control") if name in servers]
    if len(server_ids) > 1:
        raise ValueError("Multiple existing Codex Memory Control MCP registrations")
    server = servers.setdefault(server_ids[0] if server_ids else "codex-memory-control", tomlkit.table())
    if "url" in server:
        raise ValueError("Codex Memory Control MCP name is already used by an HTTP server")
    argv = [str(python), "-X", "utf8", "-B", str(adapter / "launcher.py"), str(settings)]
    server.update(command=argv[0], args=[*argv[1:], "mcp"])
    server.setdefault("enabled", True)
    server.setdefault("tool_timeout_sec", 210)
    server.setdefault("omit_tools_from", ["code_mode", "deferred"])

    hooks = host / "hooks.json"
    hooks_text = merge_hooks(read(hooks), argv, watermark=profile_settings.get("watermark") is True)
    agent = host / "AGENTS.md"
    guidance = merge_guidance(read(agent), adapter / "instructions.md", root / "core/config/policy.json", role, profile_settings)
    write(settings, json_text(profile_settings))
    write(agent, guidance)
    write(hooks, hooks_text)
    write(config, tomlkit.dumps(document))
    print(PROMPTS["setup_success"])
