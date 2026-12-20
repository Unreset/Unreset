"""Register a role-bound Gemini App connector on Windows."""

from hashlib import sha256
import json
import os
from pathlib import Path
from uuid import uuid4


BINDING = "gemini-app-binding.json"
SKILL_ID = "memory-core-role"
ASSETS = ("saved-information.md", "guide.md", "skill/SKILL.md", "skill/recall.md")


def read(path, default=None):
    return json.loads(path.read_bytes()) if path.is_file() else default


def write(path, data):
    if path.resolve() != path or path.parent.resolve() != path.parent:
        raise ValueError("Redirected Gemini App profile path.")
    if path.is_file() and path.read_bytes() == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name(".mc-" + uuid4().hex)
    pending.write_bytes(data)
    os.replace(pending, path)


def save(path, data):
    write(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def instance(root, host, role):
    key = str(root).casefold() + "\0" + str(host).casefold() + "\0" + role
    return "memorycore-gemini-" + sha256(key.encode("utf-8")).hexdigest()[:20]


def launch_command(python, deploy, host, action):
    def quote(item):
        return '"' + str(item).replace("%", "%%") + '"'

    command = " ".join([quote(python), "-IB", "-X", "utf8", quote(deploy), action, quote(host)])
    lines = ["@echo off", "setlocal DisableDelayedExpansion",
             '''for /f "tokens=2 delims=:" %%c in ('chcp') do set "MC_PRIOR_CP=%%c"''',
             "chcp 65001 >nul", command + " %*", 'set "MC_EXIT=%errorlevel%"',
             'if "%~1"=="" if not "%MC_EXIT%"=="0" pause',
             'if defined MC_PRIOR_CP chcp %MC_PRIOR_CP% >nul', "exit /b %MC_EXIT%", ""]
    return "\r\n".join(lines).encode("utf-8")


def install(root, host, role, python):
    root, host = root.resolve(), host.resolve()
    adapter = root / "adapters/gemini-app"
    marker = host / BINDING
    previous = read(marker)
    data = {"schema": 1, "root": str(root), "role": role}
    identity = instance(root, host, role)
    if previous is not None:
        if (any(previous.get(key) != value for key, value in data.items())
                or previous.get("instance", previous.get("container")) != identity):
            raise ValueError("This Gemini App profile belongs to another product or role.")
    data["instance"] = identity
    if previous is None and host.is_dir() and any(host.iterdir()):
        raise ValueError("Choose an empty directory for a new Gemini App profile.")
    policy = read(root / "core/config/policy.json", {})
    language = "en" if policy.get("language") == "en" else "zh"
    profiles = read(root / "core/config/roles.json", {})
    grants = profiles[role].get("read_only_archives", [])
    archives = ", ".join(grants) if grants else ("none configured" if language == "en" else "当前未配置")
    data["language"] = language
    hashes = dict(previous.get("assets", {})) if previous else {}
    data["assets"] = hashes
    host.mkdir(parents=True, exist_ok=True)
    # Persist the stable identity before file creation so a partial setup can be resumed.
    save(marker, data)
    for name in ASSETS:
        target = host / name
        template = (adapter / name).read_text("utf-8")
        content = template.replace("@ROLE@", role).replace("@ARCHIVES@", archives).encode("utf-8")
        digest = sha256(content).hexdigest()
        if target.is_file() and sha256(target.read_bytes()).hexdigest() not in (hashes.get(name), digest):
            continue
        write(target, content)
        hashes[name] = digest
    (host / "private").mkdir(exist_ok=True)
    (host / "files").mkdir(exist_ok=True)
    for action in ("start", "stop", "status"):
        command = host / (action.capitalize() + "-Gemini-App.cmd")
        write(command, launch_command(python, adapter / "deploy.py", host, action))
    save(marker, data)
    if language == "en":
        print("Chat connector ready. Open guide.md in the selected profile, then use saved-information.md after authorization.")
    else:
        print("日常聊天连接器已就绪。请在所选目录打开 guide.md，授权后按 saved-information.md 设置自定义指令。")
