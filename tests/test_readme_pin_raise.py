"""Task 10 (V-27, L1 half): the README's pin-raise commands work on a fixture remote.

`COMMANDS` holds the README's "Raising the pin" commands as data. One test checks the README
still says exactly these; the other runs them on a fixture with only the fixture paths
substituted. A README edit that changes a command fails the first test.
"""
import json
import re
import shlex
import subprocess
import sys

import yaml

from conftest import TOOL_ROOT, FakeProvider, git

COMMANDS = [
    "git fetch upstream refs/tags/<new-tag>:refs/tags/<new-tag>",
    "git rev-parse '<new-tag>^{commit}'",
    ".venv/bin/python scripts/build_patch_branch.py build --list patches.yaml --destination refs/heads/patched/<new-tag> "
    "--report-root ~/.cache/hermes-patch-builds",
    ".venv/bin/python scripts/build_patch_branch.py verify --list patches.yaml --ref refs/heads/patched/<new-tag>",
]

PIN_FIELDS = {"tag", "commit", "decided_by", "decided_on", "reference"}


def _section(text: str, heading: str) -> str:
    m = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", text, re.S | re.M)
    assert m, f"README has no '## {heading}' section"
    return m.group(1)


def _blocks(section: str, lang: str) -> list[str]:
    return re.findall(rf"^```{lang}\n(.*?)^```", section, re.S | re.M)


def readme_commands() -> list[str]:
    section = _section((TOOL_ROOT / "README.md").read_text(), "Raising the pin")
    commands = []
    for block in _blocks(section, "sh"):
        for line in block.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                commands.append(line)
    return commands


def test_readme_names_pin_raise_steps():
    assert readme_commands() == COMMANDS
    section = _section((TOOL_ROOT / "README.md").read_text(), "Raising the pin")
    [snippet] = _blocks(section, "yaml")
    pin = yaml.safe_load(snippet)["pin"]
    assert set(pin) == PIN_FIELDS
    assert pin["decided_by"] == "Seth"


def _substitute(cmd: str, fx, new_tag: str) -> list[str]:
    cmd = cmd.replace("<new-tag>", new_tag)
    cmd = cmd.replace("~/.cache/hermes-patch-builds", str(fx.report_root))
    argv = shlex.split(cmd)
    if argv[:2] == [".venv/bin/python", "scripts/build_patch_branch.py"]:
        argv = [sys.executable, str(TOOL_ROOT / "scripts" / "build_patch_branch.py")] + [
            str(fx.list_path) if a == "patches.yaml" else a for a in argv[2:]
        ]
        argv += ["--live-install", str(fx.sentinel.live_install), "--live-root", str(fx.sentinel.live_root)]
    return argv


def test_pin_raise_on_fixture_remote(fx, executor):
    # Today: built at v1.0.
    fx.write_list([])
    assert fx.run(provider=FakeProvider(), executor=executor) == 0
    # Upstream releases v1.1.
    [new_commit] = fx.commit_on(fx.pin, [{"src/release.txt": "v1.1\n"}], "release 1.1")
    git(fx.author, "tag", "-a", "v1.1", "-m", "v1.1", new_commit)
    git(fx.author, "push", "-q", str(fx.upstream), "refs/tags/v1.1")

    fetch, peel, build, verify = (_substitute(c, fx, "v1.1") for c in COMMANDS)
    subprocess.run(fetch, cwd=fx.clone, check=True)
    peeled = subprocess.run(peel, cwd=fx.clone, check=True, capture_output=True, text=True).stdout.strip()
    assert peeled == new_commit

    # The documented edit: Seth's decision first, then tag, commit and the record together.
    data = yaml.safe_load(fx.list_path.read_text())
    data["pin"] = {"tag": "v1.1", "commit": peeled, "decided_by": "Seth", "decided_on": "2026-12-06",
                   "reference": "fixture: Seth's pin decision for v1.1"}
    fx.list_path.write_text(yaml.safe_dump(data, sort_keys=False))

    proc = subprocess.run(build, cwd=fx.clone, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = json.loads((fx.reports()[-1] / "report.json").read_text())
    assert report["status"] == "succeeded"
    assert report["pin"]["tag"] == "v1.1"
    assert fx.dest("refs/heads/patched/v1.1") == new_commit
    proc = subprocess.run(verify, cwd=fx.clone, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
