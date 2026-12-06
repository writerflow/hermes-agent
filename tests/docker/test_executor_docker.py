"""Task 9 (V-16, L2): the per-PR test executor and the pin test image, on real Docker.

Needs the image built by scripts/build_pin_test_image.sh and the pin commit in the tool
repository's object store (fetch the pin tag first). Shows these probes on the host that
runs them; it does not show kernel-escape safety.
"""
import json
import pwd
import os
import shutil
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import TOOL_ROOT, FakeProvider, PASSING_TEST
from patch_builder.executor import DockerExecutor
from patch_builder.listfile import load_list

pytestmark = pytest.mark.docker

PIN = load_list(TOOL_ROOT / "patches.yaml").pin.commit
IMAGE = f"hermes-pin-test:{PIN}"
PROBES = Path(__file__).parent / "probe"


def _docker_names(name):
    out = subprocess.run(["docker", "ps", "-a", "--filter", f"name=^{name}$", "--format", "{{.Names}}"],
                         capture_output=True, text=True, check=True).stdout
    return out.split()


@pytest.fixture(scope="module")
def pin_export(tmp_path_factory):
    """The pin's tree with the probe tests under tests/patch_probe/, as the builder would export it."""
    root = tmp_path_factory.mktemp("pin-export") / "export"
    root.mkdir()
    proc = subprocess.Popen(["git", "archive", "--format=tar", PIN], cwd=TOOL_ROOT, stdout=subprocess.PIPE)
    with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
        tar.extractall(root, filter="data")
    assert proc.wait() == 0, "the pin commit must be in the tool repository (fetch the pin tag)"
    probe_dir = root / "tests" / "patch_probe"
    probe_dir.mkdir()
    for p in PROBES.glob("test_probe_*.py"):
        shutil.copy(p, probe_dir / p.name)
    host_home = pwd.getpwuid(os.getuid()).pw_dir
    (probe_dir / "facts.json").write_text(json.dumps({"host_home": host_home}))
    return root


@pytest.fixture
def run_probe(pin_export, tmp_path):
    def run(*names, timeout=600, image=IMAGE, executor_class=DockerExecutor):
        name = f"patch-build-test-{os.getpid()}-{tmp_path.name[-20:]}".replace("_", "-")
        log = tmp_path / "probe.log"
        paths = [f"tests/patch_probe/{n}" for n in names]
        result = executor_class(image).run(pin_export, paths, timeout, log_path=log, name=name)
        return SimpleNamespace(exit=result.exit, timed_out=result.timed_out, category=result.category,
                               log_text=log.read_text() if log.exists() else "", container=name)
    return run


def test_passing_and_failing_controls(run_probe):
    ok = run_probe("test_probe_pass.py")
    assert (ok.exit, ok.category) == (0, "pass"), ok.log_text[-3000:]
    bad = run_probe("test_probe_fail.py")
    assert bad.exit not in (0, None) and bad.category == "failed", bad.log_text[-3000:]


def test_no_outbound_network_or_dns(run_probe):
    r = run_probe("test_probe_network.py")
    assert r.exit == 0, r.log_text[-3000:]


def test_host_home_absent(run_probe):
    r = run_probe("test_probe_home.py")
    assert r.exit == 0, r.log_text[-3000:]


def test_export_has_no_git_dir(run_probe):
    r = run_probe("test_probe_no_git.py")
    assert r.exit == 0, r.log_text[-3000:]


def test_lazy_installs_disabled_in_test_process(run_probe):
    r = run_probe("test_probe_lazy.py")
    assert r.exit == 0, r.log_text[-3000:]


def test_tests_import_the_exported_tree(run_probe):
    r = run_probe("test_probe_import.py")
    assert r.exit == 0, r.log_text[-3000:]


def test_container_runs_without_capabilities(run_probe):
    r = run_probe("test_probe_caps.py")
    assert r.exit == 0, r.log_text[-3000:]


def test_sleeping_test_killed_at_timeout(run_probe):
    r = run_probe("test_probe_sleep.py", timeout=30)
    assert r.timed_out is True
    assert r.category == "timeout"
    assert r.exit is None
    assert _docker_names(r.container) == []


def test_missing_image_is_a_category_not_a_pass(run_probe):
    r = run_probe("test_probe_pass.py", image="hermes-pin-test:" + "0" * 40)
    assert r.category == "image-missing"
    assert r.exit is None


def test_dependency_change_fixture_reported(fx):
    head = fx.make_pr(901, [{"pyproject.toml": "[project]\nname = 'dep'\n", "tests/test_dep.py": PASSING_TEST}])[-1]
    fx.write_list([fx.entry(901, head)])
    code = fx.run(provider=FakeProvider({901: fx.meta(901, head)}), executor=DockerExecutor(IMAGE))
    assert code == 2
    assert fx.last_report()["prs"][0]["category"] == "dependency-change"


def _without(*options):
    """A DockerExecutor with the named option pairs removed: the negative controls below."""
    class Loosened(DockerExecutor):
        def argv(self, export_dir, test_paths, name):
            argv = super().argv(export_dir, test_paths, name)
            for flag, value in options:
                i = argv.index(flag)
                assert argv[i + 1] == value
                del argv[i:i + 2]
            return argv
    return Loosened


def test_network_probe_fails_when_the_network_is_allowed(run_probe):
    r = run_probe("test_probe_network.py", executor_class=_without(("--network", "none")))
    assert r.exit not in (0, None), r.log_text[-3000:]
    assert "FAILED tests/patch_probe/test_probe_network.py::test_no_dns" in r.log_text
    assert "FAILED tests/patch_probe/test_probe_network.py::test_no_outbound_connection" in r.log_text


def test_capability_probe_fails_without_cap_drop(run_probe):
    r = run_probe("test_probe_caps.py", executor_class=_without(("--cap-drop", "ALL")))
    assert r.exit not in (0, None), r.log_text[-3000:]
    assert "FAILED tests/patch_probe/test_probe_caps.py::test_no_capabilities" in r.log_text
