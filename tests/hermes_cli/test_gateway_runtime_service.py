"""Installed identity proofs at inert native supervisor executable boundaries."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("case,reason", [
    ("custom", "deadline"), ("named", "deadline"), ("alias", "deadline"),
    ("default", "deadline"),
    ("wrong_home", "profile_mismatch"), ("wrong_user", "service_account_mismatch"),
    ("missing_identity", "service_identity_unverified"),
    ("omitted_empty_exec_lists", "deadline"),
    ("env_file", "service_identity_unverified"), ("dynamic_user", "service_identity_unverified"),
    ("wrong_command", "service_identity_unverified"), ("command_profile", "profile_mismatch"),
    ("dropin_home", "profile_mismatch"), ("manager_home", "profile_mismatch"),
])
def test_ensure_checks_effective_service_binding_before_start(tmp_path, monkeypatch, case, reason, loaded_command):
    from hermes_cli import gateway_runtime as runtime
    from hermes_cli import gateway_service_inputs
    from hermes_cli.gateway_runtime_service import service_suffix

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = tmp_path / (".hermes" if case == "default" else "custom root")
    if case == "named":
        home = home / "profiles" / "worker"
    home.mkdir(mode=0o700, parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    suffix = service_suffix(home)
    unit = tmp_path / ".config/systemd/user" / f"hermes-gateway{'-' + suffix if suffix else ''}.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(f'[Service]\nExecStart={sys.executable} -m hermes_cli.main gateway run\nEnvironment="HERMES_HOME={home}"\n', encoding="utf-8")
    original = unit.read_bytes()
    configured = home
    if case in {"wrong_home", "dropin_home"}:
        configured = tmp_path / "unrequested"
    if case == "wrong_home":
        unit.write_text(f'[Service]\nEnvironment="HERMES_HOME={configured}"\n', encoding="utf-8")
        original = unit.read_bytes()
    if case == "dropin_home":
        override = unit.parent / (unit.name + '.d') / 'override.conf'
        override.parent.mkdir()
        override.write_text(f'[Service]\nEnvironment="HERMES_HOME={configured}"\n', encoding="utf-8")
    if case == "alias":
        configured = tmp_path / "alias"
        configured.symlink_to(home, target_is_directory=True)
    command = f'{sys.executable} -m hermes_cli.main gateway run'
    if case == "named":
        command += " --profile worker"
    if case == "command_profile":
        command += " --profile stranger"
    if case == "wrong_command":
        command = '/bin/echo hermes_cli.main gateway run'
    loaded_command(unit, command.split())
    props = dict(Id=unit.name, NeedDaemonReload="no", LoadState="loaded", ActiveState="inactive", SubState="dead", UnitFileState="enabled",
                 User=str(os.getuid()), DynamicUser="no", Environment=f'"HERMES_HOME={configured}" "HERMES_SUPERVISED_CHILD=1"',
                 EnvironmentFiles="", PassEnvironment="", UnsetEnvironment="", PAMName="",
                 RootDirectory="", RootImage="", ExecStartPre="", ExecCondition="",
                 ExecStart=f'{{ path={command.split()[0]} ; argv[]={command} ; ignore_errors=no ; }}',
                 DropInPaths=str(unit.parent / (unit.name + '.d') / 'override.conf') if case == "dropin_home" else "")
    manager_env = ""
    if case == "wrong_user":
        props['User'] = str(os.getuid() + 1)
    if case == "missing_identity":
        props = {k: props[k] for k in ("LoadState", "ActiveState", "SubState", "UnitFileState")}
    if case == "omitted_empty_exec_lists":
        # systemd >= 25x prints nothing for empty exec-command lists and
        # EnvironmentFiles even under --all; absence there means empty, not unknown.
        for key in ("ExecStartPre", "ExecCondition", "EnvironmentFiles"):
            del props[key]
    if case == "env_file":
        env_file = tmp_path / "override.env"
        env_file.write_text(f'HERMES_HOME={tmp_path / "other"}\n', encoding="utf-8")
        props['EnvironmentFiles'] = f'{env_file} (ignore_errors=no)'
    if case == "dynamic_user":
        props['DynamicUser'] = 'yes'
    if case == "manager_home":
        props['Environment'] = 'HERMES_SUPERVISED_CHILD=1'
        manager_env = f'HERMES_HOME={tmp_path / "other"}\n'
    if case == "default":
        # An older default install may rely on the user manager's HOME.
        props['Environment'] = 'HERMES_SUPERVISED_CHILD=1'
        manager_env = f'HOME={tmp_path}\n'
    definition = tmp_path / "effective.json"
    definition.write_text(json.dumps({'props': props, 'system': False, 'env': manager_env}), encoding="utf-8")
    calls = tmp_path / 'calls.jsonl'
    executable = tmp_path / 'inert-supervisor'
    executable.write_text('#!' + sys.executable + '\nimport json,sys\nfrom pathlib import Path\n'
        + f'p=Path({str(tmp_path)!r})\nd=json.loads((p/"effective.json").read_text())\n'
        + 'with (p/"calls.jsonl").open("a") as f: f.write(json.dumps(sys.argv[1:])+"\\n")\n'
        + 'if "show-environment" in sys.argv: print(d["env"])\n'
        + 'elif "show" in sys.argv:\n'
        + ' if ("--user" not in sys.argv) == d["system"]: print("\\n".join(k+"="+v for k,v in d["props"].items()))\n'
        + ' else: print("LoadState=not-found")\n'
        + 'elif "start" not in sys.argv: sys.exit(91)\n', encoding='utf-8')
    executable.chmod(0o700)
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.environ['PATH'])
    monkeypatch.setattr(gateway_service_inputs, "systemctl_command",
                        lambda system=False: [str(executable)] + ([] if system else ["--user"]))
    result = runtime.ensure_gateway_runtime(home, timeout=3.0)
    assert result.reason_code == reason
    commands = [json.loads(line) for line in calls.read_text().splitlines()]
    starts = [cmd for cmd in commands if 'start' in cmd]
    assert len(starts) == (1 if reason == 'deadline' else 0)
    assert all('--no-ask-password' in cmd for cmd in starts)
    assert unit.read_bytes() == original
    assert not (home / 'logs').exists()


@pytest.mark.parametrize("configured,command,reason", [
    ("requested", "gateway", None), ("other", "gateway", "profile_mismatch"),
    ("requested", "echo", "service_identity_unverified"),
    (None, "gateway", "service_identity_unverified"),
    ("requested", "unsupervised", "service_identity_unverified"),
    ("requested", "wrong_account", "service_account_mismatch"),
])
def test_loaded_launchd_identity_is_independent_of_disk(configured, command, reason, tmp_path):
    from hermes_cli.gateway_runtime_service_identity import verify_launchd_loaded
    home = tmp_path / "requested"
    argv = [sys.executable, "-m", "hermes_cli.main", "gateway", "run"]
    if command == "echo":
        argv = ["/bin/echo", "hermes_cli.main", "gateway", "run"]
    environment = f"HERMES_HOME => {tmp_path / configured}" if configured else ""
    output = "gui/123/ai.hermes.gateway = {\n\tstate = not running\n\tprogram = " + argv[0] + "\n\targuments = {\n" + "\n".join("\t\t" + a for a in argv) + "\n\t}\n\tenvironment = {\n\t\t" + environment + "\n\t}\n}"
    if command != "unsupervised":
        output = output.replace("\n\tenvironment = {\n", "\n\tenvironment = {\n\t\tHERMES_SUPERVISED_CHILD => 1\n")
    if command == "wrong_account":
        output = output.replace("\n\tstate", "\n\tusername = other\n\tstate")
    if reason:
        with pytest.raises(ValueError, match=reason):
            verify_launchd_loaded(output, home, uid=123, username="owner")
    else:
        verify_launchd_loaded(output, home, uid=123, username="owner")


def _launchd_gateway_command(tmp_path, monkeypatch, *, store, profile=""):
    """The gateway command generate_launchd_plist persists, from a store Python or an external one."""
    from hermes_cli import _launchers, gateway as gw
    from hermes_cli.gateway_launchd import _timestamped_stderr_gateway_command
    monkeypatch.setattr(gw, "PROJECT_ROOT", tmp_path / "hermes-agent")
    monkeypatch.setattr(gw, "get_python_path", lambda: sys.executable)
    monkeypatch.setattr(gw, "_profile_arg", lambda *a, **k: profile)
    monkeypatch.setattr(_launchers, "resolve_store_python", lambda *a, **k: Path(sys.executable) if store else None)
    return _timestamped_stderr_gateway_command(tmp_path / "logs" / "gateway.error.log", external_supervisor=True)


@pytest.mark.platforms("linux", "macos")  # launchd ProgramArguments are POSIX shell-quoted
@pytest.mark.parametrize("case,reason", [
    ("store", None), ("inline", None), ("store_profile", "profile_mismatch"),
    ("chained_shell", "service_identity_unverified"), ("substituted_shell", "service_identity_unverified"),
    ("extra_jxa", "service_identity_unverified"), ("foreign_osascript", "service_identity_unverified"),
    ("tampered_bootstrap", "service_identity_unverified"), ("arbitrary_inline", "service_identity_unverified"),
    ("other_run_module", "service_identity_unverified"),
    ("foreign_root_store", "service_identity_unverified"), ("foreign_root_inline", "service_identity_unverified"),
    ("other_home", "foreign_root"), ("osascript_non_gateway", "service_identity_unverified"),
    ("own_wrapper_foreign_inner", "service_identity_unverified"),
    ("osascript_foreign_bare", "service_identity_unverified"),
    ("osascript_legacy_module", "service_identity_unverified"),
])
def test_launchd_verifies_the_osascript_wrapped_command_the_installer_writes(case, reason, tmp_path, monkeypatch):
    """The Local Network wrapper (#71206) is unwrapped only as its exact template, and the command inside
    is held to the same gateway identity as a bare ProgramArguments, on disk and as launchd loaded it."""
    import plistlib
    from hermes_cli.gateway_launchd import launchd_program_arguments
    from hermes_cli.gateway_runtime_service_identity import verify_launchd_loaded, verify_launchd_plist
    home = tmp_path / ".hermes"
    from hermes_cli import gateway as gw
    command = _launchd_gateway_command(tmp_path, monkeypatch,
                                       store=case not in {"inline", "tampered_bootstrap", "foreign_root_inline"},
                                       profile="--profile stranger" if case == "store_profile" else "")
    if case.startswith("foreign_root"):  # the installer's own output, written for another checkout
        from hermes_cli.gateway_launchd import _timestamped_stderr_gateway_command
        root = gw.PROJECT_ROOT
        monkeypatch.setattr(gw, "PROJECT_ROOT", tmp_path / "other-checkout")
        command = _timestamped_stderr_gateway_command(tmp_path / "logs" / "gateway.error.log", external_supervisor=True)
        monkeypatch.setattr(gw, "PROJECT_ROOT", root)
    if case in {"own_wrapper_foreign_inner", "osascript_foreign_bare"}:
        # The installer's own gateway command for ANOTHER checkout: inside OUR stderr wrapper, or bare
        # inside the Local Network wrapper. Neither is a launcher this install root writes.
        from hermes_cli._launchers import installation_command
        foreign = installation_command(tmp_path / "other-checkout", ["gateway", "run", "--external-supervisor"],
                                       python=sys.executable)
        assert Path(foreign[0]).name == "hermes"
        command = foreign if case == "osascript_foreign_bare" else installation_command(
            gw.PROJECT_ROOT, ["--error-log", str(tmp_path / "logs" / "gateway.error.log"), "--", *foreign],
            module="hermes_cli.stderr_timestamp", python=sys.executable)
    if case == "osascript_legacy_module":
        # The legacy ``python -m`` form from any interpreter: accepted unwrapped, never written inside osascript.
        command = [sys.executable, "-m", "hermes_cli.stderr_timestamp", "--error-log",
                   str(tmp_path / "logs" / "gateway.error.log"), "--",
                   sys.executable, "-m", "hermes_cli.main", "gateway", "run", "--external-supervisor"]
    if case == "osascript_non_gateway":
        command = ["/bin/sh", "-c", "id"]
    if case == "tampered_bootstrap":
        tampered = command[3].replace("import hermes_bootstrap; ", "import hermes_bootstrap; print('injected'); ")
        assert tampered != command[3]
        command[3] = tampered
    if case == "arbitrary_inline":
        command = [sys.executable, "-I", "-c", "print('injected')", *command[3:]]
    if case == "other_run_module":
        command[2] = "other_module"
    argv = launchd_program_arguments(command, tmp_path / "logs" / "gateway.log", tmp_path / "logs" / "gateway.error.log")
    shell_edits = {"chained_shell": (" >> ", "; id >> "), "substituted_shell": (" gateway run", " $(id) gateway run")}
    if case in shell_edits:
        edited = argv[4].replace(*shell_edits[case], 1)
        assert edited != argv[4]
        argv[4] = edited
    if case == "extra_jxa":
        argv[4] += ' $.system("id");'
    if case == "foreign_osascript":
        argv[0] = str(tmp_path / "osascript")
    env = dict(HERMES_HOME=str(home if case != "other_home" else tmp_path / "elsewhere" / ".hermes"),
               HERMES_SUPERVISED_CHILD="1")
    definition = plistlib.loads(plistlib.dumps(dict(Label="ai.hermes.gateway", ProgramArguments=argv, EnvironmentVariables=env)))
    output = ("gui/123/ai.hermes.gateway = {\n\tstate = not running\n\tprogram = " + argv[0] + "\n\targuments = {\n"
              + "\n".join("\t\t" + arg for arg in argv) + "\n\t}\n\tenvironment = {\n"
              + "".join(f"\t\t{key} => {value}\n" for key, value in env.items()) + "\t}\n}")
    for verify in (lambda: verify_launchd_plist(definition, "ai.hermes.gateway", home),
                   lambda: verify_launchd_loaded(output, home, uid=123, username="owner")):
        if reason:
            with pytest.raises(ValueError, match=reason):
                verify()
        else:
            verify()


def _installed_vbs(home, configured):
    """The current installed launcher grammar; no script is executed."""
    script = home / 'gateway.vbs'
    script.write_text("\n".join([
        "' Hermes Agent Gateway", "Option Explicit", "Dim sh, env, existing_pp",
        'Set sh = CreateObject("WScript.Shell")', 'Set env = sh.Environment("PROCESS")',
        f'env.Item("HERMES_HOME") = "{configured}"',
        'env.Item("HERMES_SUPERVISED_CHILD") = "1"',
        'env.Item("VIRTUAL_ENV") = "C:\\Hermes"',
        'existing_pp = env.Item("PYTHONPATH")', 'If Len(existing_pp) > 0 Then',
        '  env.Item("PYTHONPATH") = "C:\\Hermes;" & existing_pp', 'Else',
        '  env.Item("PYTHONPATH") = "C:\\Hermes"', 'End If',
        f'sh.CurrentDirectory = "{home}"',
        f'sh.Run "{sys.executable} -m hermes_cli.main gateway run", 0, False',
    ]) + "\n", encoding='utf-8')
    return script


def _as_schtasks_exports(xml):
    """``schtasks /Query /XML`` omits elements holding the Windows default (seen on a real host)."""
    return xml.replace('<RunLevel>LeastPrivilege</RunLevel>', '').replace('<Enabled>true</Enabled>\n    <Hidden>', '<Hidden>')


@pytest.mark.parametrize("case,reason", [
    ("bound", None), ("utf16", None), ("wrong_home", "profile_mismatch"),
    ("wrong_user", "service_account_mismatch"), ("missing_user", "service_identity_unverified"),
    ("extra_action", "service_identity_unverified"), ("disabled", "service_disabled"),
    ("unknown_script", "service_identity_unverified"), ("malformed_xml", "service_identity_unverified"),
    ("schtasks_export", None), ("elevated", "service_identity_unverified"),
    ("empty_run_level", "service_identity_unverified"), ("empty_enabled", "service_disabled"),
])
def test_task_xml_binds_actual_action_and_principal(case, reason, tmp_path):
    from hermes_cli.gateway_runtime_service_identity import verify_windows_task
    from hermes_cli.gateway_windows import _build_scheduled_task_xml
    home = tmp_path / 'requested'
    home.mkdir()
    script = _installed_vbs(home, str(home if case != 'wrong_home' else tmp_path / 'other'))
    user = 'DOMAIN\\owner'
    xml = _build_scheduled_task_xml('Hermes_Gateway', script, user)
    if case == 'schtasks_export':
        xml = _as_schtasks_exports(xml)
    if case == 'elevated':  # an explicit non-default value is still refused
        xml = xml.replace('<RunLevel>LeastPrivilege</RunLevel>', '<RunLevel>HighestAvailable</RunLevel>')
    if case == 'empty_run_level':  # present but empty is not "absent": still refused
        xml = xml.replace('<RunLevel>LeastPrivilege</RunLevel>', '<RunLevel></RunLevel>')
    if case == 'empty_enabled':
        xml = xml.replace('<Enabled>true</Enabled>\n    <Hidden>', '<Enabled></Enabled>\n    <Hidden>')
    if case == 'wrong_user':
        xml = xml.replace(user, 'DOMAIN\\other')
    if case == 'missing_user':
        xml = xml.replace(f'<UserId>{user}</UserId>', '')
    if case == 'extra_action':
        xml = xml.replace('</Actions>', '<Exec><Command>other.exe</Command></Exec></Actions>')
    if case == 'disabled':
        xml = xml.replace('<Enabled>true</Enabled>', '<Enabled>false</Enabled>')
    if case == 'utf16':
        xml = xml.encode('utf-16')
    if case == 'malformed_xml':
        xml = '<Task>'
    if case == 'unknown_script':
        script.write_text('MsgBox "not a gateway"', encoding='utf-8')
    if reason:
        with pytest.raises(ValueError, match=reason):
            verify_windows_task(xml, home, user, 'S-1-5-21-123')
    else:
        verify_windows_task(xml, home, user, 'S-1-5-21-123')


def test_task_launcher_for_a_non_ascii_home_is_utf16_and_still_verifies(tmp_path, monkeypatch):
    """wscript.exe reads a BOM-less .vbs in the ANSI code page, so a non-ASCII HERMES_HOME (any CJK or
    accented Windows username) reached python garbled and the gateway died before logging. The installed
    launcher is UTF-16 with a BOM; ensure must verify it, and a UTF-8 one an older version wrote."""
    import codecs
    from hermes_cli import gateway_windows
    from hermes_cli.gateway_runtime_service_identity import verify_windows_task

    home = tmp_path / 'Usuário 方舟'
    script = home / 'gateway-service' / 'Hermes_Gateway.cmd'
    script.parent.mkdir(parents=True)
    monkeypatch.setattr(gateway_windows, '_assert_windows', lambda: None)
    monkeypatch.setattr(gateway_windows, 'get_task_script_path', lambda: script)
    monkeypatch.setattr(gateway_windows, '_launcher_settings', lambda: (sys.executable, str(home), str(home), ''))
    launcher = gateway_windows._write_task_script().with_suffix('.vbs')
    raw = launcher.read_bytes()
    assert raw.startswith(codecs.BOM_UTF16_LE) and str(home) in raw.decode('utf-16')
    user = 'DOMAIN\\owner'
    xml = gateway_windows._build_scheduled_task_xml('Hermes_Gateway', launcher, user)
    verify_windows_task(xml, home, user, 'S-1-5-21-123')
    launcher.write_bytes(raw.decode('utf-16').encode('utf-8'))
    verify_windows_task(xml, home, user, 'S-1-5-21-123')


@pytest.mark.parametrize("installed", [True, False])
def test_task_discovery_skips_listing_lines_that_are_not_task_rows(tmp_path, monkeypatch, installed):
    """An orphaned TaskCache entry (OEM leftovers) makes ``schtasks /Query /FO CSV`` print a localized
    one-field diagnostic among the rows (#142140). That refused every cold start with
    service_state_unknown, task or not. Such lines are skipped; one naming our task still never counts."""
    from types import SimpleNamespace
    from hermes_cli import gateway_runtime_service as service
    from hermes_cli.gateway_windows import _build_scheduled_task_xml

    home = tmp_path / "profile"
    home.mkdir()
    script = _installed_vbs(home, str(home))
    name = "Hermes_Gateway_" + service.service_suffix(home)
    account, sid = "DESKTOP-1\\owner", "S-1-5-21-123"
    listing = ('"\\Microsoft\\Windows\\Defrag\\ScheduledDefrag","N/A","Ready"\r\n'
               '错误: 任务映像已损坏或已篡改。\r\n'
               f'"\\{name}","N/A"\r\n')
    if installed:
        listing += f'"\\{name}","N/A","Ready"\r\n'
    # whoami first: it is queried with /FO CSV too.
    out = {"whoami.exe": f'"{account}","{sid}"\r\n', "/XML": _build_scheduled_task_xml(name, script, account),
           "/FO": listing}
    queries = []

    def run(argv, *_args, **_kwargs):
        queries.append(argv)
        return SimpleNamespace(returncode=0, stdout=next(text for key, text in out.items() if key in argv).encode())

    monkeypatch.setattr(service, "_run", run)
    found = service._windows(home, time.monotonic() + 5)
    if installed:
        assert found is not None and found.start_argv == ("schtasks.exe", "/Run", "/TN", name)
    else:
        assert found is None and len(queries) == 1


@pytest.mark.platforms("macos")
@pytest.mark.parametrize("case,reason", [("loaded_good_disk_wrong", None), ("loaded_wrong_disk_good", "profile_mismatch"), ("bootstrap", None)])
def test_native_launchd_checks_loaded_job_before_disk(case, reason, tmp_path, monkeypatch):
    import plistlib
    import pwd
    from types import SimpleNamespace
    from hermes_cli import gateway_runtime_service as service
    home = tmp_path / 'profile'
    home.mkdir(mode=0o700)
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setattr(pwd, 'getpwuid', lambda uid: SimpleNamespace(pw_dir=str(tmp_path), pw_name="owner"))
    label = 'ai.hermes.gateway' + ('-' + service.service_suffix(home) if service.service_suffix(home) else '')
    plist = tmp_path / 'Library/LaunchAgents' / (label + '.plist')
    plist.parent.mkdir(parents=True)
    argv = [sys.executable, '-m', 'hermes_cli.main', 'gateway', 'run']
    disk_home = tmp_path / 'wrong' if case == 'loaded_good_disk_wrong' else home
    plist.write_bytes(plistlib.dumps(dict(Label=label, ProgramArguments=argv,
        EnvironmentVariables=dict(HERMES_HOME=str(disk_home), HERMES_SUPERVISED_CHILD='1'))))
    original = plist.read_bytes()
    loaded_home = tmp_path / 'wrong' if case == 'loaded_wrong_disk_good' else home
    output = 'gui/' + str(os.getuid()) + '/' + label + ' = {\n\tstate = not running\n\tprogram = ' + argv[0] + '\n\targuments = {\n' + '\n'.join('\t\t' + arg for arg in argv) + '\n\t}\n\tenvironment = {\n\t\tHERMES_HOME => ' + str(loaded_home) + '\n\t\tHERMES_SUPERVISED_CHILD => 1\n\t}\n}'
    peer = tmp_path / 'supervisor.py'
    peer.write_text('import sys\n' + f'output={output!r}\nbootstrap={case == "bootstrap"!r}\n' +
        'if "print" in sys.argv:\n sys.exit(113) if bootstrap or any(a.startswith("user/") for a in sys.argv) else print(output)\n', encoding='utf-8')
    actual = subprocess.run
    calls = []
    def boundary(argv, **kw):
        assert argv[0] == 'launchctl'
        calls.append(argv)
        return actual([sys.executable, str(peer), *argv[1:]], **kw)
    monkeypatch.setattr(subprocess, 'run', boundary)
    if reason:
        with pytest.raises(service.RuntimeStartError, match=reason):
            service.discover_existing_gateway_service(home, deadline=time.monotonic()+5)
        assert all(a[1] == 'print' for a in calls)
    else:
        found = service.discover_existing_gateway_service(home, deadline=time.monotonic()+5)
        assert found is not None
        service.start_existing_gateway_service(found, deadline=time.monotonic()+5)
        assert calls[-1][1] == ('bootstrap' if case == 'bootstrap' else 'kickstart')
    assert plist.read_bytes() == original


@pytest.mark.platforms("windows")
@pytest.mark.parametrize("wrong", [False, True])
def test_native_task_query_uses_installed_xml_and_vendor_launcher(wrong, tmp_path, monkeypatch):
    from hermes_cli import gateway_runtime_service as service
    from hermes_cli.gateway_windows import _build_gateway_vbs_script, _build_scheduled_task_xml
    home = tmp_path / 'profile'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    script = home / 'gateway.vbs'
    # newline='' mirrors the installer's _atomic_write: the template is already CRLF and
    # Windows text mode would otherwise double it to \r\r\n, which is not the vendor template.
    script.write_text(_build_gateway_vbs_script(sys.executable, str(home), str(home), ''), encoding='utf-8', newline='')
    original = script.read_bytes()
    # whoami is read-only native account evidence; no task-manager mutation.
    identity = subprocess.run(['whoami.exe', '/USER', '/FO', 'CSV', '/NH'], stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=False)
    from hermes_cli.gateway_windows import _schtasks_encoding
    import csv
    _account, sid = next(csv.reader(identity.stdout.decode(_schtasks_encoding()).splitlines()))
    suffix = service.service_suffix(home)
    name = 'Hermes_Gateway' + ('_' + suffix if suffix else '')
    xml = _build_scheduled_task_xml(name, script, 'S-1-5-18' if wrong else sid)
    # schtasks is a stand-in. Return its wire bytes directly instead of spending
    # the discovery budget starting a Python interpreter for each query.
    row = f'"\\{name}","N/A","Ready"\r\n'.encode('ascii')
    actual = subprocess.run
    calls = []

    def boundary(argv, **kw):
        if argv[0] == 'whoami.exe':
            return actual(argv, **kw)
        assert argv[0] == 'schtasks.exe'
        calls.append(argv)
        if '/XML' in argv:
            out = xml.encode('utf-16')
        elif '/Query' in argv:
            out = row
        else:
            assert '/Run' in argv
            out = b''
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr=b'')

    monkeypatch.setattr(subprocess, 'run', boundary)
    if wrong:
        with pytest.raises(service.RuntimeStartError, match='service_account_mismatch'):
            service.discover_existing_gateway_service(home, deadline=time.monotonic()+5)
        assert not any('/Run' in a for a in calls)
    else:
        found = service.discover_existing_gateway_service(home, deadline=time.monotonic()+5)
        assert found is not None
        service.start_existing_gateway_service(found, deadline=time.monotonic()+5)
        assert sum('/Run' in a for a in calls) == 1
    assert script.read_bytes() == original


@pytest.mark.platforms("linux")
def test_service_definition_reads_reject_fifo_without_waiting(tmp_path):
    from hermes_cli.gateway_runtime_service_identity import read_definition
    regular = tmp_path / 'regular'
    regular.write_bytes(b'installed definition')
    assert read_definition(regular) == regular.read_bytes()
    fifo = tmp_path / 'fifo'
    os.mkfifo(fifo, 0o600)
    with pytest.raises(ValueError, match='service_identity_unverified'):
        read_definition(fifo)


@pytest.mark.parametrize("outer", ["python", "echo"])
def test_gateway_wrapper_requires_actual_python_entrypoint(outer, tmp_path):
    from hermes_cli.gateway_runtime_service_identity import verify_gateway_argv
    argv = [sys.executable if outer == 'python' else '/bin/echo', '-m', 'hermes_cli.stderr_timestamp', '--error-log', str(tmp_path / 'error.log'), '--', sys.executable, '-m', 'hermes_cli.main', 'gateway', 'run']
    if outer == 'echo':
        with pytest.raises(ValueError, match='service_identity_unverified'):
            verify_gateway_argv(argv, tmp_path)
    else:
        verify_gateway_argv(argv, tmp_path)


def test_android_python_reaches_the_unmanaged_start(tmp_path, monkeypatch):
    """Termux is supported and has no service manager; Python 3.13+ there reports
    sys.platform == "android". Ensure must start the gateway unmanaged, not refuse the platform."""
    from hermes_cli import gateway_runtime as runtime, gateway_runtime_service as service, gateway_runtime_start as start

    home = tmp_path / "profile"
    home.mkdir(mode=0o700)
    spawned = []
    monkeypatch.setattr(service.sys, "platform", "android")
    monkeypatch.setattr(service, "_run", lambda *a, **k: pytest.fail("no supervisor to query on Android"))
    monkeypatch.setattr(runtime, "discover_gateway_endpoint", lambda *a, **k: runtime.GatewayDiscovery("absent"))
    monkeypatch.setattr(start, "spawn_unmanaged_gateway", lambda target, **k: spawned.append(Path(target)))
    result = runtime.ensure_gateway_runtime(home, timeout=0.3)
    assert result.reason_code != "unsupported_supervisor_platform"
    assert spawned == [home.resolve()]


def test_s6_runtime_ensure_starts_the_registered_gateway_slot(tmp_path, monkeypatch):
    """A Docker TUI client starts its s6 gateway instead of probing systemd."""
    from hermes_cli import gateway_runtime_service as service
    from hermes_cli import service_manager

    home = tmp_path / "data"
    home.mkdir()
    scandir = tmp_path / "run-service"
    (scandir / "gateway-default").mkdir(parents=True)
    started = []

    class FakeS6ServiceManager:
        def __init__(self):
            self.scandir = scandir

        def is_running(self, name):
            assert name == "gateway-default"
            return False

        def start(self, name):
            started.append(name)

    monkeypatch.setattr(service.gateway_service_inputs, "_s6_running", lambda: True)
    monkeypatch.setattr(service_manager, "S6ServiceManager", FakeS6ServiceManager)
    read_text = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda path, *args, **kwargs: (
        str(home) if str(path).replace("\\", "/") == "/run/s6/container_environment/HERMES_HOME"
        else read_text(path, *args, **kwargs)))
    monkeypatch.setattr(service, "_systemd", lambda *_args: pytest.fail("s6 must not probe systemd"))

    found = service.discover_existing_gateway_service(home, deadline=time.monotonic() + 5)

    assert found is not None and found.backend == "s6"
    service.start_existing_gateway_service(found, deadline=time.monotonic() + 5)
    assert started == ["gateway-default"]


def test_s6_command_timeout_ends_at_the_runtime_deadline(tmp_path, monkeypatch):
    """A hung s6-svstat or s6-svc reaches ensure as its deadline, not an uncaught TimeoutExpired."""
    from hermes_cli import gateway_runtime_service as service
    from hermes_cli import service_manager

    home = tmp_path / "data"
    home.mkdir()
    scandir = tmp_path / "run-service"
    (scandir / "gateway-default").mkdir(parents=True)

    def hang(cmd, *_args, timeout=5, **_kwargs):
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(service.gateway_service_inputs, "_s6_running", lambda: True)
    monkeypatch.setattr(service_manager, "_s6_run", hang)
    monkeypatch.setattr(service_manager.S6ServiceManager, "__init__",
                        lambda self: setattr(self, "scandir", scandir))
    read_text = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda path, *args, **kwargs: (
        str(home) if str(path).replace("\\", "/") == "/run/s6/container_environment/HERMES_HOME"
        else read_text(path, *args, **kwargs)))

    with pytest.raises(TimeoutError):
        service.discover_existing_gateway_service(home, deadline=time.monotonic() + 5)
    stopped = service.ExistingService("s6", ("gateway-default",), False)
    with pytest.raises(TimeoutError):
        service.start_existing_gateway_service(stopped, deadline=time.monotonic() + 5)


def test_windows_startup_folder_entry_still_restarts_a_stopped_owner(tmp_path, monkeypatch):
    """The Startup-folder fallback is login persistence only (no start verb, no identity): with it
    present and no Scheduled Task registered, ensure takes the same detached direct spawn manual
    `hermes gateway start` uses instead of refusing until the next login."""
    from types import SimpleNamespace
    from hermes_cli import gateway_runtime as runtime, gateway_runtime_service as service, gateway_runtime_start as start
    from hermes_cli import gateway_windows

    home = tmp_path / "profile"
    home.mkdir(mode=0o700)
    startup = tmp_path / "Startup"
    startup.mkdir()
    (startup / f"Hermes_Gateway_{service.service_suffix(home)}.vbs").write_text("' fallback\r\n")
    monkeypatch.setattr(gateway_windows, "_startup_dir", lambda: startup)
    queries, spawned = [], []
    monkeypatch.setattr(service, "_run", lambda argv, *a, **k: queries.append(argv) or SimpleNamespace(returncode=0, stdout=b""))
    monkeypatch.setattr(service.sys, "platform", "win32")
    monkeypatch.setattr(runtime, "discover_gateway_endpoint", lambda *a, **k: runtime.GatewayDiscovery("absent"))
    monkeypatch.setattr(start, "spawn_unmanaged_gateway", lambda target, **k: spawned.append(Path(target)))
    result = runtime.ensure_gateway_runtime(home, timeout=0.3)
    assert result.reason_code != "startup_service_requires_login"
    assert spawned == [home.resolve()]
    assert all(argv[:2] == ["schtasks.exe", "/Query"] for argv in queries)  # nothing installed or run


@pytest.mark.platforms("windows")
def test_task_discovery_reads_localized_schtasks_output(tmp_path, monkeypatch):
    """A localized host (zh-CN, console cp936) with Python in UTF-8 mode: schtasks and whoami write
    cp936 bytes, and /XML declares UTF-16 over them with the defaults elided (#139083, #139013).
    The installed task must still be verified, not refused as service_identity_unverified."""
    from types import SimpleNamespace
    from hermes_cli import gateway_runtime_service as service, gateway_windows
    from hermes_cli.gateway_windows import _build_scheduled_task_xml

    home = tmp_path / "profile"
    home.mkdir()
    script = _installed_vbs(home, str(home))
    name = "Hermes_Gateway_" + service.service_suffix(home)
    account, sid = "DESKTOP-1\\\u65b9\u821f", "S-1-5-21-123"
    # whoami first: it is queried with /FO CSV too.
    out = {"whoami.exe": f'"{account}","{sid}"\r\n', "/XML": _as_schtasks_exports(
        _build_scheduled_task_xml(name, script, account)), "/FO": f'"\\{name}","N/A","\u5c31\u7eea"\r\n'}
    # The console code page this host would report; the bytes below are what such a console writes.
    monkeypatch.setattr(gateway_windows, "_windows_console_encodings", lambda: ["cp936"])

    def run(argv, *_args, encoding=None, **_kwargs):
        # Windows subprocess decodes text in a reader thread: a decode error there leaves stdout None
        # (main then read an empty task list and fell through to an unmanaged spawn), it does not raise.
        data = next(text for key, text in out.items() if key in argv).encode("cp936")
        if encoding:
            try:
                data = data.decode(encoding)
            except UnicodeDecodeError:
                data = None
        return SimpleNamespace(returncode=0, stdout=data)

    monkeypatch.setattr(service, "_run", run)
    found = service.discover_existing_gateway_service(home, deadline=time.monotonic() + 5)
    assert found is not None and found.start_argv == ("schtasks.exe", "/Run", "/TN", name)


def _generated_installer(tmp_path, monkeypatch, home):
    import shlex
    from hermes_cli import _launchers, gateway, gateway_service_inputs

    home.mkdir(parents=True, exist_ok=True)
    root = tmp_path / "checkout"
    root.mkdir(exist_ok=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(gateway, "PROJECT_ROOT", root)
    monkeypatch.setattr(gateway_service_inputs, "project_root", lambda: root)
    monkeypatch.setattr(gateway, "get_hermes_home", lambda: home)
    monkeypatch.setattr(gateway, "get_python_path", lambda: sys.executable)
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert _launchers.resolve_store_python(root) is None
    assert _launchers.sealed_service_launcher(root) is None
    args = [*shlex.split(gateway._profile_arg(str(home))), "gateway", "run"]
    argv = _launchers.installation_command(root, args, python=sys.executable, home=str(home.resolve()))
    assert "ExecStart=" + gateway._systemd_command(argv) in gateway.generate_systemd_unit().splitlines()
    return argv


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("suffix", ["root", "root with spaces", "root/profiles/worker"])
def test_systemd_installer_identity_from_exec_record(tmp_path, monkeypatch, suffix):
    """Generated installer-array check. Actual exec evidence requires the isolated manager drill."""
    import inspect
    from hermes_cli import _launchers, gateway
    from hermes_cli.gateway_runtime_service_identity import Unverified, verify_gateway_argv

    home = tmp_path / suffix
    argv = _generated_installer(tmp_path, monkeypatch, home)
    default = _launchers.installation_command(gateway.PROJECT_ROOT, argv[4:], python=sys.executable)
    context = {"user_systemd": True} if "user_systemd" in inspect.signature(verify_gateway_argv).parameters else {}
    verify_gateway_argv(default, home, **context)
    verify_gateway_argv(argv, home, **context)
    with pytest.raises(Unverified):
        verify_gateway_argv(argv, home)
    for other in (
        _launchers.installation_command(gateway.PROJECT_ROOT, argv[4:], python=sys.executable, home=str(tmp_path)),
        _launchers.installation_command(tmp_path, argv[4:], python=sys.executable, home=str(home)),
        [str(tmp_path / Path(sys.executable).name), *argv[1:]],
        [*argv[:3], argv[3] + " ", *argv[4:]],
        [*argv[:3], argv[3].replace("hermes_cli.main", "other"), *argv[4:]],
        [*argv[:4], "--quiet", *argv[4:]],
        [*argv, "--quiet"],
        [*argv, "--profile", "other"],
        [*argv, "--profile", "worker", "--profile", "worker"],
        [sys.executable, "-m", "hermes_cli.stderr_timestamp", "--error-log", "file", "--", *argv],
    ):
        with pytest.raises(ValueError):
            verify_gateway_argv(other, home, **context)


def _inert_bus(argv, args, case="", repeated=False):
    if "GetNameOwner" in args:
        return {"type": "s", "data": [":1.21" if repeated and case == "owner" else ":1.20"]}
    if "GetUnit" in args or "LoadUnit" in args:
        name = args[-1].replace("_", "_5f").replace("-", "_2d").replace(".", "_2e")
        if case == "wrong_object" or (repeated and case == "object"):
            name = "other_2eservice"
        return {"type": "o", "data": ["/org/freedesktop/systemd1/unit/" + name]}
    assert "get-property" in args
    extended = args[-1] == "ExecStartEx"
    flags = ["no-env-expand"] if case == "prefix" else []
    if case == "wrong":
        argv = ["/bin/echo", *argv[1:]]
    if case == "empty":
        argv = [*argv, ""]
    if case == "split":
        argv = [*argv[:3], *argv[3].split(), *argv[4:]]
    if case == "disagree" and extended:
        argv = [*argv, "--quiet"]
    row = [argv[0], argv, flags if extended else False, 0, 0, 0, 0, 0, 0, 0]
    return {"type": "a(sasasttttuii)" if extended else "a(sasbttttuii)",
            "data": [row, row] if case == "duplicate" else [row]}


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("user_reply", ["absent", "loaded", "unavailable", "installed", "appeared", "duplicate"])
def test_system_discovery_without_trusted_user_tool(tmp_path, monkeypatch, user_reply):
    from hermes_cli import gateway_runtime_service as svc, gateway_service_inputs

    home = tmp_path / ".hermes"
    unit = "hermes-gateway.service"
    monkeypatch.setattr("hermes_constants.get_real_home", lambda: tmp_path)
    monkeypatch.setattr(svc, "service_suffix", lambda _: "")
    monkeypatch.setattr(gateway_service_inputs, "_s6_running", lambda: False)
    monkeypatch.setattr(svc, "systemd_tool", lambda _: None, raising=False)
    legacy = "/opt/systemd/bin/systemctl"
    monkeypatch.setattr(gateway_service_inputs, "systemctl_command",
                        lambda system: [legacy] if system else ["systemctl", "--user"])
    paths = {Path("/etc/systemd/system") / unit}
    if user_reply == "installed":
        paths.add(gateway_service_inputs.user_systemd_unit_dir() / unit)
    monkeypatch.setattr(svc, "_exists", paths.__contains__)
    calls = []

    def run(args, deadline, **kwargs):
        calls.append(args)
        if args[0] == "/usr/bin/systemctl":
            raise FileNotFoundError(args[0])
        if "--user" in args:
            assert args[:3] == ["systemctl", "--user", "show"]
            if user_reply == "unavailable":
                return subprocess.CompletedProcess(args, 1, "", "manager unavailable")
            if user_reply == "appeared":
                paths.add(gateway_service_inputs.user_systemd_unit_dir() / unit)
            if user_reply == "duplicate":
                return subprocess.CompletedProcess(args, 0, "LoadState=loaded\nLoadState=not-found", "")
            state = "not-found" if user_reply in ("absent", "appeared") else "loaded"
            return subprocess.CompletedProcess(args, 0, f"LoadState={state}", "")
        if "show-environment" in args:
            return subprocess.CompletedProcess(args, 0, "", "")
        assert args[:2] == [legacy, "show"]
        props = dict.fromkeys(svc.SYSTEMD_IDENTITY_PROPERTIES, "")
        props.update(LoadState="loaded", ActiveState="inactive", UnitFileState="enabled",
                     DynamicUser="no", User=str(os.getuid()), Environment=f"HERMES_HOME={home}",
                     ExecStart=f"{{ path={sys.executable} ; argv[]={sys.executable} -m hermes_cli.main gateway run ; ignore_errors=no ; }}")
        return subprocess.CompletedProcess(args, 0, "\n".join(f"{k}={v}" for k, v in props.items()), "")

    monkeypatch.setattr(svc, "_run", run)
    if user_reply == "absent":
        service = svc.discover_existing_gateway_service(home, deadline=time.monotonic() + 5)
        assert service is not None and service.start_argv == (legacy, "--no-ask-password", "start", unit)
        assert [args[0] for args in calls] == ["systemctl", legacy, legacy]
    else:
        with pytest.raises(svc.RuntimeStartError, match="service_manager_unavailable"):
            svc.discover_existing_gateway_service(home, deadline=time.monotonic() + 5)
        assert [args[0] for args in calls] == ([] if user_reply == "installed" else ["systemctl"])


@pytest.mark.platforms("linux")
def test_typed_discovery_requires_a_trusted_busctl(monkeypatch):
    from hermes_cli import gateway_runtime_service as svc

    runtime = f"/run/user/{os.getuid()}"
    monkeypatch.setenv("XDG_RUNTIME_DIR", runtime)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=" + runtime + "/bus")
    monkeypatch.setattr(svc, "systemd_tool", lambda _: None, raising=False)
    monkeypatch.setattr(svc, "_run", lambda *args, **kwargs: pytest.fail("started an unbound command"))
    with pytest.raises(svc.Unverified):
        svc._user_manager_command("hermes-gateway.service", [], [], "", "", time.monotonic() + 5)


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("case", ["inactive", "active", "collected", "load_failure", "prefix", "wrong",
                                  "duplicate", "empty",
                                  "split", "disagree", "missing", "owner", "object", "reload", "env",
                                  "path", "bus", "timeout", "dual", "absent", "unset", "empty_home", "foreign",
                                  "wrong_object", "xdg", "account", "hidden_account", "hidden_legacy"])
def test_systemd_loaded_identity_roundtrip(tmp_path, monkeypatch, case):
    from hermes_cli import gateway as gw, gateway_runtime as rt, gateway_runtime_service as svc
    from hermes_cli import gateway_runtime_start as start, gateway_runtime_multiplex as multiplex
    from hermes_cli import gateway_service_inputs

    monkeypatch.setattr(svc, "systemd_tool", lambda name: f"/usr/bin/{name}")
    home = tmp_path / "root" / "profiles" / "worker"
    configured = tmp_path / "elsewhere/profiles/worker" if case == "foreign" else home
    argv = _generated_installer(tmp_path, monkeypatch, configured)
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    unit = "hermes-gateway-" + svc.service_suffix(home) + ".service"
    config = tmp_path / ("config-xdg" if case == "xdg" else ".config")
    monkeypatch.setattr("hermes_constants.get_real_home", lambda: tmp_path / "account")
    monkeypatch.setattr(svc, "_exists", lambda p: p.is_relative_to(tmp_path) and p.exists())
    if case in ("hidden_account", "hidden_legacy"):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty"))
        config = tmp_path / ("account/.config" if case == "hidden_account" else ".config")
    elif case == "account":
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        config = tmp_path / "account/.config"
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    path = config / "systemd/user" / unit
    if case != "absent":
        path.parent.mkdir(parents=True)
        path.write_text(gw.generate_systemd_unit())
    monkeypatch.setattr(gateway_service_inputs, "systemctl_command",
                        lambda system=False: ["systemctl"] + ([] if system else ["--user"]))
    local = f"/run/user/{os.getuid()}"
    monkeypatch.setenv("XDG_RUNTIME_DIR", local)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=" + ("/tmp/other" if case == "bus" else local + "/bus"))
    monkeypatch.setattr(multiplex, "implied_host_root", lambda _: tmp_path / "root")
    monkeypatch.setattr(multiplex, "multiplexer_serves_home", lambda _: None)
    calls, spawned = [], []
    monkeypatch.setattr(start, "spawn_unmanaged_gateway", lambda target, **kw: spawned.append(target))

    def run(args, deadline, **kw):
        repeated = any(cmd[-1] == args[-1] and cmd[0] == args[0] for cmd in calls)
        calls.append(list(args))
        output = ""
        if "show" in args:
            if case.startswith("hidden_") and "--user" in args:
                return subprocess.CompletedProcess(args, 1, "", "no manager")
            if "--user" not in args and case != "dual":
                return subprocess.CompletedProcess(args, 0, "LoadState=not-found", "")
            display = " ".join(argv) if case != "wrong" else f"{sys.executable} -m hermes_cli.main gateway run"
            if "--user" not in args:
                display = f"{sys.executable} -m hermes_cli.main gateway run"
            props = dict(Id=unit, NeedDaemonReload="yes" if case == "reload" else "no",
                         LoadState="loaded", ActiveState="active" if case == "active" else "inactive",
                         SubState="dead", UnitFileState="enabled", DynamicUser="no", User=str(os.getuid()),
                         Environment=f"HERMES_HOME={home}", PassEnvironment="", UnsetEnvironment="",
                         PAMName="", RootDirectory="", RootImage="", DropInPaths="",
                         ExecStart=f"{{ path={'/bin/false' if case == 'path' else argv[0]} ; argv[]={display} ; ignore_errors=no ; }}")
            if case in ("unset", "empty_home"):
                props["Environment"] = f"HOME={tmp_path} HERMES_HOME={home if case == 'unset' else ''}"
                if case == "unset":
                    props["UnsetEnvironment"] = "HERMES_HOME"
            elif case == "foreign":
                props["Environment"] = f"HERMES_HOME={configured}"
            output = "\n".join(k+"="+v for k,v in props.items())
        elif "show-environment" in args:
            output = "HOME=/other" if case == "env" and repeated else ""
        elif "start" not in args:
            assert args[0] == "/usr/bin/busctl"
            if case == "timeout":
                raise subprocess.TimeoutExpired(args, 1)
            if case == "collected" and "GetUnit" in args:
                # This inactive unit leaves the manager's loaded map between commands.
                return subprocess.CompletedProcess(args, 1, "", "unit is not loaded")
            if case == "load_failure" and "LoadUnit" in args:
                return subprocess.CompletedProcess(args, 1, "", "definition unavailable")
            if case == "missing" and args[-1] == "ExecStartEx":
                return subprocess.CompletedProcess(args, 1, "", "unavailable")
            output = json.dumps(_inert_bus(argv, args, case, repeated))
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(svc, "_run", run)
    valid = case in ("inactive", "active", "collected", "absent", "foreign", "xdg", "account")
    reason = "service_scope_conflict" if case == "dual" else "service_identity_unverified"
    if case.startswith("hidden_"):
        reason = "service_manager_unavailable"
    if valid:
        service = svc.discover_existing_gateway_service(home, deadline=time.monotonic()+5)
        if case in ("absent", "foreign"):
            assert service is None
        else:
            assert service.running == (case == "active")
            assert service.start_argv[-1] == unit and "--user" in service.start_argv
    elif case not in ("unset", "empty_home"):
        with pytest.raises(TimeoutError if case == "timeout" else svc.RuntimeStartError) as exc:
            svc.discover_existing_gateway_service(home, deadline=time.monotonic()+5)
        if case != "timeout":
            assert exc.value.reason == reason
    assert not any("start" in c for c in calls)
    if case in ("collected", "load_failure"):
        lookup = ["/usr/bin/busctl", "--user", "--json=short", "call", ":1.20",
                  "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager", "LoadUnit", "s", unit]
        assert [call for call in calls if "LoadUnit" in call] == [lookup] * (2 if valid else 1)
        assert all("GetUnit" not in call for call in calls)
        if not valid:
            assert calls[-1] == lookup
    calls.clear()
    observations = iter(["absent", "ready"])
    monkeypatch.setattr(rt, "_observe_replacing_stale", lambda *a: rt.GatewayDiscovery(next(observations)))
    monkeypatch.setattr(rt, "discover_gateway_endpoint", lambda *a, **kw: rt.GatewayDiscovery("absent"))
    result = rt.ensure_gateway_runtime(home, timeout=2.0)
    if valid:
        assert result.state == "ready"
    else:
        assert result.reason_code == ("deadline" if case == "timeout" else reason)
    assert len([c for c in calls if "start" in c]) == int(case in ("inactive", "collected", "xdg", "account"))
    assert len(spawned) == int(case in ("absent", "foreign"))


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("entry", ["discover", "ensure"])
@pytest.mark.parametrize("case,expected_budgets", [
    ("before_show", []), ("before_environment", [12]), ("before_bus", [12, 11]),
    ("between_bus_reads", [12, 11, 10]), ("before_conflict_check", list(range(12, 2, -1))),
    ("missing_manager", [12]), ("os_timeout", [12]), ("in_flight", [12]),
])
def test_installed_user_discovery_deadline(tmp_path, monkeypatch, entry, case, expected_budgets):
    """Spend one explicit budget at the subprocess boundary, including gaps between reads."""
    from types import SimpleNamespace
    from hermes_cli import gateway as gw, gateway_runtime as rt, gateway_runtime_service as svc
    from hermes_cli import gateway_runtime_start as start, gateway_runtime_multiplex as multiplex
    from hermes_cli import gateway_runtime_progress as progress, gateway_service_inputs

    monkeypatch.setattr(svc, "systemd_tool", lambda name: f"/usr/bin/{name}")
    home = tmp_path / "root/profiles/worker"
    argv = _generated_installer(tmp_path, monkeypatch, home)
    unit = f"hermes-gateway-{svc.service_suffix(home)}.service"
    path = tmp_path / ".config/systemd/user" / unit
    path.parent.mkdir(parents=True)
    path.write_text(gw.generate_systemd_unit())
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    monkeypatch.setattr(gateway_service_inputs, "_s6_running", lambda: False)
    monkeypatch.setattr(svc, "_exists", lambda p: p == path and p.exists())
    monkeypatch.setattr(multiplex, "multiplexer_serves_home", lambda _: None)
    monkeypatch.setattr(multiplex, "implied_host_root", lambda _: home.parent.parent)
    monkeypatch.setattr(rt, "_observe_replacing_stale", lambda *a: rt.GatewayDiscovery("absent"))
    monkeypatch.setattr(rt, "discover_gateway_endpoint", lambda *a, **kw: rt.GatewayDiscovery("absent"))
    monkeypatch.setattr(start, "spawn_unmanaged_gateway", lambda *a, **kw: pytest.fail("unmanaged start"))
    monkeypatch.setattr(svc, "start_existing_gateway_service", lambda *a, **kw: pytest.fail("manager start"))

    now = 0
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(progress, "time", clock)
    monkeypatch.setattr(svc, "time", clock)
    budgets = []

    def command(system):
        nonlocal now
        if system:
            if case == "before_conflict_check":
                now = 12
            return ["systemctl"]
        if case == "before_show":
            now = 12
        return ["systemctl", "--user"]

    def run(args, *, timeout, **kwargs):
        nonlocal now
        assert "start" not in args
        budgets.append(timeout)
        if case == "missing_manager":
            raise FileNotFoundError(args[0])
        if case == "os_timeout":
            raise TimeoutError("OS timeout with budget left")
        if case == "in_flight":
            raise subprocess.TimeoutExpired(args, timeout)
        if "show" in args:
            props = dict(Id=unit, NeedDaemonReload="no", LoadState="loaded", ActiveState="active",
                         UnitFileState="enabled", DynamicUser="no", User=str(os.getuid()),
                         Environment=f"HERMES_HOME={home}", PassEnvironment="", UnsetEnvironment="",
                         PAMName="", RootDirectory="", RootImage="", DropInPaths="",
                         ExecStart=f"{{ path={argv[0]} ; argv[]={' '.join(argv)} ; ignore_errors=no ; }}")
            output = "\n".join(f"{k}={v}" for k, v in props.items())
        elif "show-environment" in args:
            output = ""
        else:
            assert args[0] == "/usr/bin/busctl"
            output = json.dumps(_inert_bus(argv, args))
        now += 1
        if ((case == "before_environment" and "show" in args)
                or (case == "before_bus" and "show-environment" in args)
                or (case == "between_bus_reads" and "GetNameOwner" in args)):
            now = 12
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(gateway_service_inputs, "systemctl_command", command)
    monkeypatch.setattr(svc, "subprocess", SimpleNamespace(run=run, DEVNULL=subprocess.DEVNULL,
                                                          TimeoutExpired=subprocess.TimeoutExpired))
    unavailable = case in {"missing_manager", "os_timeout"}
    if entry == "discover":
        with pytest.raises(svc.RuntimeStartError if unavailable else TimeoutError) as exc:
            svc.discover_existing_gateway_service(home, deadline=12)
        if unavailable:
            assert exc.value.reason == "service_manager_unavailable"
    else:
        result = rt.ensure_gateway_runtime(home, timeout=12)
        assert (result.state, result.reason_code) == (
            ("inaccessible", "service_manager_unavailable") if unavailable else ("starting", "deadline"))
    assert budgets == expected_budgets


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("configured,managed,watchdog", [(0, None, 0), (37, None, 37), (0, 52, 52)])
def test_unit_generation_defers_browser_transport(tmp_path, configured, managed, watchdog):
    """An installer can render the unit before the bundled providers open transport."""
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text(
        f"gateway:\n  systemd_watchdog_seconds: {configured}\n", encoding="utf-8",
    )
    managed_dir = tmp_path / "managed"
    managed_dir.mkdir()
    if managed is not None:
        (managed_dir / "config.yaml").write_text(
            f"gateway:\n  systemd_watchdog_seconds: {managed}\n", encoding="utf-8",
        )
    root = Path(__file__).resolve().parents[2]
    script = """
import os
import shlex
import sys

root, mode, watchdog = sys.argv[1:]
sys.path.insert(0, root)
http_clients = {"requests", "urllib3"}
assert http_clients.isdisjoint(sys.modules)
imports = set()
refused = []
external = {
    "os.exec", "os.fork", "os.posix_spawn", "os.posix_spawnp", "os.system",
    "socket.bind", "socket.connect", "socket.getaddrinfo", "socket.sendto", "subprocess.Popen",
}

def observe(event, args):
    if event == "import" and args[0] in http_clients:
        imports.add(args[0])
    if event in external:
        refused.append(event)
        raise RuntimeError("unexpected external work during unit generation")

sys.addaudithook(observe)
if mode == "control":
    import requests
    assert "requests" in imports
    sys.exit(0)

from hermes_cli import gateway
from hermes_cli._launchers import installation_command

unit = gateway.generate_systemd_unit().splitlines()
assert gateway.__file__.startswith(root + os.sep)
assert not imports, f"unit generation loaded HTTP clients: {sorted(imports)}"
assert not refused, f"unit generation attempted external work: {refused}"
home = os.environ["HERMES_HOME"]
command = installation_command(
    gateway.PROJECT_ROOT,
    [*shlex.split(gateway._profile_arg(home)), "gateway", "run"],
    python=gateway.get_python_path(),
    home=home,
)
assert unit.count("ExecStart=" + gateway._systemd_command(command)) == 1
if watchdog == "0":
    assert "Type=simple" in unit
    assert not any(line.startswith("WatchdogSec=") for line in unit)
else:
    assert "Type=notify" in unit
    assert f"WatchdogSec={watchdog}s" in unit

from agent import browser_registry, image_gen_registry
from tools.registry import registry

assert browser_registry.get_provider("browser-use") is not None
assert image_gen_registry.get_provider("krea") is not None
assert image_gen_registry.get_provider("xai") is not None
assert registry.get_entry("x_search") is not None
"""
    env = {
        "HOME": str(tmp_path),
        "HERMES_HOME": str(home),
        "HERMES_MANAGED_DIR": str(managed_dir),
        "HERMES_DISABLE_LAZY_INSTALLS": "1",
        "PATH": os.defpath,
        "LANG": "C.UTF-8",
    }
    for mode in ("control", "generate"):
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", script, str(root), mode, str(watchdog)],
            cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, timeout=30, check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
