"""Launch the registered Hermes installation with its bound profile and Core."""
import json
import os
from pathlib import Path
import subprocess
import sys


def launch(profile, args):
    binding = json.loads((profile / "memory-core-hermes-runtime.json").read_bytes())
    checkout = Path(binding["checkout"])
    core = Path(binding["root"]) / "core/src"
    env = dict(os.environ)
    env.update(HERMES_HOME=str(profile), PYTHONPATH=os.pathsep.join(map(str,(core,checkout,binding["sdk"]))),
               PYTHONUTF8="1")
    if args == ["--memory-core-check"]:
        probe = ("from pathlib import Path; import sys, hermes_cli, memory_core, hindsight_client, aiohttp_retry; "
                 "assert Path(hermes_cli.__file__).resolve().is_relative_to(Path(sys.argv[1]).resolve()); "
                 "assert Path(memory_core.__file__).resolve().is_relative_to(Path(sys.argv[2]).resolve()); "
                 "assert Path(hindsight_client.__file__).resolve().is_relative_to(Path(sys.argv[3]).resolve()); "
                 "assert Path(aiohttp_retry.__file__).resolve().is_relative_to(Path(sys.argv[3]).resolve()); "
                 "print('Hermes runtime and Memory Core verified')")
        cmd = ["-c",probe,str(checkout),str(core),binding["sdk"]]
    else:
        cmd = ["-m","hermes_cli.main",*(args or ["chat"])]
    return subprocess.call([binding["python"],"-P",*cmd],env=env)


if __name__ == "__main__":
    sys.exit(launch(Path(sys.argv[1]).resolve(strict=True),sys.argv[2:]))
