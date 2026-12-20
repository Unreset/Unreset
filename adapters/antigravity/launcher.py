"""Dispatch the Antigravity MCP server and registered native hooks."""
import argparse
from pathlib import Path
import runpy
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runtime
sys.path.insert(0, str(runtime.CORE / "src"))
from memory_core.host_ag_private import action_table, is_transport, is_boundary

targets = action_table({
    "mcp": "memory-control-antigravity.py",
    "proof": "antigravity_host.py",
    "receipt": "antigravity_receipt.py",
    "early": "desktop_early.py",
    "recall": "antigravity_recall_pre.py",
    "lifecycle": "antigravity_lifecycle.py",
    "stop": "antigravity_lifecycle.py",
})
parser = argparse.ArgumentParser()
parser.add_argument("settings")
parser.add_argument("action", choices=targets)
command = sys.argv[1:]
split = command.index("--") if "--" in command else len(command)
args = parser.parse_args(command[:split])
extra = command[split + 1:]
if is_transport(args.action) and not extra:
    parser.error("provide the existing ACP command after --")
if not is_transport(args.action) and split < len(command):
    parser.error("unexpected argument(s)")
runtime.configure(args.settings)
if is_transport(args.action):
    entry = runpy.run_path(str(runtime.ADAPTER / targets[args.action]))
    sys.exit(entry["main"](extra))
sys.argv = [str(runtime.ADAPTER / targets[args.action])]
if args.action == "proof":
    sys.argv.extend(["--brain", str(Path(runtime.SETTINGS["desktop"]) / "brain"),
                     "--grants", str(runtime.STATE / "native-calls.sqlite"), "--review-verified"])
elif args.action == "receipt":
    sys.argv.append(str(runtime.STATE / "native-calls.sqlite"))
elif args.action == "stop" or is_boundary(args.action):
    sys.argv.append(args.action)
runpy.run_path(sys.argv[0], run_name="__main__")
