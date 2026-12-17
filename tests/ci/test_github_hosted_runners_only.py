"""Every workflow job runs on a standard GitHub-hosted runner (OPS-620 / WRI-2402).

Third-party (Blacksmith) runners and GitHub larger-runner labels are not used on this
branch: a job that names one waits for a runner that does not exist and never starts.

Three views of the same rule, so a label cannot hide in an expression:
  * the parsed ``runs-on`` of every job, including quoted literals inside ``${{ }}``
    and the matrix / input values the expression reads;
  * the raw text of each workflow file, comment lines excluded;
  * the third-party actions that only work on those runners.
"""
import re
from pathlib import Path

import pytest
from ruamel.yaml import YAML

ROOT = Path(__file__).resolve().parents[2]
FILES = sorted([*(ROOT / ".github/workflows").glob("*.y*ml"), *ROOT.glob("evals/**/workflow.yml")])
ALLOWED = {"ubuntu-latest", "ubuntu-24.04", "ubuntu-24.04-arm", "windows-latest", "windows-11-arm",
           "macos-latest", "macos-15"}
FORBIDDEN_TEXT = re.compile(r"blacksmith|windows-latest-[0-9]+-", re.IGNORECASE)
QUOTED = re.compile(r"'([^']*)'")
_OPERAND = r"(?:'[^']*'|\b(?:matrix|inputs|github|vars|needs)(?:\.[A-Za-z_][\w-]*)+)"
COMPARISON = re.compile(rf"{_OPERAND}\s*[=!]=\s*{_OPERAND}")
REF = re.compile(r"\b(matrix|inputs)((?:\.[A-Za-z_][\w-]*)+)")


def load(path: Path) -> dict:
    return YAML(typ="base").load(path.read_text(encoding="utf-8")) or {}


def scalars(node):
    """Every string leaf under node (list, mapping or scalar)."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, list):
        for item in node:
            yield from scalars(item)
    elif isinstance(node, dict):
        for item in node.values():
            yield from scalars(item)


def descend(node, path):
    """Values reached by following path through dicts, fanning out over lists."""
    if not path:
        yield from scalars(node)
    elif isinstance(node, list):
        for item in node:
            yield from descend(item, path)
    elif isinstance(node, dict) and path[0] in node:
        yield from descend(node[path[0]], path[1:])


def matrix_values(job: dict, path: list[str]):
    matrix = (job.get("strategy") or {}).get("matrix")
    if not isinstance(matrix, dict):
        return
    yield from descend(matrix, path)
    for key in ("include", "exclude"):
        entries = matrix.get(key)
        if isinstance(entries, list):
            yield from descend(entries, path)


def runner_values(doc: dict, job: dict):
    runs_on = job.get("runs-on")
    if runs_on is None:
        return  # reusable-workflow caller: the callee carries the runner
    if isinstance(runs_on, dict):  # group: / labels:
        yield from scalars(runs_on)
        return
    for literal in scalars(runs_on):
        if "${{" not in literal:
            yield literal
            continue
        # A comparison (`matrix.cell == 'x'`) chooses a branch; its operands are not runners.
        literal = COMPARISON.sub(" ", literal)
        yield from QUOTED.findall(literal)
        for kind, tail in REF.findall(literal):
            path = tail.strip(".").split(".")
            if kind == "matrix":
                for value in matrix_values(job, path):
                    # a matrix entry may itself be `${{ vars.X || 'literal' }}`
                    yield from QUOTED.findall(COMPARISON.sub(" ", value)) if "${{" in value else [value]
            elif path[0] != "runner" or len(path) != 1:
                continue
            else:
                spec = ((doc.get("on") or {}).get("workflow_call") or {}).get("inputs") or {}
                default = (spec.get("runner") or {}).get("default")
                if default is not None:
                    yield default


def collect(path: Path):
    doc = load(path)
    for name, job in (doc.get("jobs") or {}).items():
        for value in runner_values(doc, job):
            yield name, value


def live_lines(path: Path):
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.lstrip().startswith("#"):
            yield number, line


IDS = [str(p.relative_to(ROOT)) for p in FILES]


def test_the_scan_sees_the_workflows():
    assert len(FILES) >= 50
    # A parser that silently collects nothing would make the allowlist test vacuous.
    seen = {value for path in FILES for _job, value in collect(path)}
    assert seen >= {"ubuntu-latest", "windows-latest", "windows-11-arm", "macos-latest", "macos-15",
                    "ubuntu-24.04-arm"}, seen


@pytest.mark.parametrize("path", FILES, ids=IDS)
def test_every_runner_value_is_a_standard_hosted_runner(path):
    bad = sorted({(job, value) for job, value in collect(path) if value not in ALLOWED})
    assert not bad, f"not in the hosted-runner allowlist {sorted(ALLOWED)}: {bad}"


@pytest.mark.parametrize("path", FILES, ids=IDS)
def test_no_third_party_or_larger_runner_label_in_the_raw_text(path):
    hits = [(n, line.strip()) for n, line in live_lines(path) if FORBIDDEN_TEXT.search(line)]
    assert not hits, f"third-party or larger-runner label: {hits}"


@pytest.mark.parametrize("path", FILES, ids=IDS)
def test_no_blacksmith_actions(path):
    hits = [(n, line.strip()) for n, line in live_lines(path) if re.search(r"uses:\s*useblacksmith/", line)]
    assert not hits, f"Blacksmith action: {hits}"


def test_the_actionlint_runner_label_config_is_gone():
    # It existed only to declare the Blacksmith labels to actionlint.
    assert not (ROOT / ".github/actionlint.yaml").exists()
