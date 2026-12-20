"""Install or revert the bundled native Unreset host in Hermes v0.23.1."""
import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
import sys
import uuid


PACKAGE = Path(__file__).resolve().parent
MANIFEST = json.loads((PACKAGE / "manifest.json").read_text(encoding="utf-8"))
FILES = MANIFEST["files"]
BASE = MANIFEST["hermes_commit"]
UPGRADE_SNAPSHOTS = (
    ("mac_bc_manifest", "mac_bc_distribution"),
    ("mac313_manifest", "mac313_distribution"),
    ("mac314_manifest", "mac314_distribution"),
    ("source_previous_manifest", "source_previous_distribution"),
    ("deferred_receipt_previous_manifest", "deferred_receipt_previous_distribution"),
    ("b_late_tools_previous_manifest", "b_late_tools_previous_distribution"),
    ("opt_pack_c_previous_manifest", "opt_pack_c_previous_distribution"),
    ("wave2_previous_manifest", "wave2_previous_distribution"),
    ("autonomy_previous_manifest", "autonomy_previous_distribution"),
    ("maintenance_previous_manifest", "maintenance_previous_distribution"),
    ("ag_sync_previous_manifest", "ag_sync_previous_distribution"),
    ("baseline_112_manifest", "baseline_112_distribution"),
    ("previous_release_manifest", "previous_release_distribution"),
    ("previous_manifest", "previous_distribution"),
    ("earlier_manifest", "earlier_distribution"),
    ("legacy_manifest", "legacy_distribution"),
)


def git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=False)
    if result.returncode:
        raise ValueError("Git rejected " + " ".join(args[:2]))
    return result.stdout.decode("utf-8").strip()


def fingerprint(data, name=""):
    if name.endswith(".so"):
        return sha256(data).hexdigest() if data is not None else None
    return sha256(data.replace(b"\r\n", b"\n")).hexdigest() if data is not None else None


def payload(name):
    data = (PACKAGE / "host" / name).read_bytes()
    if sha256(data).hexdigest() != FILES[name]["distribution"]:
        raise ValueError(f"distribution checksum failed for {name}")
    return data


def safe_target(root, name):
    relative = PurePosixPath(name)
    if relative.is_absolute() or relative.suffix not in (".py", ".so") or ".." in relative.parts:
        raise ValueError("invalid host path in the release manifest")
    target = root.joinpath(*relative.parts)
    if target.resolve(strict=False) != target or not target.parent.is_dir():
        raise ValueError(f"Hermes host path is redirected or missing ({name})")
    if target.exists() and not target.is_file():
        raise ValueError(f"Hermes host path is not a file ({name})")
    return target


def atomic_write(path, data, staging, file_mode=None):
    temporary = staging / (".write-" + uuid.uuid4().hex)
    with temporary.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    if file_mode is not None:
        temporary.chmod(file_mode)
    os.replace(temporary, path)


@contextmanager
def operation_lock(state):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "lock").open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def read_receipt(state):
    path = state / "receipt.json"
    return json.loads(path.read_text("utf-8")) if path.is_file() else {}


def save_receipt(state, stage, operation, status, baseline):
    receipt = {"stage": stage, "operation": operation, "status": status, "baseline": baseline,
               "manifest": sha256((PACKAGE / "manifest.json").read_bytes()).hexdigest()}
    atomic_write(state / "receipt.json", (json.dumps(receipt) + "\n").encode(), state)


def published_fingerprints(item):
    return {item["upstream"], item["production"], item["distribution"],
            *(item.get(key, item["distribution"]) for _, key in UPGRADE_SNAPSHOTS)}


def inspect(targets, receipt):
    current = {name: fingerprint(path.read_bytes() if path.exists() else None, name)
               for name, path in targets.items()}
    if all(current[name] == item["distribution"] for name, item in FILES.items()):
        return "installed"
    if all(current[name] == item["upstream"] for name, item in FILES.items()):
        return "upstream"
    if all(current[name] == item["production"] for name, item in FILES.items()):
        return "native_existing"
    if receipt.get("status") == "complete":
        for manifest_key, fingerprint_key in UPGRADE_SNAPSHOTS:
            if (MANIFEST.get(manifest_key) and receipt.get("manifest") == MANIFEST[manifest_key]
                    and all(current[name] == item.get(fingerprint_key, item["distribution"]) for name, item in FILES.items())):
                return "previous_distribution"
    can_resume = receipt.get("status") == "running" and all(
        current[name] in published_fingerprints(item) for name, item in FILES.items()
    )
    if can_resume:
        return "interrupted"
    raise ValueError("Hermes files differ from the supported upstream and native snapshots")


def protect_index(root):
    changed = git(root, "diff", "--cached", "--name-only", "HEAD", "--", *FILES)
    if changed:
        raise ValueError("the Hermes index has staged edits to bundled host files")


def snapshot(targets, directory, baseline):
    directory.mkdir(parents=True)
    for name, item in FILES.items():
        if item[baseline] is None:
            continue
        src = targets[name]
        dest = directory / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        data = src.read_bytes()
        if fingerprint(data, name) != item[baseline]:
            raise ValueError(f"the {baseline} file changed before snapshot ({name})")
        dest.write_bytes(data)
        dest.chmod(stat.S_IMODE(src.stat().st_mode))


def make_changes(targets, transaction, operation, baseline):
    originals = transaction / baseline
    for name, item in FILES.items():
        if item[baseline] is not None:
            path = originals / name
            if fingerprint(path.read_bytes(), name) != item[baseline]:
                raise ValueError(f"invalid rollback snapshot ({name})")
    for name, target in targets.items():
        item = FILES[name]
        current = fingerprint(target.read_bytes() if target.exists() else None, name)
        if current not in published_fingerprints(item):
            raise ValueError(f"the host file changed during the operation ({name})")
        if operation == "apply" and current != item["distribution"]:
            mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else None
            atomic_write(target, payload(name), transaction, mode)
        if operation == "revert" and current != item[baseline]:
            if item[baseline] is None:
                archived = transaction / "retired" / name
                archived.parent.mkdir(parents=True, exist_ok=True)
                os.replace(target, archived)
            else:
                original = originals / name
                atomic_write(target, original.read_bytes(), transaction, stat.S_IMODE(original.stat().st_mode))


def install(root, operation):
    root = root.resolve(strict=True)
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve(strict=True) != root:
        raise ValueError("--checkout must be the Hermes Git checkout root")
    if git(root, "rev-parse", "HEAD") != BASE:
        raise ValueError("the Hermes checkout must be the supported official v0.23.1 commit")
    targets = {name: safe_target(root, name) for name in FILES}
    for name in targets:
        payload(name)
    git_dir = Path(git(root, "rev-parse", "--absolute-git-dir"))
    state = git_dir / "memory-core-native-host"
    if state.resolve(strict=False) != state:
        raise ValueError("the native host transaction directory is redirected")
    if operation == "check":
        return inspect(targets, read_receipt(state))
    with operation_lock(state):
        receipt = read_receipt(state)
        current = inspect(targets, receipt)
        running = receipt.get("status") == "running"
        if current in ("upstream", "native_existing") and operation == "revert" and not running:
            return current
        protect_index(root)
        if running and receipt["operation"] != operation:
            raise ValueError("finish the interrupted " + receipt["operation"] + " first")
        if running or current == "previous_distribution" or operation == "revert" and current == "installed":
            digest = sha256((PACKAGE / "manifest.json").read_bytes()).hexdigest()
            stage = receipt.get("stage", "")
            allowed_manifests = {digest, *(MANIFEST[key] for key, _ in UPGRADE_SNAPSHOTS if key in MANIFEST)}
            if receipt.get("manifest") not in allowed_manifests or not stage or Path(stage).name != stage:
                raise ValueError("this installation has no matching rollback receipt")
            transaction = state / stage
            baseline = receipt.get("baseline", "upstream")
            if baseline not in ("upstream", "production"):
                raise ValueError("unsupported rollback baseline")
        elif operation == "apply" and current in ("upstream", "native_existing"):
            stage = uuid.uuid4().hex
            transaction = state / stage
            baseline = "production" if current == "native_existing" else "upstream"
            snapshot(targets, transaction / baseline, baseline)
        else:
            return current
        if baseline == "upstream":
            for name, item in FILES.items():
                original = transaction / baseline / name
                if item["upstream"] is None or original.exists():
                    continue
                # A newer release can start managing another upstream file.
                # Add it to the existing rollback snapshot only after proving its bytes.
                if not any(manifest_key in MANIFEST and item["upstream"] == item.get(fingerprint_key)
                           for manifest_key, fingerprint_key in UPGRADE_SNAPSHOTS):
                    raise ValueError(f"missing rollback snapshot ({name})")
                upstream = subprocess.check_output(["git", "-C", str(root), "show", "HEAD:" + name])
                if fingerprint(upstream, name) != item["upstream"]:
                    raise ValueError(f"upstream rollback checksum mismatch ({name})")
                original.parent.mkdir(parents=True, exist_ok=True)
                with original.open("xb") as stream:
                    stream.write(upstream)
        save_receipt(state, stage, operation, "running", baseline)
        make_changes(targets, transaction, operation, baseline)
        save_receipt(state, stage, operation, "complete", baseline)
        return inspect(targets, {})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", required=True, type=Path)
    parser.add_argument("--action", choices=("check", "apply", "revert"), default="check")
    args = parser.parse_args()
    try:
        status = install(args.checkout, args.action)
    except (OSError, ValueError) as exc:
        print(f"Native Hermes host: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"status": status, "hermes_commit": BASE}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
