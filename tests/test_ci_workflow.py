"""D3-A3: the patch-tools CI workflow stays minimal and read-only.

The test parses the workflow YAML and checks the properties the plan names.
It reads the workflow path from PATCH_TOOLS_WORKFLOW, or defaults to the
repository copy next to this test.
"""
import os
import re
from pathlib import Path

import yaml

DEFAULT = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "patch-tools-ci.yml"
WORKFLOW = Path(os.environ.get("PATCH_TOOLS_WORKFLOW", str(DEFAULT)))

ALLOWED_JOBS = {"unit", "executor-docker"}
PINNED_USES = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$")


def _load():
    text = WORKFLOW.read_text(encoding="utf-8")
    # PyYAML reads the bare key `on` as the boolean True.
    data = yaml.safe_load(text)
    triggers = data.get("on", data.get(True))
    return text, data, triggers


def test_ci_workflow_stays_minimal():
    text, data, triggers = _load()

    assert set(triggers) == {"push", "pull_request"}
    for name in ("push", "pull_request"):
        assert triggers[name] == {"branches": ["patch-tools"]}, name

    assert data["permissions"] == {"contents": "read"}

    for forbidden in ("pull_request_target", "workflow_run", "secrets.", "${{ github.event."):
        assert forbidden not in text, forbidden

    jobs = data["jobs"]
    assert "unit" in jobs
    assert set(jobs) <= ALLOWED_JOBS
    for job_name, job in jobs.items():
        assert "permissions" not in job, f"{job_name} widens permissions"
        assert job["runs-on"] == "ubuntu-24.04"
        assert isinstance(job.get("timeout-minutes"), int)
        for step in job["steps"]:
            if "uses" in step:
                assert PINNED_USES.match(step["uses"]), step["uses"]
                if step["uses"].startswith("actions/checkout@"):
                    assert step.get("with", {}).get("persist-credentials") is False, job_name

    unit = jobs["unit"]
    assert unit["timeout-minutes"] == 15
    run_steps = [s["run"] for s in unit["steps"] if "run" in s]
    assert len(run_steps) == 1
    assert "requirements-dev.txt" in run_steps[0]
    assert '-m "not docker"' in run_steps[0]


def test_executor_docker_job_builds_the_pin_image_and_runs_docker_tests():
    text, data, _ = _load()
    job = data["jobs"]["executor-docker"]
    runs = "\n".join(s["run"] for s in job["steps"] if "run" in s)
    assert "scripts/build_pin_test_image.sh" in runs
    assert "-m docker tests/docker" in runs
    assert "NousResearch/hermes-agent" in runs
    assert "docker push" not in runs and "docker login" not in runs
