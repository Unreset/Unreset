"""Install one Cordis entry in the selected DSH home, preserving other YAML bytes."""
import codecs
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def install(root: Path, host: Path, role: str, python: Path, *, options=None):
    setup = root / "adapters" / "dsh" / "setup.py"
    subprocess.run([str(python), "-IB", "-X", "utf8", str(setup), str(host), role, json.dumps(options or {})], check=True)


def configure(host, role, options=None):
    from ruamel.yaml import YAML
    from ruamel.yaml.nodes import MappingNode, SequenceNode

    host.mkdir(parents=True, exist_ok=True)
    path = host / "cordis.patch.yml"
    raw = path.read_bytes() if path.exists() else b""
    old = raw.decode("utf-8-sig")
    nl = "\r\n" if "\r\n" in old else "\n"
    plugin = Path(__file__).with_name("plugin.mjs").resolve(strict=True)
    options = dict(options or {})
    old_root = Path(options.pop("_migrate_from", plugin.parents[2]))
    switch_from = options.pop("_switch_from", role)
    cutoff = options.pop("_role_switch_at", None)
    if cutoff is not None:
        options["role_switch_at"] = cutoff
    entry = {"id": "memory-core-dsh", "name": plugin.as_uri(),
             "config": {"python": sys.executable, "role": role, **(options or {})}}
    row = json.dumps(entry, ensure_ascii=False)
    addition = '{"insert": [' + row + ']}'
    yaml = YAML(typ="base", pure=True)
    tree = yaml.compose(old)

    def found(node):
        if isinstance(node, MappingNode):
            fields = {k.value: v for k, v in node.value if isinstance(k.value, str)}
            if getattr(fields.get("id"), "value", None) == entry["id"]:
                yield node, fields
            for _, child in node.value:
                yield from found(child)
        elif isinstance(node, SequenceNode):
            for child in node.value:
                yield from found(child)

    matches = list(found(tree))
    if tree and not isinstance(tree, SequenceNode):
        raise ValueError("Expected a DSH patch sequence in cordis.patch.yml")
    if matches:
        node, fields = matches[0]
        if (len(matches) != 1 or not node.flow_style or set(fields) != set(entry)
                or not fields["name"].value.endswith("/adapters/dsh/plugin.mjs")):
            raise ValueError("An unrelated DSH entry already uses memory-core-dsh")
        previous = json.loads(old[node.start_mark.index:node.end_mark.index])
        if (previous["config"].get("role") != switch_from or
                Path.from_uri(previous["name"]).resolve() != old_root / "adapters/dsh/plugin.mjs"):
            raise ValueError("DSH binding changed or migration was not approved")
        entry["config"] = {**previous["config"], **entry["config"]}
        row = json.dumps(entry, ensure_ascii=False)
        updated = old[:node.start_mark.index] + row + old[node.end_mark.index:]
    elif tree and tree.flow_style:
        index = tree.end_mark.index - 1
        # A leading comma after a trailing comma is invalid in flow YAML.
        comma = ", " if tree.value and not old[tree.value[-1].end_mark.index:index].lstrip().startswith(",") else ""
        updated = old[:index] + comma + addition + old[index:]
    else:
        index = tree.end_mark.index if tree else len(old)
        before, after = old[:index], old[index:]
        indent = " " * (tree.start_mark.column if tree else 0)
        updated = before + (nl if before and not before.endswith(("\r", "\n")) else "") + indent + "- " + addition + nl + after
    if len(list(found(yaml.compose(updated)))) != 1:
        raise ValueError("Could not verify DSH registration")
    if old == updated:
        return
    with tempfile.NamedTemporaryFile(dir=host, delete=False) as tmp:
        tmp.write((codecs.BOM_UTF8 if raw.startswith(codecs.BOM_UTF8) else b"") + updated.encode("utf-8"))
        tmp.flush()
        os.fsync(tmp.fileno())
    if (path.read_bytes() if path.exists() else b"") != raw:
        raise RuntimeError("DSH configuration changed during installation")
    os.replace(tmp.name, path)


if __name__ == "__main__":
    configure(Path(sys.argv[1]).resolve(), sys.argv[2], json.loads(sys.argv[3]) if len(sys.argv) > 3 else None)
