"""Dispatch only the installed Codex MCP and hook entrypoints."""
import argparse
from pathlib import Path
import runpy
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from runtime import ADAPTER, configure

parser = argparse.ArgumentParser()
parser.add_argument("settings")
parser.add_argument("action", choices=("mcp", "opening", "stop", "settle"))
args = parser.parse_args()
try:
    configure(args.settings)
    if args.action == "opening":
        target, arguments = "hook.py", []
    elif args.action == "settle":
        target, arguments = "turn_signal.py", []
    else:
        target, arguments = "entry.py", ["mcp" if args.action == "mcp" else "hook"]
    sys.argv = [str(ADAPTER / target), *arguments]
    runpy.run_path(sys.argv[0], run_name="__main__")
except Exception:
    if args.action not in ("opening", "settle"):
        raise
    # Optional memory context or bookkeeping must never abort the native turn.
    print("Unreset memory temporarily unavailable; continuing normally.", file=sys.stderr)
    print("{}")
