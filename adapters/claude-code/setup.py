"""Register a private Claude profile. Other Claude settings are never merged."""
import json
import os
from pathlib import Path
import shlex
import shutil
import tempfile

MEMORY_TOOL_MATCHER = "^mcp__memory_core__"


def write(path, data):
    if path.is_file() and path.read_bytes() == data:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)


def document(path, value):
    write(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode())


def desktop_project(host):
    """Expose the same hooks and server to local Code sessions in this role's project."""
    project = host / "desktop"
    (project / ".claude").mkdir(parents=True, exist_ok=True)
    settings_path = project / ".claude/settings.local.json"
    mcp_path = project / ".mcp.json"
    def read(path):
        return json.loads(path.read_bytes()) if path.exists() else {}
    settings, mcp = read(settings_path), read(mcp_path)
    cli = read(host / "memory-settings.json")
    server = read(host / "memory-mcp.json")["mcpServers"]["memory_core"]
    server["args"].append("--desktop")
    servers = mcp.setdefault("mcpServers", {})
    previous = servers.get("memory_core")
    if previous and previous.get("args", [])[-2:] != ["mcp", "--desktop"]:
        raise ValueError(f"memory_core already configured in {mcp_path}")
    servers["memory_core"] = server
    hooks = settings.setdefault("hooks", {})
    for event, groups in list(hooks.items()):
        for group in list(groups):
            commands = group.get("hooks", [])
            kept = [item for item in commands if not (
                ("/claude-code/entry.py" in item.get("command", "")
                 and item["command"].endswith(" hook --desktop"))
                or (item.get("args", [])[-2:] == ["hook", "--desktop"]
                    and any(arg.endswith("/claude-code/entry.py") for arg in item["args"])))]
            if len(kept) != len(commands):
                if kept:
                    group["hooks"] = kept
                else:
                    groups.remove(group)
        if not groups:
            del hooks[event]
    for event, groups in cli["hooks"].items():
        for group in groups:
            for item in group["hooks"]:
                item["command"] = server["command"]
                item["args"] = server["args"][:-2] + ["hook", "--desktop"]
        hooks.setdefault(event, []).extend(groups)
    document(mcp_path, mcp)
    document(settings_path, settings)


def install(root, host, role, python, *, options=None):
    root, host, python = map(Path, (root, host, python))
    host.mkdir(parents=True, exist_ok=True)
    marker = host / "memory-core-binding.json"
    binding = {"product": "memory-core-claude-code", "root": str(root), "role": role}
    if marker.exists():
        previous = json.loads(marker.read_bytes())
        if any(previous.get(key) != value for key, value in binding.items()):
            raise ValueError("请选择与此角色和安装目录匹配的专属 Claude 配置目录")
    elif any(host.iterdir()):
        raise ValueError("首次安装请选择空的专属目录，已有 Claude profile 将保留")
    if marker.exists():
        binding = {**previous, **binding}
    binding.update(options or {})
    document(marker, binding)
    for folder in ("profile", "workspace"):
        (host / folder).mkdir(exist_ok=True)
    here = root / "adapters" / "claude-code"
    argv = [python.as_posix(), "-IB", (here / "entry.py").as_posix(), host.as_posix()]
    command = shlex.join(argv)
    # PostToolUse runs the native receipt handler before another model step.
    hooks = {}
    for event in ("SessionStart", "UserPromptSubmit", "Stop", "StopFailure", "SessionEnd", "PreToolUse", "PostToolUse",
                  "PostToolUseFailure", "PreCompact", "PostCompact"):
        if event == "PreCompact" and binding.get("watermark") is not True:
            continue
        group = {"hooks": [{"type":"command", "command":str(python), "args":argv[1:] + ["hook"], "timeout":150}]}
        if event in ("PreToolUse","PostToolUse","PostToolUseFailure"):
            group["matcher"] = MEMORY_TOOL_MATCHER
        hooks[event] = [group]
    document(host / "memory-settings.json", {"hooks": hooks,
             "statusLine": {"type":"command","command":command + " statusline"},
             "autoMemoryEnabled":False})
    document(host / "memory-mcp.json", {"mcpServers":{"memory_core":{
        "type":"stdio","command":str(python),"args":argv[1:] + ["mcp"]}}})
    desktop_project(host)
    # A separate example keeps upgrades and existing sign-in profiles intact.
    example = host / "provider.messages.example.json"
    if not example.exists():
        document(example, {"provider": "messages", "base_url": "https://messages.example.com/anthropic",
                           "model": "your-model", "key_env": "MY_MESSAGES_KEY", "auth": "token"})
    local = host / "provider.json"
    if not local.exists():
        cli = os.environ.get("CLAUDE_CODE_EXE") or shutil.which("claude.exe")
        npm_entry = shutil.which("claude.cmd")
        if not cli and npm_entry:
            npm_binary = Path(npm_entry).parent / "node_modules/@anthropic-ai/claude-code/bin/claude.exe"
            if npm_binary.is_file():
                cli = str(npm_binary)
        document(local, {"cli":cli or "",
                         "provider":"anthropic"})
    def batch_quote(value):
        return '"' + str(value).replace("%", "%%") + '"'
    cmd = [python, "-IB", here / "launch.py", host]
    lines = ['@echo off','setlocal DisableDelayedExpansion',
             '''for /f "tokens=2 delims=:" %%c in ('chcp') do set "MC_PRIOR_CP=%%c"''',
             'chcp 65001 >nul'," ".join(batch_quote(a) for a in cmd) + ' %*',
             'set "MC_EXIT=%errorlevel%"','if defined MC_PRIOR_CP chcp %MC_PRIOR_CP% >nul',
             'exit /b %MC_EXIT%','']
    write(host / "Claude Code.cmd","\r\n".join(lines).encode("utf-8"))
