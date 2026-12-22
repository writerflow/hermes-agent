"""Cold service discovery at the real deadline and service-manager boundary."""

import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize(("comm", "basedir", "expected"), (
    ("s6-svscan\n", True, True),
    ("s6-svscan\n", False, False),
    ("systemd\n", True, False),
    (None, True, False),
))
def test_s6_detection_checks_pid_1_and_supervisor_directory(monkeypatch, comm, basedir, expected):
    from types import SimpleNamespace

    from hermes_cli import gateway_service_inputs, service_manager

    def read_text(*, encoding):
        assert encoding == "utf-8"
        if comm is None:
            raise PermissionError
        return comm

    paths = {
        "/proc/1/comm": SimpleNamespace(read_text=read_text),
        "/run/s6/basedir": SimpleNamespace(is_dir=lambda: basedir),
    }
    monkeypatch.setattr(gateway_service_inputs, "Path", paths.__getitem__)
    assert service_manager._s6_running is gateway_service_inputs._s6_running
    assert gateway_service_inputs._s6_running() is expected


@pytest.mark.platforms("linux", "macos")
def test_cold_launchd_discovery_completes_path(tmp_path):
    custom = str(tmp_path / "bin")
    result = subprocess.run(
        [sys.executable, "-I", "-B", __file__, str(tmp_path), "launchd"],
        capture_output=True,
        text=True,
        env={"PATH": custom, "HOME": str(tmp_path), "LANG": "C.UTF-8"},
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _cold_launchd_probe(fixture):
    import pwd
    import time
    from types import SimpleNamespace

    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    import hermes_constants
    from hermes_cli import gateway_runtime_service as service, gateway_service_inputs

    assert "hermes_cli.gateway" not in sys.modules
    home = fixture / ".hermes/profiles/worker"
    home.mkdir(parents=True)
    custom = str(fixture / "bin")
    assert os.environ["PATH"] == custom
    uid = os.getuid()
    hermes_constants.account_default_hermes_home = lambda: fixture / ".hermes"
    pwd.getpwuid = lambda _: SimpleNamespace(pw_dir=str(fixture), pw_name="worker")
    gateway_service_inputs._s6_running = lambda: False
    service._systemd = service._launchd  # Exercise the same dispatch on a Linux test host.
    calls = []

    def forbid_external_operation(event, _):
        if event in {"subprocess.Popen", "os.exec", "os.system", "os.fork", "os.posix_spawn",
                     "socket.bind", "socket.connect", "socket.getaddrinfo"}:
            raise AssertionError(f"unexpected external operation {event}")

    def launchctl(command, *, timeout, **kwargs):
        paths = os.environ["PATH"].split(os.pathsep)
        assert paths[0] == custom
        assert {"/bin", "/usr/bin", "/sbin", "/usr/sbin"} <= set(paths)
        assert 0 < timeout <= 5
        calls.append(command)
        return subprocess.CompletedProcess(command, 113, "", "")

    sys.addaudithook(forbid_external_operation)
    service.subprocess = SimpleNamespace(run=launchctl, DEVNULL=subprocess.DEVNULL,
                                        TimeoutExpired=subprocess.TimeoutExpired)
    assert service.discover_existing_gateway_service(home, deadline=time.monotonic() + 5) is None
    assert calls == [["launchctl", "print", f"{domain}/{uid}/ai.hermes.gateway-worker"]
                     for domain in ("gui", "user")]


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("case", ("valid", "absent", "expired", "prefix", "empty_home", "foreign_checkout",
                                  "other_bus", "runtime_unset", "runtime_foreign", "custom_path",
                                  "unsupported_launcher", "installed_identity_budget",
                                  "installed_identity_mutated", "installed_identity_post_delay",
                                  "installed_identity_managed", "installed_identity_store_changed",
                                  "installed_identity_pre_typed", "absent_pre_typed",
                                  "installed_identity_refusal_display", "installed_identity_legacy_display"))
def test_cold_user_discovery_preserves_typed_identity(tmp_path, case):
    if case.startswith("installed_identity_"):
        import json
        from hermes_cli._launchers import installation_command

        tmp_path = tmp_path / "installed profile"
        tmp_path.mkdir()
        root = Path(__file__).resolve().parents[2]
        home = tmp_path / ".hermes/profiles/worker"
        expected = installation_command(root, ["--profile", "worker", "gateway", "run"],
                                        python=sys.executable, home=home)
        (tmp_path / "installer-argv.json").write_text(json.dumps(expected), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-I", "-B", __file__, str(tmp_path), case],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LANG": "C.UTF-8"},
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _cold_bus_configuration(fixture, case):
    from types import SimpleNamespace

    runtime = f"/run/user/{os.getuid()}"
    foreign_runtime = f"/run/user/{os.getuid() + 1}"
    bus = "unix:path=" + runtime + "/bus"
    if case not in {"runtime_unset", "runtime_foreign"}:
        os.environ["XDG_RUNTIME_DIR"] = runtime
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/tmp/not-the-user-bus" if case == "other_bus" else bus
    elif case == "runtime_foreign":
        os.environ["XDG_RUNTIME_DIR"] = foreign_runtime
    original_stat = Path.stat

    def runtime_stat(path, **kwargs):
        if str(path) in {runtime, runtime + "/bus"}:
            return SimpleNamespace(st_uid=os.getuid())
        if str(path) == foreign_runtime:
            return SimpleNamespace(st_uid=os.getuid() + 1)
        return original_stat(path, **kwargs)

    Path.stat = runtime_stat
    if case == "custom_path":
        os.environ["PATH"] = str(fixture / "tools") + ":/usr/bin"
    return runtime, bus, os.environ["PATH"].split(os.pathsep)


def _cold_systemd_definition(fixture, case, root, home, unit):
    import json

    unit_file = fixture / ".config/systemd/user" / unit
    if case not in {"absent", "absent_pre_typed"}:
        unit_file.parent.mkdir(parents=True)
        unit_file.touch()
    if case.startswith("installed_identity_"):
        argv = json.loads((fixture / "installer-argv.json").read_text(encoding="utf-8"))
        if case == "installed_identity_mutated":
            argv[3] += " "
    else:
        from hermes_cli import _launchers

        installer_root = fixture / "foreign" if case == "foreign_checkout" else root
        argv = _launchers.installation_command(installer_root, ["--profile", "worker", "gateway", "run"],
                                              python=sys.executable, home=home)
    if case == "unsupported_launcher":
        argv = [str(fixture / "hermes-gateway"), "--profile", "worker", "gateway", "run"]
    env = f"HOME={fixture} HERMES_HOME=" if case == "empty_home" else f'"HERMES_HOME={home}"'
    properties = dict(Id=unit, NeedDaemonReload="no", LoadState="loaded", ActiveState="inactive",
                      SubState="dead", UnitFileState="disabled", User=str(os.getuid()), DynamicUser="no",
                      Environment=env, EnvironmentFiles="", PassEnvironment="", UnsetEnvironment="",
                      PAMName="", RootDirectory="", RootImage="", ExecStartPre="", ExecCondition="",
                      DropInPaths="", ExecStart=f"{{ path={argv[0]} ; argv[]={' '.join(argv)} ; ignore_errors=no ; }}")
    return argv, properties


def _cold_probe(fixture, case):
    import json
    import time
    from types import SimpleNamespace

    root = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(root), str(Path(__file__).parent)]
    import hermes_constants
    from hermes_cli import gateway_runtime_service as service
    from test_gateway_runtime_service import _inert_bus

    gateway_module = "hermes_cli.gateway"
    assert gateway_module not in sys.modules
    home = fixture / ".hermes/profiles/worker"
    home.mkdir(parents=True)
    os.environ["HERMES_HOME"] = str(home)
    runtime, bus, path_prefix = _cold_bus_configuration(fixture, case)
    hermes_constants.get_real_home = lambda **kwargs: str(fixture)
    hermes_constants.account_default_hermes_home = lambda: fixture / ".hermes"
    service._exists = lambda path: path.is_relative_to(fixture) and path.exists()
    service.systemd_tool = lambda name: f"/usr/bin/{name}"

    unit = "hermes-gateway-worker.service"
    argv, properties = _cold_systemd_definition(fixture, case, root, home, unit)
    calls = []
    elapsed_charge = 0
    before_typed = case in {"installed_identity_pre_typed", "absent_pre_typed"}
    typed_display = case in {"installed_identity_refusal_display", "installed_identity_legacy_display"}
    heavy_reads = {"hermes_cli.service_manager", "hermes_cli.gateway_runtime_service_identity"}
    child_durations = (0.75, 0.31, 0.21, 0.27, 0.22, 0.21)
    store_reads = []

    if case in {"installed_identity_managed", "installed_identity_store_changed"}:
        store = fixture / "store"
        interpreter = store / "managed/bin/python3"
        interpreter.parent.mkdir(parents=True)
        interpreter.symlink_to(sys.executable)
        facts = store / "facts.json"
        store_facts = json.dumps({"packages": {"python": {"entry": "managed"}}})
        os.environ["HERMES_RUNTIME_DIR"] = str(store)
        if case == "installed_identity_managed":
            facts.write_text(store_facts, encoding="utf-8")
        else:
            original_is_file = Path.is_file

            def store_is_file(path, **kwargs):
                present = original_is_file(path, **kwargs)
                if path == facts:
                    store_reads.append(present)
                    if len(store_reads) == 1:
                        facts.write_text(store_facts, encoding="utf-8")
                return present

            Path.is_file = store_is_file

    if case.startswith("installed_identity_") or before_typed:
        def clock():
            return elapsed_charge if before_typed or typed_display else time.monotonic() + elapsed_charge

        class ImportDelay:
            def find_spec(self, fullname, path, target=None):
                nonlocal elapsed_charge
                if (case == "installed_identity_budget"
                        and fullname in {"gateway.status", "hermes_cli.gateway_windows_store",
                                         "hermes_cli._launchers", "pm.environments"}):
                    elapsed_charge += 5
                elif before_typed and fullname in heavy_reads:
                    elapsed_charge += 1.63
                elif typed_display and fullname == "agent.redact":
                    elapsed_charge += 8

        assert "gateway.status" not in sys.modules
        assert "hermes_cli.gateway_windows_store" not in sys.modules
        if typed_display:
            assert "agent.redact" not in sys.modules
        sys.meta_path.insert(0, ImportDelay())
        service.time = SimpleNamespace(monotonic=clock)

        if case == "installed_identity_post_delay":
            from hermes_cli import gateway_runtime_service_identity as identity

            native_verify = identity.verify_systemd

            def slow_verification(*args, **kwargs):
                nonlocal elapsed_charge
                native_verify(*args, **kwargs)
                elapsed_charge += 5

            identity.verify_systemd = slow_verification
    real_deadline = 5 if before_typed or typed_display else time.monotonic() + 5
    forbidden = {"subprocess.Popen", "os.exec", "os.system", "os.fork", "os.posix_spawn",
                 "socket.bind", "socket.connect", "socket.getaddrinfo"}

    def guard(event, _):
        if event in forbidden:
            raise AssertionError(f"unexpected external operation {event}")

    def manager(command, *, timeout, **kwargs):
        nonlocal elapsed_charge
        calls.append(list(command))
        assert 0 < timeout <= 5
        assert "start" not in command
        assert os.environ["XDG_RUNTIME_DIR"] == runtime
        assert os.environ["DBUS_SESSION_BUS_ADDRESS"] == ("unix:path=/tmp/not-the-user-bus" if case == "other_bus" else bus)
        paths = os.environ["PATH"].split(os.pathsep)
        assert paths[:len(path_prefix)] == path_prefix
        assert {"/bin", "/usr/bin", "/sbin", "/usr/sbin"} <= set(paths)
        if before_typed or typed_display:
            duration = child_durations[len(calls) - 1]
            if duration > timeout:
                assert command[-1] == "ExecStart"
                raise subprocess.TimeoutExpired(command, timeout)
            elapsed_charge += duration
        if "show" in command:
            reply = ("\n".join(f"{k}={v}" for k, v in properties.items()) if "--user" in command else "LoadState=not-found")
        elif "show-environment" in command:
            reply = ""
        else:
            assert command[0] == "/usr/bin/busctl"
            typed = _inert_bus(argv, command, case="prefix" if before_typed or typed_display else case)
            if case == "installed_identity_legacy_display" and command[-1] == "ExecStart":
                typed["data"][0][2] = True
            reply = json.dumps(typed)
        return subprocess.CompletedProcess(command, 0, reply, "")

    sys.addaudithook(guard)
    service.subprocess = SimpleNamespace(run=manager, DEVNULL=subprocess.DEVNULL,
                                        TimeoutExpired=subprocess.TimeoutExpired)
    try:
        result = service.discover_existing_gateway_service(home, deadline=real_deadline - (5 if case == "expired" else 0))
    except TimeoutError:
        if case == "installed_identity_post_delay":
            assert len(calls) == 10 and "LoadUnit" in calls[-1]
        else:
            assert case == "expired" and calls == []
    except service.RuntimeStartError as exc:
        assert case in {"prefix", "empty_home", "foreign_checkout", "other_bus", "unsupported_launcher",
                        "installed_identity_mutated", "installed_identity_managed",
                        "installed_identity_store_changed", "installed_identity_pre_typed",
                        "installed_identity_refusal_display", "installed_identity_legacy_display"}, str(exc)
        assert exc.reason == "service_identity_unverified"
        if case == "unsupported_launcher":
            assert [call[-1] for call in calls if "get-property" in call] == ["ExecStart", "ExecStartEx"]
            assert all(call[0] != "systemctl" for call in calls)
        if case == "installed_identity_mutated":
            assert "gateway.status" in sys.modules and len(calls) == 10 and "LoadUnit" in calls[-1]
        if case == "installed_identity_store_changed":
            assert store_reads == [False, True] and len(calls) == 10 and "LoadUnit" in calls[-1]
        if case == "installed_identity_pre_typed":
            assert len(calls) == 6 and calls[-1][-1] == "ExecStartEx"
            assert exc.detail == "unsupported loaded ExecStartEx"
        if typed_display:
            expected_property, expected_reads = (
                ("ExecStartEx", 6) if case == "installed_identity_refusal_display" else ("ExecStart", 5)
            )
            assert len(calls) == expected_reads and calls[-1][-1] == expected_property
            assert exc.detail == f"unsupported loaded {expected_property}"
            assert elapsed_charge <= real_deadline
            assert "agent.redact" not in sys.modules
    else:
        if case in {"absent", "absent_pre_typed"}:
            assert result is None and calls == []
        else:
            assert case in {"valid", "runtime_unset", "runtime_foreign", "custom_path", "installed_identity_budget"}
            if case == "installed_identity_budget":
                assert elapsed_charge == 0 and len(calls) == 11
            assert result.backend == "systemd" and result.running is False
            assert result.start_argv == ("/usr/bin/systemctl", "--user", "--no-ask-password", "start", unit)
            assert calls[0][:3] == ["/usr/bin/systemctl", "--user", "show"]
            assert calls[-1][:2] == ["systemctl", "show"]
    assert gateway_module not in sys.modules, "cold discovery loaded hermes_cli.gateway"
    if before_typed:
        assert heavy_reads.isdisjoint(sys.modules)


if __name__ == "__main__":
    fixture, case = Path(sys.argv[1]), sys.argv[2]
    if case == "launchd":
        _cold_launchd_probe(fixture)
    else:
        _cold_probe(fixture, case)
