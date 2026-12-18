"""Keep the default workspace parallelism on shard 1 and serialize shard 2."""

import re
import shlex
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from tests.ci._gha_expr import render

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/js-tests.yml"


@pytest.mark.parametrize(
    ("shard", "expected"),
    [
        (1, ["just", "check-js-ci", "--shard", "1/2"]),
        (2, ["just", "check-js-ci", "--shard", "2/2", "--concurrency", "1"]),
    ],
    ids=["default-1/2", "serial-2/2"],
)
def test_workspace_check_arguments(shard, expected):
    workflow = YAML(typ="base").load(WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"]["check"]
    strategy = job["strategy"]
    matrix = strategy["matrix"]
    assert matrix == {"shard": ["1", "2"]}
    assert strategy["fail-fast"] == "false"

    (step,) = [s for s in job["steps"] if s.get("name") == "Run all workspace checks"]
    for scope in (job, step):
        assert "if" not in scope
        assert "continue-on-error" not in scope
    assert "shell" not in step

    context = {
        "matrix": {"shard": shard},
        "strategy": {"job-total": len(matrix["shard"])},
    }
    command = render(step["run"], context)
    # shlex splits words but does not enforce a single foreground command.
    assert re.fullmatch(r"[a-z0-9/'\" \t-]+", command), command
    assert shlex.split(command) == expected
