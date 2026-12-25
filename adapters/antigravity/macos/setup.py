"""Merge the desktop MCP, host hooks and always-on guidance into Antigravity."""
import base64
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from uuid import uuid4


LEGACY_TOOLS = ["recall", "read_hot_memory", "edit_hot_memory", "status", "prepare", "source", "submit"]
MAINTENANCE_TOOLS = ["get_fact", "correct_fact", "get_observation", "retire_observation", "save_fact", "group_entities"]
HISTORY_TOOLS = ["search_history", "read_document"]
TOOL_NAMES = LEGACY_TOOLS + MAINTENANCE_TOOLS + HISTORY_TOOLS
LEGACY_PROOF_MATCHER = "^mcp_memory_control_(status|prepare|source|submit|edit_hot_memory)$"
PREVIOUS_PROOF_MATCHER = "^mcp_memory_control_(status|prepare|source|submit|edit_hot_memory|correct_fact|retire_observation)$"
WRITE_PROOF_MATCHER = PREVIOUS_PROOF_MATCHER.replace("retire_observation)", "retire_observation|save_fact)")
SCOPED_PROOF_MATCHER = WRITE_PROOF_MATCHER.replace("save_fact)", "save_fact|recall|search_history|get_fact|get_observation)")
PROOF_MATCHER = SCOPED_PROOF_MATCHER.replace("save_fact|", "save_fact|group_entities|")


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


def shell_command(argv):
    import shlex
    return shlex.join(map(str,argv))


def object_file(path):
    source = read(path)
    parsed = json.loads(source) if source.strip() else {}
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return parsed


def merge_hook(config, group, event, argv, action, legacy, timeout, matcher=None, *, enabled=True):
    hooks = config.setdefault(group, {}).setdefault(event, [])
    if matcher is not None:
        match_groups = [item for item in hooks if item.get("matcher") == matcher]
        if len(match_groups) > 1:
            raise ValueError(f"Multiple Antigravity Memory Control hook matchers in {group}")
        if not match_groups:
            match_groups = [{"matcher": matcher, "hooks": []}]
            hooks.extend(match_groups)
        hooks = match_groups[0]["hooks"]
    command = shell_command([*argv, action])

    def matches(item):
        old = item.get("command", "")
        if old == command:
            return True
        encoded = " -EncodedCommand "
        if encoded in old:
            try:
                old = base64.b64decode(old.split(encoded, 1)[1], validate=True).decode("utf-16le")
            except (ValueError, UnicodeError):
                return False
        import shlex
        try:
            parsed = shlex.split(old)
        except ValueError:
            parsed = []
        if (len(parsed) >= 4 and parsed[-3].endswith("/adapters/antigravity/launcher.py")
                and parsed[-2:] == [str(argv[-1]), action]):
            return True
        old = old.replace("\\", "/").casefold()
        return f"/{legacy}" in old or (
            "/adapters/antigravity/launcher.py" in old and old.rstrip().endswith(
                f"'{action}'\nexit $lastexitcode"))

    managed = [item for item in hooks if item.get("type") == "command" and matches(item)]
    if not enabled:
        hooks[:] = [item for item in hooks if not any(item is match for match in managed)]
        if matcher is not None and not hooks:
            config[group][event].remove(match_groups[0])
        if not hooks and matcher is None:
            config[group].pop(event, None)
            if not config[group]:
                config.pop(group)
        return
    if len(managed) > 1:
        raise ValueError(f"Multiple existing Antigravity Memory Control hooks in {group}")
    handler = {"type": "command", "command": command, "timeout": timeout}
    if managed:
        managed[0].update(handler)
    else:
        hooks.append(handler)


def install(root: Path, host: Path, role: str, python: Path, *, options=None):
    root, host, python = root.resolve(), host.resolve(), python.absolute()
    sys.path.insert(0, str(root / "core" / "src"))
    from memory_core.host_ag_private import apply_options

    adapter = root / "adapters/antigravity"
    sys.path.insert(0, str(root / "core/src"))
    from memory_core.host_switch import settings_path
    settings = settings_path(root / "core", "antigravity", host, role)
    options = dict(options or {})
    switch_from = options.pop("_switch_from", None)
    cutoff = options.pop("_role_switch_at", None)
    desktop = host.parent / "antigravity"
    profile_settings = object_file(settings)
    if not profile_settings:
        profile_settings = {"role": role, "host": str(host), "desktop": str(desktop),
                            "desktop_target": str(desktop.resolve())}
    if profile_settings["role"] != role or Path(profile_settings["host"]) != host:
        raise ValueError("This Antigravity profile is already bound to a different role or host")
    if switch_from is not None:
        former = json.loads(settings_path(root / "core", "antigravity", host, switch_from).read_bytes())
        if former.get("role") != switch_from:
            raise ValueError("Previous role binding changed")
        if former.get("guidance_sha256"):
            profile_settings["guidance_sha256"] = former["guidance_sha256"]
        profile_settings["role_switch_at"] = cutoff
    apply_options(profile_settings, options)
    argv = [str(python), "-X", "utf8", "-B", str(adapter / "launcher.py"), str(settings)]
    mcp = host / "mcp_config.json"
    mcp_data = object_file(mcp)
    server = mcp_data.setdefault("mcpServers", {}).setdefault("memory_control", {})
    if "url" in server or "serverUrl" in server:
        raise ValueError("Antigravity Memory Control MCP name is already used by an HTTP server")
    server.update(command=argv[0], args=[*argv[1:], "mcp"])
    tools = server.setdefault("tools", {})
    configured_tools = set(tools)
    for name in TOOL_NAMES:
        tools.setdefault(name, {"eager": True, "background": "off"})
    disabled = set(server.get("disabledTools", []))
    def tool_enabled(name):
        entry = tools[name]
        return name not in disabled and entry is not False and (not isinstance(entry, dict) or entry.get("enabled") is not False)

    enabled = server.setdefault("enabledTools", [name for name in TOOL_NAMES if tool_enabled(name)])
    if isinstance(enabled, list) and enabled and not profile_settings.get("maintenance_tools_migrated"):
        enabled.extend(name for name in MAINTENANCE_TOOLS
                       if name not in configured_tools and name not in enabled and tool_enabled(name))
    if isinstance(enabled, list) and enabled:
        enabled.extend(name for name in ("save_fact", "group_entities", *HISTORY_TOOLS)
                       if name not in configured_tools and name not in enabled and tool_enabled(name))
    profile_settings["maintenance_tools_migrated"] = True

    hooks = host / "hooks.json"
    hooks_data = object_file(hooks)
    merge_hook(hooks_data, "memory-control-desktop-receipt", "PreInvocation",
               argv, "receipt", "antigravity_receipt.py", 12)
    group = "memory-control-native-conversation"
    for old in (LEGACY_PROOF_MATCHER, PREVIOUS_PROOF_MATCHER, WRITE_PROOF_MATCHER, SCOPED_PROOF_MATCHER):
        if any(item.get("matcher") == old for item in hooks_data.get(group, {}).get("PreToolUse", [])):
            merge_hook(hooks_data, group, "PreToolUse", argv, "proof", "antigravity_host.py", 8, old, enabled=False)
    merge_hook(hooks_data, group, "PreToolUse", argv, "proof", "antigravity_host.py", 8, PROOF_MATCHER)
    merge_hook(hooks_data, "memory-control-desktop-early", "PostInvocation",
               argv, "early", "desktop_early.py", 8, enabled=profile_settings.get("watermark") is True)
    merge_hook(hooks_data, "unified-memory-desktop-recall", "PreInvocation",
               argv, "recall", "antigravity_recall_pre.py", 30)
    merge_hook(hooks_data, "memory-control-native-stop", "Stop",
               argv, "stop", "antigravity_lifecycle.py", 8)

    policy_path = (root / "core/config/policy.json").as_posix()
    instructions = read(adapter / "instructions.md").replace("@ROLE@", role).replace("@CORE_POLICY@", policy_path)
    rule = host / "rules/memory-core-desktop.md"
    current = read(rule)
    # Recognize the generated rule from a release that predates digest tracking.
    legacy = current.replace(f"`{policy_path}`", "`@CORE_POLICY@`").replace(
        f"当前角色 `{role}`", "当前角色 `@ROLE@`")
    digest = lambda text: sha256(text.encode("utf-8")).hexdigest()
    if (not rule.exists() or current == instructions or digest(current) == profile_settings.get("guidance_sha256")
            or digest(legacy) == "22cb1a92c05519d57133cc6d232c01cfd8cfc2de7f538a57613d12b5e374794e"):
        write(rule, instructions)
        profile_settings["guidance_sha256"] = digest(instructions)
    write(settings, json_text(profile_settings))
    write(hooks, json_text(hooks_data))
    write(mcp, json_text(mcp_data))
    print(json.loads((adapter / "prompts.json").read_bytes())["setup_success"])
    if host != (Path.home()/".gemini/config").resolve():
        print("Registered a custom directory. Antigravity must use this directory for the registration to take effect.")
