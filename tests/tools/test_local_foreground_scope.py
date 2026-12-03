"""Foreground terminal commands run in their own capped ``hermes-worker-fg-*`` systemd scope.

On a managed MacPro worker every foreground command (``./gradlew test``, ``vitest``) is a child of
the worker process, so no systemd limit reaches the build fan-out. Behind
``terminal.foreground_scope.enabled`` (default off) the terminal tool's foreground command starts in
its own transient scope whose limits come from systemd drop-ins.

Gate rule for this file: no test patches an identity gate (``foreground_scope_host``,
``_is_supervised_gateway_process``, ``is_worker_process``, ``is_supervised_gateway_launch``,
``get_running_pid``). Host shapes are built from what the real gate reads: environment variables,
the real ``gateway.pid`` / runtime-lock writers in a temp ``HERMES_HOME``, and the module flag a
successful worker adopt sets. Host capability (the systemd-run probe) is seeded through its own
cache, not by replacing the function. ``test_gate_patch_guard`` enforces the rule.
"""
from __future__ import annotations

import ast
import fnmatch
import glob
from typing import cast

from gateway import systemd_scope
from terminal_backends import local as local_env
from terminal_backends import process_registry
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import textwrap
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.waiting import wait_until
from tools import foreground_scope as fs
from terminal_backends import process_registry as pr
from terminal_backends.local import LocalEnvironment

pytestmark = pytest.mark.spawns_gateway_lookalike  # host shapes run real `gateway run` lookalike holders

REPO_ROOT = Path(__file__).resolve().parents[2]
GATE_NAMES = (
    "foreground_scope_host",
    "_is_supervised_gateway_process",
    "is_worker_process",
    "is_supervised_gateway_launch",
    "get_running_pid",
)
D6_PROPERTIES = ("MemoryHigh=5G", "MemorySwapMax=2G", "TasksMax=4096", "CPUQuota=800%", "CPUWeight=50")


# --------------------------------------------------------------------------- stub systemd-run
@dataclass
class Call:
    argv: list[str]
    env: dict[str, str]

    @property
    def properties(self) -> list[str]:
        return [self.argv[i + 1] for i, a in enumerate(self.argv[:-1]) if a == "--property"]

    @property
    def unit(self) -> str:
        return self.argv[self.argv.index("--unit") + 1]

    @property
    def command(self) -> list[str]:
        return self.argv[self.argv.index("--") + 1:]


class SystemdStub:
    """A ``systemd-run`` on PATH that records argv and environment, then behaves per ``mode``."""

    SCRIPTS = {
        # run the wrapped command in place, as the real --scope mode does
        "passthrough": 'exec "${args[@]:$((sep+1))}"',
        # the bus is gone: the wrapper fails before the command could start
        "no_bus": 'echo "Failed to connect to bus: No such file or directory" >&2; exit 1',
        # the command did run, and the wrapper still reports failure
        "ran_then_fail": '"${args[@]:$((sep+1))}"; exit 1',
    }

    def __init__(self, root: Path, mode: str = "passthrough", *, real: str | None = None):
        self.root = root
        self.records = root / "calls"
        self.records.mkdir(parents=True)
        self.extra = root / "extra_properties"
        body = self.SCRIPTS[mode]
        if real is not None:  # inject extra --property values, then hand over to the real systemd-run
            body = (
                f'pre=("${{args[@]:0:$sep}}"); '
                f"if [ -f '{self.extra}' ]; then "
                f"while IFS= read -r p; do pre+=(--property \"$p\"); done < '{self.extra}'; fi; "
                f"exec '{real}' \"${{pre[@]}}\" -- \"${{args[@]:$((sep+1))}}\""
            )
        script = textwrap.dedent(f"""\
            #!/usr/bin/env bash
            printf '%s\\0' "$@" > '{self.records}'/$$.argv
            env -0 > '{self.records}'/$$.env
            args=("$@"); sep=0
            for i in "${{!args[@]}}"; do [ "${{args[$i]}}" = "--" ] && {{ sep=$i; break; }}; done
            {body}
        """)
        path = root / "bin" / "systemd-run"
        path.parent.mkdir()
        path.write_text(script)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        self.bindir = path.parent

    def set_extra_properties(self, *props: str) -> None:
        self.extra.write_text("\n".join(props) + "\n")

    def calls(self) -> list[Call]:
        out = []
        for argv_file in sorted(self.records.glob("*.argv"), key=lambda p: p.stat().st_mtime_ns):
            argv = argv_file.read_bytes().decode().split("\0")[:-1]
            env_raw = argv_file.with_suffix(".env").read_bytes().decode(errors="replace").split("\0")
            env = dict(item.split("=", 1) for item in env_raw if "=" in item)
            out.append(Call(argv, env))
        return out

    def wait_for_call(self) -> Call:
        """The one recorded call, once the stub has written it (it records after the launch returns)."""
        def recorded() -> list[Call]:
            try:
                found = self.calls()
            except FileNotFoundError:  # argv written, env not yet
                return []
            return found if found and all(c.env for c in found) else []

        (call,) = wait_until(recorded, timeout=10, what="the systemd-run stub's record")
        return call


@pytest.fixture()
def stub_factory(tmp_path, monkeypatch):
    """``stub_factory(mode)`` puts a recording ``systemd-run`` first on PATH and reports the probe as up."""
    made = []

    def make(mode: str = "passthrough", *, real: str | None = None) -> SystemdStub:
        stub = SystemdStub(tmp_path / f"stub{len(made)}", mode, real=real)
        made.append(stub)
        monkeypatch.setenv("PATH", f"{stub.bindir}{os.pathsep}{os.environ['PATH']}")
        # Host capability, not identity: seed the probe's own cache instead of replacing the probe.
        monkeypatch.setattr(systemd_scope, "_SYSTEMD_SCOPE_AVAILABLE", True)
        monkeypatch.setattr(systemd_scope, "_SYSTEMD_SCOPE_PROBED_AT", time.monotonic())
        return stub

    return make


@pytest.fixture()
def stub(stub_factory) -> SystemdStub:
    return stub_factory("passthrough")


@pytest.fixture()
def real_systemd_stub(stub_factory, monkeypatch):
    """Recording shim in front of the REAL systemd-run (extra properties injectable); skips without a user bus."""
    real = shutil.which("systemd-run")
    if real is None:
        pytest.skip("systemd-run not installed")
    made = stub_factory("passthrough", real=real)
    monkeypatch.setattr(systemd_scope, "_SYSTEMD_SCOPE_AVAILABLE", None)  # probe for real, through the shim
    if not pr._systemd_run_user_scope_available():
        pytest.skip("no systemd user bus for transient scopes")
    shutil.rmtree(made.records)  # the probe's own call is not part of any test
    made.records.mkdir()
    return made


# --------------------------------------------------------------------------- host shapes
_SUPERVISED_ENV = {"_HERMES_GATEWAY": "1", "HERMES_SUPERVISED_CHILD": "1", "INVOCATION_ID": "x"}


def _set_supervised_env(monkeypatch) -> None:
    for key, value in _SUPERVISED_ENV.items():
        monkeypatch.setenv(key, value)


def _clear_supervised_env(monkeypatch) -> None:
    for key in (*_SUPERVISED_ENV, "HERMES_GATEWAY_SUPERVISOR"):
        monkeypatch.delenv(key, raising=False)


_GATEWAY_PROLOGUE = '''
import json, os, sys, time
sys.path.insert(0, {root!r})
from gateway import status
if not status.acquire_gateway_runtime_lock():
    sys.exit("could not acquire gateway.lock")
status.write_pid_file()
from terminal_backends import process_registry as pr
from gateway import systemd_scope
systemd_scope._SYSTEMD_SCOPE_AVAILABLE = True
systemd_scope._SYSTEMD_SCOPE_PROBED_AT = time.monotonic()
'''


def _gateway_script(tmp_path: Path, body: str) -> Path:
    """A script that IS a live gateway to the real identity code: it runs as ``<script> gateway run`` and holds
    the real runtime lock and gateway.pid, as the existing strict-identity tests do."""
    script = tmp_path / "gwbin" / "hermes"
    script.parent.mkdir(exist_ok=True)
    script.write_text(_GATEWAY_PROLOGUE.format(root=str(REPO_ROOT)) + textwrap.dedent(body))
    return script


def _gateway_env() -> dict[str, str]:
    return {**os.environ, **_SUPERVISED_ENV}


def run_as_gateway(tmp_path: Path, body: str) -> dict:
    """Run ``body`` inside a live-gateway-shaped process; its last stdout line is a JSON result."""
    done = subprocess.run([sys.executable, str(_gateway_script(tmp_path, body)), "gateway", "run"],
                          env=_gateway_env(), capture_output=True, text=True, timeout=180, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


@pytest.fixture()
def foreign_gateway(tmp_path):
    """A live gateway in ANOTHER process (the worker's view of it), through the real lock and pid writers."""
    body = "print('ready', flush=True)\nsys.stdin.read()\n"
    proc = subprocess.Popen([sys.executable, str(_gateway_script(tmp_path, body)), "gateway", "run"],
                            env=_gateway_env(), text=True,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        assert proc.stdout.readline().strip() == "ready", proc.stderr.read()
        yield proc
    finally:
        proc.stdin.close()
        proc.wait(timeout=30)


@pytest.fixture()
def worker_host(monkeypatch, foreign_gateway):
    """Managed worker: supervised env, the gateway is another pid, this interpreter adopted (flag set)."""
    _set_supervised_env(monkeypatch)
    monkeypatch.setattr("agent.runtime_session_store._worker_process", True)
    return foreign_gateway


@pytest.fixture()
def cli_host(monkeypatch):
    _clear_supervised_env(monkeypatch)
    monkeypatch.setattr("agent.runtime_session_store._worker_process", False)


@pytest.fixture()
def descendant_cli_host(monkeypatch, foreign_gateway):
    """A ``hermes`` CLI started inside a build: it inherited the worker's env but never adopted."""
    _set_supervised_env(monkeypatch)
    monkeypatch.setattr("agent.runtime_session_store._worker_process", False)


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=60, check=False,
                          env=pr.systemd_user_bus_env())


@pytest.fixture()
def fg_config(tmp_path):
    """``fg_config(enabled=True, gradle_daemon=None)`` writes the profile config.yaml the real reader sees."""
    from hermes_constants import get_hermes_home

    def write(enabled: bool = True, gradle_daemon: str | None = None, raw: str | None = None, **extra) -> None:
        section: dict = {"enabled": enabled, **extra}
        if gradle_daemon is not None:
            section["gradle_daemon"] = gradle_daemon
        lines = ["terminal:", "  foreground_scope:"]
        lines += [f"    {key}: {json.dumps(value)}" for key, value in section.items()]  # JSON scalars are YAML
        (get_hermes_home() / "config.yaml").write_text(raw if raw is not None else "\n".join(lines) + "\n")

    return write


@pytest.fixture()
def make_env(monkeypatch, tmp_path):
    envs = []

    def make(**kwargs) -> LocalEnvironment:
        kwargs.setdefault("cwd", str(tmp_path))
        kwargs.setdefault("timeout", 60)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(LocalEnvironment, "init_session", lambda self, *a, **k: None)
            env = LocalEnvironment(**kwargs)
        envs.append(env)
        return env

    yield make
    for env in envs:
        env.cleanup()


# --------------------------------------------------------------------------- T0: the gate, unpatched
@pytest.mark.platforms("linux")
class TestGate:
    def test_worker_shape_passes_gate(self, worker_host):
        assert fs.foreground_scope_host() is True

    def test_gateway_shape_passes_gate(self, tmp_path):
        out = run_as_gateway(tmp_path, """
            import tools.foreground_scope as fs
            print(json.dumps({"host": fs.foreground_scope_host(), "r0": pr._is_supervised_gateway_process()}))
        """)
        assert out == {"host": True, "r0": True}

    def test_cli_shapes_fail_gate(self, cli_host, monkeypatch, foreign_gateway):
        assert fs.foreground_scope_host() is False
        _set_supervised_env(monkeypatch)  # descendant CLI: inherited env, another pid owns the gateway, no adopt
        assert fs.foreground_scope_host() is False

    def test_r0_gate_is_false_in_worker_shape(self, worker_host):
        """Pins the premise of the gate design: the gateway-identity test alone is false inside a worker."""
        assert pr._is_supervised_gateway_process() is False


def _gate_patch_violations(source: str) -> list[str]:
    """Calls that patch an identity gate: ``monkeypatch.setattr``/``patch``/``patch.object``/``patch.multiple``/
    ``patch.dict`` or ``mock.patch...`` naming a gate, by string target, attribute or keyword."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        callee = ast.unparse(node.func)
        if not (callee.endswith("setattr") or "patch" in callee):
            continue
        text = ast.unparse(node)
        found.extend(f"{callee}: {name}" for name in GATE_NAMES if name in text)
    return found


class TestGatePatchGuard:
    def test_gate_patch_guard(self):
        violations = _gate_patch_violations(Path(__file__).read_text())
        assert not violations, f"tests must build host shapes, not patch the gate: {violations}"

    @pytest.mark.parametrize("snippet", [
        'monkeypatch.setattr("tools.process_registry._is_supervised_gateway_process", lambda: True)',
        'monkeypatch.setattr(pr, "is_worker_process", lambda: True)',
        'patch("tools.foreground_scope.foreground_scope_host", return_value=True)',
        'patch.object(fs, "foreground_scope_host", return_value=True)',
        'with mock.patch.object(restart, "is_supervised_gateway_launch"): pass',
        'monkeypatch.setattr("gateway.status.get_running_pid", lambda **k: 1)',
        'patch.multiple(pr, is_worker_process=lambda: True)',
    ])
    def test_guard_catches_each_patch_form(self, snippet):
        assert _gate_patch_violations(snippet)

    @pytest.mark.parametrize("snippet", [
        'monkeypatch.setattr(systemd_scope, "_SYSTEMD_SCOPE_AVAILABLE", True)',
        'monkeypatch.setattr("agent.runtime_session_store._worker_process", True)',
        'assert fs.foreground_scope_host() is True',
    ])
    def test_guard_allows_host_shape_and_capability_seeding(self, snippet):
        assert not _gate_patch_violations(snippet)


# --------------------------------------------------------------------------- T1: tracer
@pytest.mark.platforms("linux")
class TestScopedCommand:
    def _assert_scoped(self, stub, result):
        assert result["returncode"] == 0, result
        assert "hi" in result["output"]
        (call,) = stub.calls()
        assert call.argv[:3] == ["--user", "--scope", "--quiet"]  # recorded argv excludes the binary itself
        assert call.unit.startswith("hermes-worker-fg-")
        assert "--collect" in call.argv
        assert call.properties == ["MemoryAccounting=yes"]
        assert call.command[-2] == "-c", call.command  # <bash> [-l] -c <wrapped>

    def test_worker_command_is_scoped(self, worker_host, fg_config, stub, make_env):
        fg_config()
        self._assert_scoped(stub, make_env().execute("echo hi", resource_scope=True))

    def test_gateway_command_is_scoped(self, fg_config, stub, tmp_path):
        fg_config()
        result = run_as_gateway(tmp_path, f"""
            from terminal_backends.local import LocalEnvironment
            LocalEnvironment.init_session = lambda self, *a, **k: None
            env = LocalEnvironment(cwd={str(tmp_path)!r}, timeout=60)
            r = env.execute("echo hi", resource_scope=True)
            print(json.dumps({{"returncode": r["returncode"], "output": r["output"]}}))
        """)
        self._assert_scoped(stub, result)

    def test_cli_commands_are_not_scoped(self, cli_host, fg_config, stub, make_env, monkeypatch, foreign_gateway):
        fg_config()
        env = make_env()
        assert env.execute("echo hi", resource_scope=True)["returncode"] == 0
        _set_supervised_env(monkeypatch)  # descendant CLI
        assert env.execute("echo hi", resource_scope=True)["returncode"] == 0
        assert stub.calls() == []

    def test_unit_name_carries_the_card_prefix(self, worker_host, fg_config, stub, make_env, monkeypatch):
        fg_config()
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_ad1ebdaa")
        make_env().execute("echo hi", resource_scope=True)
        make_env().execute("echo hi", resource_scope=True)
        first, second = stub.calls()
        assert re.fullmatch(r"hermes-worker-fg-t_ad1ebd-[0-9a-f]{8}", first.unit), first.unit
        assert first.unit != second.unit

    def test_real_scope_cgroup(self, worker_host, fg_config, real_systemd_stub, make_env):
        fg_config()
        result = make_env().execute("cat /proc/self/cgroup", resource_scope=True)
        assert "hermes-worker-fg-" in result["output"], result


# --------------------------------------------------------------------------- T2: only the terminal tool opts in
@pytest.mark.platforms("linux")
class TestOnlyTheTerminalToolOptsIn:
    @pytest.fixture()
    def local_terminal(self, tmp_path, monkeypatch):
        from terminal_backends.lifecycle import cleanup_vm
        monkeypatch.setenv("TERMINAL_ENV", "local")
        monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
        task = f"fg-scope-{os.getpid()}"
        yield task
        cleanup_vm(task)

    def test_terminal_tool_foreground_is_scoped(self, worker_host, fg_config, stub, local_terminal):
        from tools.terminal_tool import terminal_tool
        fg_config()
        out = json.loads(terminal_tool(command="echo hi", task_id=local_terminal))
        assert out["exit_code"] == 0, out
        assert [c.unit.startswith("hermes-worker-fg-") for c in stub.calls()] == [True]

    def test_control_plane_command_is_not_scoped(self, worker_host, fg_config, stub, local_terminal):
        from tools.terminal_tool import terminal_tool
        fg_config()
        out = json.loads(terminal_tool(command="echo hi", task_id=local_terminal, _host_local=True))
        assert out["exit_code"] == 0, out
        assert stub.calls() == []

    def test_session_bootstrap_probes_and_plain_execute_are_not_scoped(self, worker_host, fg_config, stub, tmp_path):
        fg_config()
        env = LocalEnvironment(cwd=str(tmp_path), timeout=60)  # real init_session snapshot bootstrap
        try:
            assert env.execute("echo hi")["returncode"] == 0  # file operations, RPC and log reads
            assert env._run_bash("sudo -n true", timeout=30).wait(timeout=30) is not None  # capability probe
        finally:
            env.cleanup()
        assert stub.calls() == []

    def test_background_command_is_left_alone(self, worker_host, fg_config, stub, tmp_path):
        """Scoping background commands started from a worker is a separate follow-up."""
        fg_config()
        session = pr.process_registry.spawn_local("sleep 30", cwd=str(tmp_path))
        try:
            assert not [c for c in stub.calls() if c.unit.startswith("hermes-worker-fg-")]
        finally:
            pr.process_registry.kill_process(session.id)

    def test_backend_without_scope_support_never_receives_the_keyword(self, tmp_path):
        from terminal_backends.environment import BaseEnvironment

        class OldSignature(BaseEnvironment):
            seen: list[str] = []

            def __init__(self):
                super().__init__(cwd=str(tmp_path), timeout=30)

            def _run_bash(self, cmd_string, *, login=False, timeout=120, stdin_data=None):
                OldSignature.seen.append(cmd_string)
                return subprocess.Popen(["bash", "-c", cmd_string], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        stdin=subprocess.DEVNULL, text=True)

            def cleanup(self):
                pass

            def init_session(self, *a, **k):
                self._snapshot_ready = False

        env = OldSignature()
        assert env.execute("echo hi", resource_scope=True)["returncode"] == 0
        assert BaseEnvironment.supports_resource_scope is False
        assert LocalEnvironment.supports_resource_scope is True


# --------------------------------------------------------------------------- T3: property set and limits
@pytest.mark.platforms("linux")
class TestPropertySet:
    def test_argv_property_set_is_exactly_accounting(self, worker_host, fg_config, stub, make_env):
        fg_config()
        make_env().execute("echo hi", resource_scope=True)
        (call,) = stub.calls()
        assert call.properties == ["MemoryAccounting=yes"]
        for limit in ("MemoryMax", "MemoryHigh", "CPUQuota", "TasksMax", "MemorySwapMax"):
            assert not any(limit in element for element in call.argv), (limit, call.argv)

    def test_no_memory_max_code_path(self, worker_host, stub, fg_config, make_env):
        """A leftover ``memory_max_mb`` key is ignored: no MemoryMax reaches the scope, however configured."""
        fg_config(memory_max_mb=4096)
        make_env().execute("echo hi", resource_scope=True)
        (call,) = stub.calls()
        assert not any("MemoryMax" in element for element in call.argv), call.argv
        assert not hasattr(fs, "_foreground_memory_max_bytes")

    def test_real_scope_property_set(self, worker_host, fg_config, real_systemd_stub, make_env):
        fg_config()
        real_systemd_stub.set_extra_properties(*D6_PROPERTIES)
        env = make_env()
        out = env.execute(
            "systemctl --user show \"$(basename $(cut -d: -f3 /proc/self/cgroup))\" "
            "-p MemoryHigh -p MemorySwapMax -p MemoryMax -p TasksMax -p CPUQuotaPerSecUSec -p CPUWeight",
            resource_scope=True)["output"]
        shown = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        assert shown["MemoryHigh"] == str(5 * 1024 ** 3), out
        assert shown["MemorySwapMax"] == str(2 * 1024 ** 3), out
        assert shown["TasksMax"] == "4096", out
        assert shown["CPUQuotaPerSecUSec"] == "8s", out
        assert shown["CPUWeight"] == "50", out
        assert shown["MemoryMax"] == "infinity", out

    def test_real_tasksmax_fails_the_fork_not_waits(self, worker_host, fg_config, real_systemd_stub, make_env):
        fg_config()
        real_systemd_stub.set_extra_properties("TasksMax=20")
        result = make_env(timeout=120).execute(
            "for i in $(seq 60); do sleep 30 & done; wait", resource_scope=True, timeout=120)
        assert "Resource temporarily unavailable" in result["output"], result
        assert result["returncode"] != 0, result

    def test_real_cpuquota_throttles_not_fails(self, worker_host, fg_config, real_systemd_stub, make_env):
        fg_config()
        real_systemd_stub.set_extra_properties("CPUQuota=100%")
        burn = "timeout 2 sh -c 'while :; do :; done'"
        result = make_env().execute(
            f"TIMEFORMAT=%U; time {{ for i in 1 2 3 4; do {burn} & done; wait; }}; echo done", resource_scope=True)
        user_seconds = float(next(line for line in result["output"].splitlines() if re.fullmatch(r"\d+\.\d+", line)))
        assert user_seconds <= 2.5, result  # four loops would burn ~8 s unthrottled


# --------------------------------------------------------------------------- T4: kill, timeout, yield
@pytest.mark.platforms("linux")
class TestScopeLifecycle:
    def _spy_stop(self, monkeypatch, result=True):
        stopped: list[str] = []
        real = systemd_scope._stop_systemd_unit
        monkeypatch.setattr(systemd_scope, "_stop_systemd_unit",
                            lambda unit: stopped.append(unit) or (real(unit) if result is None else result))
        return stopped

    @pytest.mark.live_system_guard_bypass  # stops its own hermes-worker-fg scope, named at run time
    def test_timeout_stops_the_whole_scope(self, worker_host, fg_config, real_systemd_stub, make_env, monkeypatch):
        fg_config()
        stopped = self._spy_stop(monkeypatch, result=None)
        result = make_env().execute("sleep 30 & setsid sleep 30 & wait", resource_scope=True, timeout=1)
        assert result["returncode"] == 124, result
        (call,) = real_systemd_stub.calls()
        assert stopped == [f"{call.unit}.scope"]
        state = _systemctl("is-active", f"{call.unit}.scope")
        assert state.stdout.strip() == "inactive", state

    @pytest.mark.live_system_guard_bypass  # stops its own hermes-worker-fg scope, named at run time
    def test_normal_exit_leaves_the_scope_to_systemd(self, worker_host, fg_config, real_systemd_stub, make_env,
                                                     monkeypatch):
        fg_config()
        stopped = self._spy_stop(monkeypatch)
        result = make_env().execute("setsid sleep 30 >/dev/null 2>&1 & echo started", resource_scope=True)
        (call,) = real_systemd_stub.calls()
        try:
            assert result["returncode"] == 0 and "started" in result["output"], result
            assert stopped == []
            state = _systemctl("is-active", f"{call.unit}.scope")
            assert state.stdout.strip() == "active", state
        finally:
            _systemctl("stop", f"{call.unit}.scope")

    def test_yield_to_background_carries_the_scope_unit(self, worker_host, fg_config, stub, make_env, monkeypatch):
        from tools.terminal_tool_background import yield_to_background_handler
        fg_config()
        stopped = self._spy_stop(monkeypatch)
        monkeypatch.setattr(pr, "_stop_systemd_unit", systemd_scope._stop_systemd_unit)
        proc = make_env()._run_bash("sleep 30", resource_scope=True)
        try:
            handler = yield_to_background_handler(
                command="sleep 30", env_type="local", cwd=None, effective_task_id="fg-yield",
                task_id="fg-yield", session_key="")
            handed = handler(proc, "", "")
            session = pr.process_registry.get(handed["yielded_session_id"])
            call = stub.wait_for_call()
            assert session.systemd_unit == f"{call.unit}.scope"
            result = pr.process_registry.kill_process(session.id)
            assert result["status"] == "killed", result
            assert stopped == [f"{call.unit}.scope"]
        finally:
            proc.kill()


# --------------------------------------------------------------------------- T4g: Gradle daemon policy
@pytest.mark.platforms("linux")
class TestGradleDaemonPolicy:
    def _gradle_opts(self, stub):
        (call,) = stub.calls()
        return call.env.get("GRADLE_OPTS")

    def test_default_adds_no_daemon(self, worker_host, fg_config, stub, make_env, monkeypatch):
        fg_config()
        monkeypatch.delenv("GRADLE_OPTS", raising=False)
        make_env().execute("true", resource_scope=True)
        assert self._gradle_opts(stub).split()[-1] == "-Dorg.gradle.daemon=false"

    def test_existing_value_is_extended_not_replaced(self, worker_host, fg_config, stub, make_env, monkeypatch):
        fg_config()
        monkeypatch.setenv("GRADLE_OPTS", "-Xmx1g")
        make_env().execute("true", resource_scope=True)
        assert self._gradle_opts(stub) == "-Xmx1g -Dorg.gradle.daemon=false"

    def test_user_choice_is_left_alone(self, worker_host, fg_config, stub, make_env, monkeypatch):
        fg_config()
        monkeypatch.setenv("GRADLE_OPTS", "-Dorg.gradle.daemon=true -Xmx1g")
        make_env().execute("true", resource_scope=True)
        assert self._gradle_opts(stub) == "-Dorg.gradle.daemon=true -Xmx1g"

    def test_shared_mode_leaves_env_alone(self, worker_host, fg_config, stub, make_env, monkeypatch):
        fg_config(gradle_daemon="shared")
        monkeypatch.setenv("GRADLE_OPTS", "-Xmx1g")
        make_env().execute("true", resource_scope=True)
        assert self._gradle_opts(stub) == "-Xmx1g"

    def test_unscoped_commands_are_untouched(self, cli_host, fg_config, stub, make_env, monkeypatch, tmp_path):
        fg_config()
        monkeypatch.setenv("GRADLE_OPTS", "-Xmx1g")
        result = make_env().execute("printenv GRADLE_OPTS", resource_scope=True)
        assert result["output"].strip() == "-Xmx1g"
        assert stub.calls() == []

    def test_invalid_value_means_per_command_with_one_log_line(self, worker_host, fg_config, stub, make_env,
                                                               monkeypatch, caplog):
        fg_config(gradle_daemon="bogus")
        monkeypatch.delenv("GRADLE_OPTS", raising=False)
        env = make_env()
        with caplog.at_level("INFO", logger="tools.foreground_scope"):
            env.execute("true", resource_scope=True)
            env.execute("true", resource_scope=True)
        assert [c.env["GRADLE_OPTS"].split()[-1] for c in stub.calls()] == ["-Dorg.gradle.daemon=false"] * 2
        assert sum("gradle_daemon" in r.getMessage() for r in caplog.records) == 1


# --------------------------------------------------------------------------- T5: byte-identical fallback
class TestFallbackIsByteIdentical:
    @pytest.fixture()
    def popen_spy(self, monkeypatch):
        seen: list[dict] = []
        real = subprocess.Popen

        def spy(args, **kwargs):
            seen.append({"args": list(args), "env": dict(kwargs.get("env") or {}), "cwd": kwargs.get("cwd")})
            return real(args, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", spy)
        return seen

    @staticmethod
    def _command_call(popen_spy):
        """The spawn that carries the test's command (other spawns, probes or cleanup, are not under test)."""
        (call,) = [c for c in popen_spy if "echo hi" in c["args"][-1]][-1:]
        popen_spy.clear()
        return call

    def _golden(self, make_env, popen_spy):
        """What today's ``_run_bash`` spawns for the same command: no resource_scope keyword at all."""
        make_env().execute("echo hi")
        return self._command_call(popen_spy)

    def _assert_unchanged(self, make_env, popen_spy, stub):
        golden = self._golden(make_env, popen_spy)
        assert make_env().execute("echo hi", resource_scope=True)["returncode"] == 0
        scoped_call = self._command_call(popen_spy)
        assert scoped_call["args"][:2] == golden["args"][:2]
        assert scoped_call["env"] == golden["env"]
        assert scoped_call["cwd"] == golden["cwd"]
        assert stub.calls() == []

    @pytest.mark.platforms("linux")
    def test_cli_shape(self, cli_host, fg_config, stub, make_env, popen_spy):
        fg_config()
        self._assert_unchanged(make_env, popen_spy, stub)

    @pytest.mark.platforms("linux")
    def test_descendant_cli_shape(self, descendant_cli_host, fg_config, stub, make_env, popen_spy):
        fg_config()
        self._assert_unchanged(make_env, popen_spy, stub)

    @pytest.mark.platforms("linux")
    def test_flag_off(self, worker_host, fg_config, stub, make_env, popen_spy):
        fg_config(enabled=False)
        self._assert_unchanged(make_env, popen_spy, stub)

    @pytest.mark.platforms("linux")
    def test_config_unreadable_means_off(self, worker_host, fg_config, stub, make_env, popen_spy):
        fg_config(raw="terminal: [unbalanced\n  : :")
        self._assert_unchanged(make_env, popen_spy, stub)

    @pytest.mark.platforms("linux")
    def test_probe_false_warns_once_per_process(self, worker_host, fg_config, stub, make_env, popen_spy,
                                                monkeypatch, caplog):
        fg_config()
        monkeypatch.setattr(systemd_scope, "_SYSTEMD_SCOPE_AVAILABLE", False)
        monkeypatch.setattr(systemd_scope, "_scope_degraded_warned", False)
        with caplog.at_level("WARNING"):
            self._assert_unchanged(make_env, popen_spy, stub)
            make_env().execute("echo hi", resource_scope=True)
        assert sum("foreground" in r.getMessage() for r in caplog.records) == 1

    @pytest.mark.platforms("linux")
    def test_systemd_run_missing_from_path(self, worker_host, fg_config, stub, make_env, popen_spy, monkeypatch):
        fg_config()
        real_which = shutil.which
        monkeypatch.setattr(shutil, "which", lambda name, *a, **k: None if name == "systemd-run" else real_which(name, *a, **k))
        self._assert_unchanged(make_env, popen_spy, stub)

    @pytest.mark.platforms("macos")
    def test_macos_never_probes(self, fg_config, make_env, popen_spy, monkeypatch):
        fg_config()
        probes = []
        monkeypatch.setattr(systemd_scope, "_SYSTEMD_SCOPE_AVAILABLE", None)
        real_run = subprocess.run
        monkeypatch.setattr(subprocess, "run", lambda argv, *a, **k: probes.append(argv) or real_run(argv, *a, **k))
        assert make_env().execute("echo hi", resource_scope=True)["returncode"] == 0
        assert not [p for p in probes if "systemd-run" in str(p)]

    @pytest.mark.platforms("linux")
    def test_bus_lost_after_probe_runs_once_unscoped(self, worker_host, fg_config, stub_factory, make_env, monkeypatch,
                                                     tmp_path):
        fg_config()
        stub = stub_factory("no_bus")
        lost = []
        real = systemd_scope.scoped_spawn_lost_user_bus
        monkeypatch.setattr(systemd_scope, "scoped_spawn_lost_user_bus", lambda env: lost.append(True) or real(env))
        counter = tmp_path / "counter"
        result = make_env().execute(f"echo ran >> {counter}; echo hi", resource_scope=True)
        assert result["returncode"] == 0 and "hi" in result["output"], result
        assert counter.read_text() == "ran\n"
        assert len(stub.calls()) == 1 and lost == [True]

    @pytest.mark.platforms("linux")
    def test_command_that_started_is_never_rerun(self, worker_host, fg_config, stub_factory, make_env, tmp_path):
        fg_config()
        stub = stub_factory("ran_then_fail")
        counter = tmp_path / "counter"
        result = make_env().execute(f"echo ran >> {counter}", resource_scope=True)
        assert result["returncode"] == 1, result
        assert counter.read_text() == "ran\n"
        assert len(stub.calls()) == 1


# --------------------------------------------------------------------------- T6: limits visible to the agent
@pytest.mark.platforms("linux")
class TestLimitNote:
    EAGAIN = "bash: fork: retry: Resource temporarily unavailable"

    def test_scoped_failure_names_the_limit_and_the_switch(self, worker_host, fg_config, stub, make_env):
        fg_config()
        result = make_env().execute(f"echo '{self.EAGAIN}' >&2; exit 2", resource_scope=True)
        assert result["returncode"] == 2
        lines = [line for line in result["output"].splitlines() if "terminal.foreground_scope" in line]
        assert len(lines) == 1 and "TasksMax" in lines[0], result["output"]

    def test_unscoped_command_output_is_unchanged(self, cli_host, fg_config, stub, make_env):
        fg_config()
        result = make_env().execute(f"echo '{self.EAGAIN}' >&2; exit 2", resource_scope=True)
        assert "terminal.foreground_scope" not in result["output"]

    def test_clean_exit_never_gets_the_note(self, worker_host, fg_config, stub, make_env):
        fg_config()
        result = make_env().execute(f"echo '{self.EAGAIN}'", resource_scope=True)
        assert result["returncode"] == 0 and "terminal.foreground_scope" not in result["output"]

    def test_unconfirmed_markers_are_not_matched(self, worker_host, fg_config, stub, make_env):
        fg_config()
        result = make_env().execute("echo 'java.lang.OutOfMemoryError: unable to create native thread' >&2; exit 1",
                                    resource_scope=True)
        assert "terminal.foreground_scope" not in result["output"]


class _FakeProc:
    """Minimal Popen stand-in: bookkeeping attributes only, no reader thread."""

    _hermes_scope_unit: str | None = None

    def __init__(self, pid: int = 4242):
        self.pid = pid
        self.stdout = self.stderr = self.stdin = None
        self.returncode = None

    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0

    def kill(self):
        return None


@pytest.mark.parametrize("case", ["scoped", "private_bus", "not_the_gateway", "not_systemd", "no_scope", "no_wrapper",
                                  "bus_gone"])
def test_gateway_command_is_wrapped_recorded_and_given_the_bus_env(tmp_path, case):
    result = run_as_gateway(tmp_path, f"""
from tests.tools.test_local_foreground_scope import _assert_gateway_foreground_scope
_assert_gateway_foreground_scope({case!r})
print(json.dumps({{"ok": True}}))
""")
    assert result == {"ok": True}


def _assert_gateway_foreground_scope(case):
    import io
    import logging

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setLevel(logging.WARNING)
    local_env.logger.addHandler(handler)
    try:
        with pytest.MonkeyPatch.context() as monkeypatch:
            _check_gateway_foreground_scope(monkeypatch, stream, case)
    finally:
        local_env.logger.removeHandler(handler)


def _check_gateway_foreground_scope(monkeypatch, stream, case):
    seen: dict = {}
    monkeypatch.setattr(local_env.subprocess, "Popen",
                        lambda args, **kw: (seen.update(argv=list(args), kwargs=kw), _FakeProc())[1])
    monkeypatch.setattr(local_env, "_find_bash", lambda: "/bin/bash")
    probed: list[int] = []
    monkeypatch.setattr(systemd_scope, "_systemd_run_user_scope_available",
                        lambda: probed.append(1) or case != "no_scope")
    if case == "not_the_gateway":
        monkeypatch.setenv("_HERMES_GATEWAY", "0")
    # "not_systemd" = an s6/Docker supervised gateway: no systemd unit, nothing to scope into.
    if case == "not_systemd":
        monkeypatch.delenv("INVOCATION_ID", raising=False)
    else:
        monkeypatch.setenv("INVOCATION_ID", "x")
    # "bus_gone" = the probe verdict is cached but the user bus vanished since; an address
    # inherited from the manager must not pass for a live bus.
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1/bus")
    bus = {} if case == "bus_gone" else {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1/bus"}
    monkeypatch.setattr(systemd_scope, "systemd_user_bus_env", lambda base: {**base, **bus})
    # Probe said yes; "no_wrapper" = systemd-run is gone from PATH by spawn time.
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: (
        None if case == "no_wrapper" else "/usr/bin/systemd-run") if name == "systemd-run" else real_which(name, *a, **k))
    monkeypatch.setattr(local_env, "_foreground_degraded_warned", False)
    # "private_bus" = this profile's Bot Desktop published its own Xfce session bus (#125830).
    from bots.desktop import runtime as bot_desktop_runtime
    published = {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/xfce-bus"} if case == "private_bus" else {}
    monkeypatch.setattr(bot_desktop_runtime, "published_env", lambda: published)
    # No real snapshot bootstrap (it would wait out its timeouts against the fake Popen) and
    # never a real `systemctl --user stop` from the kill path.
    monkeypatch.setattr(local_env.LocalEnvironment, "init_session", lambda self: None)
    monkeypatch.setattr(systemd_scope, "_stop_systemd_unit", lambda unit, **kw: True)
    env = local_env.LocalEnvironment()
    monkeypatch.setattr(local_env, "_foreground_scope_issued", False)

    proc = env._run_bash("true")

    argv, kwargs = seen["argv"], seen["kwargs"]
    if case not in ("scoped", "private_bus"):
        assert argv == ["/bin/bash", "-c", "true"]
        assert getattr(proc, "_hermes_scope_unit", None) is None
        assert kwargs["env"] == local_env._make_run_env(env.env)
        assert local_env._foreground_scope_issued is False  # nothing for the host-exit sweep
        # No systemd unit: the free INVOCATION_ID check decides before the gateway probe
        # (which reads the gateway PID record) runs on every foreground command.
        assert (not probed) is (case in ("not_systemd", "not_the_gateway"))
        # Every fallback after the gateway check is a degraded failure domain, reported once.
        assert ("share the gateway cgroup" in stream.getvalue()) is (case in ("no_scope", "no_wrapper", "bus_gone"))
        return
    assert argv[0].endswith("systemd-run")
    # systemd-run reaches the user manager, but the command keeps the bus it was given.
    own_bus = ["env", "DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/xfce-bus"] if case == "private_bus" else []
    assert argv[argv.index("--") + 1:] == [*own_bus, "/bin/bash", "-c", "true"]
    properties = [argv[i + 1] for i, token in enumerate(argv) if token == "--property"]
    assert "MemoryAccounting=yes" in properties
    # Own cgroup, but no background-worker cap: a big foreground build must not be OOM-killed.
    assert not any(p.startswith("MemoryMax=") for p in properties)
    # `--unit` takes the bare name; the recorded unit is what a kill path stops.
    assert proc._hermes_scope_unit == f"{argv[argv.index('--unit') + 1]}.scope"
    # The availability probe derives the user-bus variables, so the spawn must carry them
    # too or a system-level unit would fail where the probe succeeded.
    assert kwargs["env"]["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1/bus"
    assert "share the gateway cgroup" not in stream.getvalue()
    assert local_env._foreground_scope_issued is True  # arms the host-exit sweep
    # A scope left over from an earlier gateway with the same PID must not collide.
    assert env._run_bash("true")._hermes_scope_unit != proc._hermes_scope_unit


def test_scope_is_stopped_even_when_the_group_kill_raises_and_survives_adoption(monkeypatch, tmp_path):
    """The cgroup is the authoritative cleanup: an unexpected group-kill failure must not leak
    the transient unit, and a command yielded to the background keeps the unit to stop later."""
    stopped: list[str] = []

    def boom(proc):
        raise RuntimeError("group kill blew up")

    monkeypatch.setattr(local_env, "_kill_process_group_posix", boom)
    monkeypatch.setattr(systemd_scope, "_stop_systemd_unit",
                        lambda unit, **kw: stopped.append(unit) or True)
    monkeypatch.setattr(local_env.LocalEnvironment, "init_session", lambda self: None)
    env = local_env.LocalEnvironment()
    proc = _FakeProc(pid=4244)
    proc._hermes_scope_unit = "hermes-fg-4244-1.scope"
    proc.kill = lambda: stopped.append("parent")  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        env._kill_process(proc)
    # The parent is signalled before the cgroup is torn down (tools/AGENTS.md order).
    assert stopped == ["parent", "hermes-fg-4244-1.scope"]

    # Hard exit (no wait allowed): the scope is SIGKILLed without blocking on systemctl.
    spawned: list[list[str]] = []
    monkeypatch.setattr(local_env.os, "killpg", lambda *a: None)
    monkeypatch.setattr(local_env.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(local_env.shutil, "which", lambda name, *a, **k: f"/usr/bin/{name}")
    monkeypatch.setattr(local_env.subprocess, "Popen", lambda args, **kw: spawned.append(list(args)))
    env._force_kill_process(proc)
    assert spawned == [["/usr/bin/systemctl", "--user", "--no-block", "kill", "--signal=SIGKILL",
                        "hermes-fg-4244-1.scope"]]

    monkeypatch.setattr(process_registry, "_checkpoint_path", lambda: tmp_path / "processes.json")
    monkeypatch.setattr(process_registry.ProcessRegistry, "_track_started", lambda self, *a, **k: None)
    monkeypatch.setattr(process_registry.ProcessRegistry, "_safe_host_start_time", lambda self, pid: 0.0)
    session = process_registry.ProcessRegistry().adopt_local(
        cast("subprocess.Popen", proc), command="build", cwd=str(tmp_path))
    assert session.systemd_unit == "hermes-fg-4244-1.scope"

    # A command that exited normally can leave a daemonized descendant holding its scope,
    # outside the gateway cgroup: the host-exit funnel must stop this process's scopes.
    from terminal_backends import lifecycle as terminal_tool_lifecycle
    monkeypatch.setattr(local_env, "_foreground_scope_issued", True)
    exit_stops: list = []
    monkeypatch.setattr(systemd_scope, "_stop_systemd_unit",
                        lambda unit, **kw: exit_stops.append((unit, kw)) or True)
    terminal_tool_lifecycle.cleanup_all_environments()
    assert len(exit_stops) == 1
    glob, kw = exit_stops[0]
    assert fnmatch.fnmatchcase(f"hermes-fg-{os.getpid()}-0123abcd.scope", glob)
    assert not fnmatch.fnmatchcase("hermes-fg-1-0123abcd.scope", glob)  # another gateway's
    assert kw == {"no_block": True}  # enqueued: shutdown never waits out the stop job


@pytest.fixture
def real_systemd_gateway(monkeypatch, tmp_path, request, worker_host, fg_config):
    """Use the managed-worker host and real scope creation, execution and teardown.
    Indirect param ``{"init_session": True}`` keeps the real session snapshot."""
    monkeypatch.setattr(systemd_scope, "_SYSTEMD_SCOPE_AVAILABLE", None)
    monkeypatch.setattr(systemd_scope, "_SYSTEMD_SCOPE_PROBED_AT", 0.0)
    if not shutil.which("systemctl") or not systemd_scope._systemd_run_user_scope_available():
        pytest.skip("no reachable user systemd scope manager on this host")
    monkeypatch.setattr(local_env, "_foreground_scope_issued", False)
    fg_config()
    # Login snapshots are unrelated to cgroup isolation and may source arbitrary user rc files.
    if not getattr(request, "param", {}).get("init_session"):
        monkeypatch.setattr(local_env.LocalEnvironment, "init_session", lambda self: None)
    env = local_env.LocalEnvironment(cwd=str(tmp_path))
    env._prefer_nonlogin = True
    spawned = []
    run_bash = env._run_bash

    def record_spawn(*args, **kwargs):
        proc = run_bash(*args, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(env, "_run_bash", record_spawn)
    try:
        yield env, spawned
    finally:
        # Only after assertions: cleanup must not turn a production leak into a passing test.
        for proc in spawned:
            env._kill_process(proc)
            proc.wait(timeout=15)
            if proc.stdout:
                proc.stdout.close()
        env.cleanup()


def test_real_systemd_foreground_command_has_its_own_cgroup(real_systemd_gateway, tmp_path):
    env, spawned = real_systemd_gateway
    result = env.execute('cat /proc/self/cgroup; printf "cwd=%s\\n" "$PWD"; exit 7', timeout=15, resource_scope=True)

    assert result["returncode"] == 7, result
    assert f"cwd={tmp_path}" in result["output"], result
    unit = getattr(spawned[0], "_hermes_scope_unit", None)
    assert unit and unit.startswith("hermes-worker-fg-"), result
    cgroups = [line.split(":", 2)[2] for line in result["output"].splitlines()
               if line.count(":") >= 2 and line.split(":", 1)[0].isdigit()]
    assert any(path.endswith("/" + unit) for path in cgroups), result
    assert unit not in Path("/proc/self/cgroup").read_text(encoding="utf-8")


@pytest.mark.parametrize("real_systemd_gateway", [{"init_session": True}], indirect=True)
def test_real_systemd_scope_keeps_the_secret_handoff(real_systemd_gateway):
    """The secret hand-off pipes (#62336) pass through systemd-run into the scoped bash: an
    exported credential reaches the next command, and never the snapshot file."""
    env, spawned = real_systemd_gateway
    env.execute("export CAROL_CLIENT_SECRET='SYNTH-a b' KEEP_ME=ordinary", timeout=15, resource_scope=True)
    result = env.execute('echo "[$CAROL_CLIENT_SECRET][$KEEP_ME]"', timeout=15, resource_scope=True)

    assert result["output"].strip() == "[SYNTH-a b][ordinary]", result
    assert spawned and all(getattr(proc, "_hermes_scope_unit", None) for proc in spawned)
    snapshot = "".join(Path(path).read_text(encoding="utf-8-sig")
                       for path in glob.glob(env._snapshot_path[:-3] + "*.sh"))
    assert 'KEEP_ME="ordinary"' in snapshot
    assert "SYNTH" not in snapshot
