"""Run a role-bound Unreset MCP service on Windows."""

import argparse
from contextlib import contextmanager
import getpass
from hashlib import file_digest
import json
import msvcrt
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from setup import BINDING, SKILL_ID, instance, read, save, write
from transport import Binding, handle, installed_binding, web_cli_config


VERSION = "6.0.9"
DOWNLOAD = f"https://github.com/fwerkor/local-shell-mcp/releases/download/v{VERSION}/local-shell-mcp-windows-x86_64.exe"
DIGEST = "48ad5bb37b3f0cc6bcc10d91172fad8aaffa3eaeb8a4efd436c99f3598abfbc0"
SIZE = 66603155
SESSION_IDLE_ENV = "LOCAL_SHELL_MCP_MCP_SESSION_IDLE_TIMEOUT_S"
LANGUAGE = "zh"
SERVICE_TIMEOUT = 50


def text(zh, en):
    return en if LANGUAGE == "en" else zh


def child(path, *, directory=False):
    attributes = path.lstat()
    if (attributes.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or path.resolve() != path
            or (not directory and (not stat.S_ISREG(attributes.st_mode) or attributes.st_nlink > 1))
            or (directory and not stat.S_ISDIR(attributes.st_mode))):
        raise ValueError(text("配置、代码或文件目录被重定向。", "A profile, code or file path is redirected."))
    return path


def load(profile):
    global LANGUAGE
    data = read(child(profile / BINDING), {})
    LANGUAGE = data.get("language", "zh")
    root = Path(data["root"]).resolve(strict=True)
    role = data["role"]
    manifest = read(root / "installed.json", {})
    binding = installed_binding(manifest, "gemini-app", profile, role)
    if (data.get("schema") != 1 or root / "adapters/gemini-app" != HERE or
            instance(root, profile, role) != data.get("instance", data.get("container")) or binding is None or
            binding.get("purpose") not in (None, "app", "web-cli") or
            role not in read(root / "core/config/roles.json", {})):
        raise ValueError(text("该配置没有已安装的 Gemini 角色绑定。", "This profile has no installed Gemini role binding."))
    child(profile / "private", directory=True)
    previous = runtime(profile)
    data["purpose"] = binding.get("purpose") or (
        "web-cli" if not previous.get("shared_app") and (profile.name == role + "-web-cli" or previous.get("web_cli")) else "app")
    return data


def verify_private(profile):
    environment = dict(os.environ, MC_GEMINI_PRIVATE=str(profile / "private"))
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = r"""
    $ErrorActionPreference = 'Stop'
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $acl = [IO.Directory]::GetAccessControl($env:MC_GEMINI_PRIVATE, [Security.AccessControl.AccessControlSections]::Access)
    $rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
    if (!$acl.AreAccessRulesProtected -or !$rules.Count -or @($rules | Where-Object {
        $_.IdentityReference.Value -ne $sid -or $_.AccessControlType -ne 'Allow'
    }).Count) { exit 1 }
    """
    check = subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", command],
                           env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=subprocess.CREATE_NO_WINDOW)
    if check.returncode:
        raise ValueError(text("请重新运行安装，修复 Gemini App 私有目录权限。",
                              "Rerun the installer to repair the Gemini App private directory permissions."))


@contextmanager
def lease(path):
    if path.exists():
        child(path)
    with path.open("a+b") as lock:
        if lock.tell() == 0:
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def origin(value):
    if value is None:
        return None
    if value.lower() == "local":
        return ""
    url = urlsplit(value)
    try:
        valid = url.scheme == "https" and url.hostname and not url.username and not url.password and not url.query and not url.fragment
        url.port  # Also validate an explicitly supplied port.
    except ValueError:
        valid = False
    if not valid or url.path not in ("", "/") or any(ord(char) <= 32 for char in value):
        raise ValueError(text("请使用不带路径、账号或查询的 HTTPS 源地址。",
                              "Use an HTTPS origin without a path, credentials, or a query."))
    return value.rstrip("/")


def choose_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def port_number(value):
    number = int(value)
    if not 1024 <= number <= 65535:
        raise argparse.ArgumentTypeError("Use a port between 1024 and 65535.")
    return number


def session_idle_value(value):
    if value == "native":
        return value
    try:
        seconds = int(value)
    except ValueError:
        seconds = 0
    if seconds < 1:
        raise argparse.ArgumentTypeError("Use a positive number of seconds or 'native'.")
    return seconds


def runtime(profile):
    file = profile / "private/runtime.json"
    return read(child(file), {}) if file.exists() else {}


def pin():
    if not sys.stdin.isatty():
        raise ValueError(text("首次启动请在本机控制台隐藏输入 OAuth PIN。", "The first start requires an OAuth PIN entered in the local console."))
    print(text(
        "授权此连接器后，Gemini 可以用当前 Windows 用户权限执行本机命令和访问文件，范围不限于记忆目录。请只授权可信账号。",
        "Authorizing this connector lets Gemini run local commands and access files as your current Windows user, including outside the memory directory. Authorize only trusted accounts."),
        flush=True)
    result = getpass.getpass(text("设置 OAuth PIN（输入隐藏）：", "Set an OAuth PIN (hidden input): "))
    if not re.fullmatch(r"[!-~]{12,128}", result) or len(set(result)) < 5 or result in ("change-me-long-random-pin",):
        raise ValueError(text("OAuth PIN 需为 12–128 个无空格可打印字符。", "Use an OAuth PIN of 12–128 printable ASCII characters without spaces."))
    return result


def private_file(profile, name, default=None):
    path = profile / "private" / name
    return read(child(path), default) if path.exists() else default


def ensure_executable(profile):
    executable = profile / "private" / f"local-shell-mcp-{VERSION}.exe"
    if not executable.exists():
        print(text(f"正在下载Unreset MCP 组件 {VERSION} Windows x64 程序。",
                   f"Downloading the Unreset MCP component {VERSION} for Windows x64."), flush=True)
        request = Request(DOWNLOAD, headers={"User-Agent": "Memory-Core-Windows"})
        with tempfile.TemporaryFile(dir=executable.parent) as payload:
            with urlopen(request, timeout=30) as response:
                remaining = SIZE
                while block := response.read(min(remaining + 1, 1024 * 1024)):
                    remaining -= len(block)
                    if remaining < 0:
                        raise ValueError("Unreset MCP download exceeds the expected size.")
                    payload.write(block)
            payload.seek(0)
            if remaining or file_digest(payload, "sha256").hexdigest() != DIGEST:
                raise ValueError("Unreset MCP download did not match the pinned SHA-256.")
            payload.seek(0)
            write(executable, payload.read())
    with child(executable).open("rb") as cached:
        if file_digest(cached, "sha256").hexdigest() != DIGEST:
            raise ValueError("Cached Unreset MCP executable did not match the pinned SHA-256.")
    return executable


def credentials(profile):
    stored = private_file(profile, "native-oauth.json")
    if stored is None:
        stored = {"pin": pin(), "jwt": secrets.token_hex(48)}
        save(profile / "private/native-oauth.json", stored)
    return stored


def paired_binding(data, config):
    paired = bool(config.get("web_cli"))
    shared = config.get("shared_app") is True
    if paired != (data["purpose"] == "web-cli" or shared) or (shared and data["purpose"] != "app"):
        raise ValueError(text("连接器用途与配对配置不符。", "Connector purpose does not match its pairing."))
    return Binding(data["root"], data["role"], config.get("web_cli"), shared_app=shared)


def memory_ready(data, config):
    reply = handle(paired_binding(data, config), {"op": "hot-read", "files": ["USER.md"], "meta_only": True})
    return bool(re.fullmatch(r"[0-9a-f]{64}", reply.get("files", {}).get("USER.md", {}).get("before", "")))


def prepare_skills(profile, data, config):
    if config.get("shared_app"):
        mode = "shared"
    else:
        mode = data["purpose"]
    agent_config = profile / "private/native-skills" / mode
    role_skill = profile / "skill"
    to_install = []
    if config.get("web_cli"):
        web_skill = Path(data["root"]) / "adapters/gemini-web-cli/skill"
        to_install.append(("memory-core-web-cli", web_skill, ("SKILL.md",)))
    if data["purpose"] == "app":
        to_install.append((SKILL_ID, role_skill, ("SKILL.md", "recall.md")))
    command = ", ".join(map(repr, (sys.executable, "-IB", str(HERE / "transport.py"), "--profile", str(profile))))
    for skill_id, source, assets in to_install:
        child(source, directory=True)
        for filename in assets:
            content = child(source / filename).read_text("utf-8")
            if filename == "SKILL.md":
                content = content.replace('sys.executable, "-IB", "/opt/memory-core/transport.py"', command)
                content = content.replace("@MC_TRANSPORT@", command).replace("在该 MCP 容器的", "在本机连接器的")
            write(agent_config / "skills" / skill_id / filename, content.encode("utf-8"))
    return agent_config


def service_environment(profile, config, agent_config, oauth):
    private = profile / "private"
    workspace = profile / "workspace"
    workspace.mkdir(exist_ok=True)
    child(workspace, directory=True)
    state_dir = private / "native-state"
    state_dir.mkdir(exist_ok=True)
    child(state_dir, directory=True)
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("LOCAL_SHELL_MCP_")}
    env.update({
        "LOCAL_SHELL_MCP_HOST": "127.0.0.1",
        "LOCAL_SHELL_MCP_PORT": str(config["port"]),
        "LOCAL_SHELL_MCP_AUTH_MODE": "oauth",
        "LOCAL_SHELL_MCP_AUTH_BYPASS_LOCALHOST": "false",
        "LOCAL_SHELL_MCP_REQUIRE_AUTH_FOR_MCP_DISCOVERY": "true",
        "LOCAL_SHELL_MCP_PUBLIC_BASE_URL": config["origin"] or f"http://127.0.0.1:{config['port']}",
        "LOCAL_SHELL_MCP_OAUTH_ADMIN_PIN": oauth["pin"],
        "LOCAL_SHELL_MCP_OAUTH_JWT_SECRET": oauth["jwt"],
        "LOCAL_SHELL_MCP_WORKSPACE_ROOT": str(workspace),
        "LOCAL_SHELL_MCP_STATE_DIR": str(state_dir),
        "LOCAL_SHELL_MCP_AGENT_CONFIG_DIR": str(agent_config),
        "LOCAL_SHELL_MCP_PYTHON_BIN": sys.executable,
        "LOCAL_SHELL_MCP_ALLOW_FULL_CONTAINER": "false",
        "LOCAL_SHELL_MCP_REMOTE_ENABLED": config.get("remote_enabled", "false"),
        "LOCAL_SHELL_MCP_LOG_LEVEL": "INFO",
        "LOCAL_SHELL_MCP_UI_ENABLED": "false",
        "LOCAL_SHELL_MCP_LIVE_WORKSPACE_ENABLED": "false",
        "LOCAL_SHELL_MCP_FILE_DOWNLOAD_ENABLED": "false",
        "XDG_CONFIG_HOME": str(private / "native-global-config"),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    if "session_idle_seconds" in config:
        env[SESSION_IDLE_ENV] = str(config["session_idle_seconds"])
    return workspace, env


def stop_process(process):
    if process.poll() is not None:
        return
    try:
        process.send_signal(signal.CTRL_BREAK_EVENT)
        process.wait(timeout=12)
    except (OSError, subprocess.TimeoutExpired):
        # Include the PyInstaller child when the bootloader cannot shut it down.
        taskkill = Path(os.environ["SystemRoot"]) / "System32/taskkill.exe"
        subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"], timeout=10,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        process.wait(timeout=5)


def serve_native(profile, data, generation):
    from health import local_check

    private = profile / "private"
    with lease(private / "native-service.lock") as acquired:
        if not acquired:
            return
        pending = private_file(profile, "native-start.json", {})
        if pending.get("generation") != generation:
            return
        config = pending["config"]

        def stop_requested():
            return private_file(profile, "native-stop.json") == generation

        if stop_requested():
            return
        executable = child(private / f"local-shell-mcp-{VERSION}.exe")
        agent_config = prepare_skills(profile, data, config)
        workspace, env = service_environment(profile, config, agent_config, credentials(profile))
        # Reject another listener before starting so its health cannot be mistaken for ours.
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind(("127.0.0.1", config["port"]))
        with (private / "native.log").open("ab") as log:
            process = subprocess.Popen([str(executable), "--mode", "mcp"], cwd=workspace, env=env,
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                       creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
            try:
                end = time.monotonic() + SERVICE_TIMEOUT
                while process.poll() is None and not stop_requested() and time.monotonic() < end:
                    if local_check(config["port"]):
                        save(private / "runtime.json", config)
                        save(private / "native-ready.json", generation)
                        while process.poll() is None and not stop_requested():
                            time.sleep(0.4)
                        return
                    time.sleep(0.4)
            finally:
                stop_process(process)


def service_active(profile):
    with lease(profile / "private/native-service.lock") as free:
        return not free


def running_config(profile):
    pending = private_file(profile, "native-start.json", {})
    generation = pending.get("generation")
    if generation and service_active(profile) and generation == private_file(profile, "native-ready.json"):
        return pending["config"]
    return None


def stop(profile):
    pending = private_file(profile, "native-start.json")
    if pending is not None:
        save(profile / "private/native-stop.json", pending["generation"])
    end = time.monotonic() + 30
    while service_active(profile):
        if time.monotonic() >= end:
            raise ValueError(text("本机 Gemini App 服务未停止。", "The local Gemini App service did not stop."))
        time.sleep(0.3)


def start(profile, data, args):
    from health import local_check

    previous = runtime(profile)
    config = dict(log_schema=1, port=args.port or previous.get("port") or choose_port(),
                  origin=previous.get("origin", "") if args.public_origin is None else origin(args.public_origin))
    idle = previous.get("session_idle_seconds") if args.session_idle_seconds is None else args.session_idle_seconds
    if idle is not None and idle != "native":
        config["session_idle_seconds"] = idle
    remote = os.environ.get("LOCAL_SHELL_MCP_REMOTE_ENABLED", previous.get("remote_enabled", "false")).strip().casefold()
    if remote not in ("true", "false"):
        raise ValueError(text("LOCAL_SHELL_MCP_REMOTE_ENABLED 应为 true 或 false。",
                              "Set LOCAL_SHELL_MCP_REMOTE_ENABLED to true or false."))
    if remote == "true" or "remote_enabled" in previous:
        config["remote_enabled"] = remote
    web_cli = None if args.app_only else args.web_cli_profile or previous.get("web_cli")
    if web_cli:
        config["web_cli"] = str(web_cli_config(Path(data["root"]), data["role"], web_cli)[0])
        if data["purpose"] == "app":
            config["shared_app"] = True
    if not memory_ready(data, config):
        raise ValueError(text("Gemini 角色读取未通过。", "The Gemini role memory read failed."))
    if service_active(profile):
        if running_config(profile) != config:
            raise ValueError(text("请先停止此 Gemini App，再更改连接设置。",
                                  "Stop this Gemini App before changing its connection settings."))
        if not local_check(config["port"]):
            raise ValueError(text("本机 Gemini App 服务没有返回健康状态。", "The local Gemini App service is unhealthy."))
    else:
        credentials(profile)
        ensure_executable(profile)
        private = profile / "private"
        generation = uuid4().hex
        save(private / "native-start.json", {"generation": generation, "config": config})
        show = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=subprocess.SW_HIDE)
        with (private / "native.log").open("ab") as log:
            worker = subprocess.Popen([sys.executable, "-IB", "-X", "utf8", str(HERE / "deploy.py"),
                                       "serve-native", str(profile), "--generation", generation],
                                      cwd=profile, stdin=subprocess.DEVNULL,
                                      stdout=log, stderr=log, startupinfo=show,
                                      creationflags=subprocess.CREATE_NEW_CONSOLE)
        end = time.monotonic() + SERVICE_TIMEOUT + 3
        while worker.poll() is None and time.monotonic() < end:
            if running_config(profile) == config:
                break
            time.sleep(0.3)
        else:
            stop(profile)
            raise ValueError(text("本机 Gemini App 服务启动失败。请查看 private/native.log。",
                                  "The local Gemini App service did not start. See private/native.log."))
    print(text("本机 MCP 地址：", "Local MCP URL: ") + f"http://127.0.0.1:{config['port']}/mcp")
    if config["origin"]:
        print(text("已配置 OAuth 公开源：", "Configured OAuth origin: ") + config["origin"] + "/mcp")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "stop", "status", "health", "serve-native"))
    parser.add_argument("profile", type=Path)
    parser.add_argument("--generation", help=argparse.SUPPRESS)
    parser.add_argument("--port", type=port_number, metavar="1024–65535")
    parser.add_argument("--public-origin", metavar="HTTPS_ORIGIN")
    parser.add_argument("--session-idle-seconds", type=session_idle_value, metavar="SECONDS|native",
                        help="Override Unreset MCP's idle session timeout, or use its native setting")
    parser.add_argument("--token-file", type=Path, help="Existing read-only OAuth authorization for the public MCP origin")
    parser.add_argument("--worker", help="Name of an already enabled Remote Worker to check")
    parser.add_argument("--no-write", action="store_true", help="Print a health snapshot without replacing the last authorized report")
    pairing = parser.add_mutually_exclusive_group()
    pairing.add_argument("--web-cli-profile", type=Path, metavar="PROFILE_DIRECTORY")
    pairing.add_argument("--app-only", action="store_true")
    args = parser.parse_args()
    if (args.action == "serve-native") != bool(args.generation):
        parser.error("invalid service generation")
    if args.worker is not None and (args.action != "health" or not args.token_file or not args.worker.strip()):
        parser.error("--worker requires health, --token-file and a nonempty worker name")
    if args.session_idle_seconds is not None and args.action != "start":
        parser.error("--session-idle-seconds applies to start")
    if args.no_write and args.action != "health":
        parser.error("--no-write applies to health")
    profile = args.profile.resolve(strict=True)
    data = load(profile)
    verify_private(profile)
    if args.action == "serve-native":
        serve_native(profile, data, args.generation)
        return
    if args.action == "health":
        from datetime import datetime, timezone
        from health import authorized_check, public_check
        config = runtime(profile)
        public = config.get("origin")
        report = dict(time=datetime.now(timezone.utc).isoformat(), component="local-shell-mcp",
                      public="unconfigured", oauth="unconfigured", authorized="unconfigured",
                      relay="stopped", worker="disabled")
        running = running_config(profile)
        report["local"] = "stopped"
        if running:
            from health import local_check
            report["local"] = "healthy" if local_check(running["port"]) else "fault"
            try:
                report["relay"] = "healthy" if memory_ready(data, running) else "fault"
            except (OSError, ValueError, RuntimeError):
                report["relay"] = "fault"
        target = f"http://127.0.0.1:{running['port']}" if report["local"] == "healthy" else None
        if public:
            public = origin(public)
            report["public"], report["oauth"] = public_check(public)
            target = public if report["oauth"] == "healthy" else None
        if target and args.token_file:
            report["worker"] = "unchecked"
            try:
                report["authorized"], report["worker"] = authorized_check(target + "/mcp", args.token_file, worker=args.worker)
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                report["authorized"] = "fault"
        elif public or running and config.get("remote_enabled") == "true":
            report["worker"] = "unchecked"
        if not args.no_write:
            save(profile / "private/health.json", report)
        print(json.dumps(report))
        return
    with lease(profile / "private/lifecycle.lock") as locked:
        if not locked:
            raise ValueError(text("此配置正在执行启动或停止。", "A start or stop is in progress for this profile."))
        if args.action == "start":
            start(profile, data, args)
        else:
            if args.action == "stop":
                stop(profile)
            running = running_config(profile)
            if running:
                print(text("运行中。", "Running.") + f" http://127.0.0.1:{running['port']}/mcp")
            else:
                print(text("未运行。", "Stopped."))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(text("Gemini App 操作未完成：", "Gemini App action failed: ") + str(error), file=sys.stderr)
        sys.exit(1)
