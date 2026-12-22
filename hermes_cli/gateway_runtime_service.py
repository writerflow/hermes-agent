"""Non-installing service-manager operations for an explicit canonical profile.

The legacy start helpers refresh units, regenerate plists, or fall back to
unmanaged processes. Client startup must not call those helpers.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
import hashlib
import io
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import time
from xml.parsers.expat import ExpatError

from gateway.runtime_contract import RuntimeState
from hermes_cli import gateway_service_inputs
from hermes_cli._subprocess_compat import windows_hide_flags
from hermes_cli.gateway_service_inputs import ForeignRoot, SYSTEMD_IDENTITY_PROPERTIES, Unverified
from hermes_platform.resolver import system_tool
from hermes_platform.resolver.core import systemd_tool


class RuntimeStartError(RuntimeError):
    def __init__(self, reason: str, state: RuntimeState = "inaccessible", *, detail: str | None = None):
        # ``reason`` is the stable code callers match on; ``detail`` is what the user reads.
        super().__init__(reason)
        self.reason, self.state = reason, state
        # One line, bounded: Desktop prints the first line of ``detail`` after the reason code. It echoes
        # service definitions and child output that users paste into reports, so redact before truncating.
        if detail:
            from agent.redact import redact_sensitive_text
            detail = " ".join(redact_sensitive_text(detail, force=True, redact_url_credentials=True).split())[:500]
        self.detail = detail or None


def remaining(deadline: float) -> float:
    budget = deadline - time.monotonic()
    if budget <= 0:
        raise TimeoutError
    return budget


def service_suffix(home: Path) -> str:
    """Host-service suffix for the REQUESTED home, never the initiating client's env.

    Same rule as ``hermes_cli.gateway._profile_suffix``: only the platform-native
    default home owns the bare unit name; ``<root>/profiles/<name>`` yields the
    profile name; any other root (Docker, a temp harness) yields a path hash so a
    custom root can never resolve to the production ``hermes-gateway`` unit.
    """
    from hermes_constants import account_default_hermes_home
    default = account_default_hermes_home().resolve()
    home = home.resolve()
    if home == default:
        return ""
    root = default
    if not home.is_relative_to(default):
        root = home.parent.parent if home.parent.name == "profiles" else home
    if home != root:
        name = gateway_service_inputs.profile_name_from_home(home, root)
        if name:
            return name
    return hashlib.sha256(str(home).encode()).hexdigest()[:8]


@dataclass(frozen=True)
class ExistingService:
    backend: str
    start_argv: tuple[str, ...]
    running: bool = False


class _UserDiscoveryDeadline(Exception):
    """The read budget expired before invocation, distinct from an OS error during the call."""


class _UnsupportedLoadedCommand(Unverified):
    """Identify the fixed diagnostic for a rejected typed command property."""

    def __init__(self, extended: bool):
        super().__init__("unsupported loaded ExecStartEx" if extended else "unsupported loaded ExecStart")


def _run(argv: list[str] | tuple[str, ...], deadline: float, *, encoding: str | None = "utf-8",
         executable: str | None = None, user_discovery: bool = False):
    # *executable*: the program to start, so argv[0] (and the failure detail) keeps the name users know.
    try:
        timeout = remaining(deadline)
    except TimeoutError:
        if user_discovery:
            raise _UserDiscoveryDeadline from None
        raise
    return subprocess.run(argv, executable=executable, stdin=subprocess.DEVNULL, capture_output=True,
                          text=encoding is not None, encoding=encoding, errors="strict" if encoding else None,
                          creationflags=windows_hide_flags(), timeout=timeout, check=False)


def _verify_binding(verify, *args, **kwargs):
    try:
        return verify(*args, **kwargs)
    except (ValueError, TypeError, KeyError, AttributeError, ExpatError) as exc:
        reason = str(exc)
        if reason in {"profile_mismatch", "service_account_mismatch", "service_disabled"}:
            raise RuntimeStartError(reason) from None
        raise RuntimeStartError("service_identity_unverified", detail=_unverified_detail(exc)) from None


def _unverified_detail(exc: Exception) -> str:
    return getattr(exc, "check", None) or f"{type(exc).__name__} while reading the service definition: {exc}"


def _child_failure(argv: list[str] | tuple[str, ...], code: int, output: str) -> str:
    first = next((line.strip() for line in (output or "").splitlines() if line.strip()), "no output")
    return f"{' '.join(argv)} exited {code}: {first}"


def _exists(path: Path) -> bool:
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def _user_manager_command(unit: str, command: list[str], show: list[str], initial: str,
                          environment: str, deadline: float) -> list[str]:
    """Sample the user manager's argv without splitting its display representation."""
    import json
    import re

    busctl = systemd_tool("busctl")
    if busctl is None:
        raise Unverified("unavailable typed user service manager")
    runtime = f"/run/user/{os.getuid()}"  # windows-footgun: ok — native systemd only
    address = "unix:path=" + runtime + "/bus"

    def check_bus():
        if (os.environ.get("XDG_RUNTIME_DIR") != runtime
                or os.environ.get("DBUS_SESSION_BUS_ADDRESS", address) != address):
            raise Unverified("unexpected user service bus")

    def query(signature, *args):
        check_bus()
        result = _run([busctl, "--user", "--json=short", *args], deadline, user_discovery=True)
        if result.returncode:
            raise Unverified("unavailable loaded service identity")
        try:
            doc = json.loads(result.stdout)
        except json.JSONDecodeError:
            raise Unverified("malformed loaded service identity") from None
        if (not isinstance(doc, dict) or doc.get("type") != signature
                or not isinstance(doc.get("data"), list) or len(doc["data"]) != 1):
            raise Unverified("unexpected user manager reply")
        return doc["data"][0]

    def manager():
        owner = query("s", "call", "org.freedesktop.DBus", "/org/freedesktop/DBus",
                      "org.freedesktop.DBus", "GetNameOwner", "s", "org.freedesktop.systemd1")
        if not isinstance(owner, str) or not re.fullmatch(r":\d+\.\d+", owner):
            raise Unverified("unidentified user manager")
        # An inactive installed unit may be collected between manager reads.
        path = query("o", "call", owner, "/org/freedesktop/systemd1",
                     "org.freedesktop.systemd1.Manager", "LoadUnit", "s", unit)
        # systemd escapes non-alphanumerics bytewise. Our names start with "hermes".
        label = "".join(chr(b) if chr(b).isascii() and chr(b).isalnum() else f"_{b:02x}"
                        for b in unit.encode())
        if path != "/org/freedesktop/systemd1/unit/" + label:
            raise Unverified("invalid user service object")
        return owner, path

    owner, path = manager()

    def loaded(extended):
        key = "ExecStartEx" if extended else "ExecStart"
        row = query("a(sasasttttuii)" if extended else "a(sasbttttuii)", "get-property",
                    owner, path, "org.freedesktop.systemd1.Service", key)
        if (not isinstance(row, list) or len(row) != 10 or any(type(x) is not int for x in row[3:])
                or not isinstance(row[1], list) or not row[1] or row[0] != row[1][0]
                or any(not isinstance(x, str) or "\0" in x or "$" in x for x in row[1])
                or (row[2] != [] if extended else row[2] is not False)):
            raise _UnsupportedLoadedCommand(extended)
        return row[1]

    argv = loaded(False)
    if loaded(True) != argv:
        raise Unverified("loaded command properties disagree")
    after = _run(show, deadline, user_discovery=True)
    env = _run([*command, "show-environment"], deadline, user_discovery=True)
    if (after.returncode or env.returncode or after.stdout != initial or env.stdout != environment
            or manager() != (owner, path)):
        raise Unverified("user service changed during discovery")
    return argv


def _systemd_scope_properties(result, *, installed: bool, trusted_probe: bool) -> dict[str, str] | None:
    lines = result.stdout.splitlines()
    if not trusted_probe:
        # The legacy optional probe can report an empty scope. A loaded user
        # unit still needs the trusted client before it can be verified.
        load_states = [line for line in lines if line.startswith("LoadState=")]
        if not installed and result.returncode == 0 and load_states == ["LoadState=not-found"]:
            return None
        raise RuntimeStartError("service_manager_unavailable")
    props = dict(line.split("=", 1) for line in lines if "=" in line)
    state = props.get("LoadState")
    if not installed and (result.returncode or state == "not-found"):
        return None
    if result.returncode or state != "loaded":
        raise RuntimeStartError("service_manager_unavailable")
    return props


def _systemd(home: Path, deadline: float) -> ExistingService | None:
    gateway_service_inputs.complete_posix_path()
    if gateway_service_inputs._s6_running():
        raise RuntimeStartError("external_supervisor")
    suffix = service_suffix(home)
    unit = f"hermes-gateway{'-' + suffix if suffix else ''}.service"
    from hermes_constants import get_real_home

    # Installation follows XDG, but a later caller can have different XDG and
    # profile-local HOME values. Keep the account and legacy locations visible.
    user_paths = {gateway_service_inputs.user_systemd_unit_dir() / unit,
                  Path(get_real_home()) / ".config/systemd/user" / unit,
                  Path.home() / ".config/systemd/user" / unit}
    system_paths = (Path("/etc/systemd/system") / unit, Path("/usr/lib/systemd/system") / unit,
                    Path("/lib/systemd/system") / unit)
    # On non-systemd hosts there is no manager to own transient units. Installed
    # definitions still count: a broken manager is not permission to bypass one.
    # Every Hermes entrypoint ensures the gateway, so a host with no installed unit must not
    # touch the service manager at all (a headless runner has no user bus to answer it).
    # With a unit installed anywhere, both scopes are asked: two claiming the name is a conflict.
    user_installed = any(_exists(p) for p in user_paths)
    if not user_installed and not any(_exists(p) for p in system_paths):
        return None
    trusted_user_tool = systemd_tool("systemctl")
    if user_installed and trusted_user_tool is None:
        raise RuntimeStartError("service_manager_unavailable")
    installation_root = gateway_service_inputs.project_root()
    found = []
    for system in (False, True):
        command = gateway_service_inputs.systemctl_command(system)
        if not system and trusted_user_tool is not None and command == ["systemctl", "--user"]:
            command = [trusted_user_tool, "--user"]
        properties = ["LoadState", "ActiveState", "SubState", "UnitFileState", *SYSTEMD_IDENTITY_PROPERTIES]
        if not system:
            properties.extend(("Id", "NeedDaemonReload"))
        show = [*command, "show", unit, "--no-pager", "--all", "--property=" + ",".join(properties)]
        result = _run(show, deadline, user_discovery=user_installed)
        scope_paths = system_paths if system else user_paths
        props = _systemd_scope_properties(result, installed=any(_exists(p) for p in scope_paths),
                                         trusted_probe=system or trusted_user_tool is not None)
        if props is None:
            continue
        if props.get("UnitFileState") in {"masked", "masked-runtime"}:
            raise RuntimeStartError("service_masked")
        state = props.get("ActiveState")
        if state == "deactivating":
            raise RuntimeStartError("service_draining", "draining")
        if state not in {"inactive", "active", "activating", "reloading", "failed"}:
            raise RuntimeStartError("service_state_unknown")
        if state == "failed":
            raise RuntimeStartError("service_failed")
        environment = _run([*command, "show-environment"], deadline, user_discovery=user_installed)
        if environment.returncode:
            raise RuntimeStartError("service_identity_unverified", detail=_child_failure(
                [*command, "show-environment"], environment.returncode, environment.stderr or environment.stdout))
        try:
            loaded = None
            if not system:
                if props.get("Id") != unit or props.get("NeedDaemonReload") != "no":
                    raise ValueError("unknown or stale user service")
                loaded = _user_manager_command(unit, command, show, result.stdout, environment.stdout, deadline)
            from hermes_cli.gateway_runtime_service_identity import verify_systemd

            verify_systemd(props, environment.stdout, home, system=system, loaded=loaded,
                           installation_root=installation_root)
        except ForeignRoot:
            # A unit named like ours but pinned to another HOME root belongs to a
            # different install (a sandbox HOME beside a real one); it neither serves
            # nor blocks this home.
            continue
        except _UnsupportedLoadedCommand as exc:
            refusal = RuntimeStartError("service_identity_unverified")
            refusal.detail = exc.check
            raise refusal from None
        except ValueError as exc:
            reason = str(exc)
            if reason in {"profile_mismatch", "service_account_mismatch"}:
                raise RuntimeStartError(reason) from None
            raise RuntimeStartError("service_identity_unverified", detail=_unverified_detail(exc)) from None
        found.append(ExistingService("systemd", tuple([*command, "--no-ask-password", "start", unit]),
                                     state != "inactive"))
    if len(found) > 1:
        raise RuntimeStartError("service_scope_conflict", "conflict")
    return found[0] if found else None


def _s6(home: Path, deadline: float) -> ExistingService | None:
    """Find the container gateway slot that owns ``home``.

    TUI clients call ``ensure_gateway_runtime`` inside the Docker image too.
    They must request that s6 starts the registered slot, rather than falling
    through the Linux systemd probe and treating s6 as inaccessible.
    """
    from hermes_cli.service_manager import S6ServiceManager
    from hermes_cli.gateway_runtime_multiplex import implied_host_root

    # with-contenv is also the service run script's authority. The initiating
    # client may have selected a named profile or a different install root.
    try:
        container_home = Path("/run/s6/container_environment/HERMES_HOME").read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError) as exc:
        raise RuntimeStartError("service_identity_unverified",
                                detail=f"cannot read the container's HERMES_HOME: {exc}") from None
    if not container_home:
        raise RuntimeStartError("service_identity_unverified", detail="the container's HERMES_HOME is empty")
    root = Path(container_home).resolve()
    home = home.resolve()
    if home != root and home.parent != root / "profiles":
        raise RuntimeStartError("profile_mismatch")
    # A normal named profile belongs to the root multiplexer. Returning None
    # lets ensure select its host, including a first boot with no saved verdict.
    if home != root and implied_host_root(home) == root:
        return None
    profile = "default" if home == root else home.name
    manager = S6ServiceManager()
    service_name = f"gateway-{profile}"
    if not (manager.scandir / service_name).is_dir():
        raise RuntimeStartError("service_manager_unavailable")
    return ExistingService("s6", (service_name,), manager.is_running(service_name))


def _launchd(home: Path, deadline: float) -> ExistingService | None:
    import pwd

    gateway_service_inputs.complete_posix_path()
    suffix = service_suffix(home)
    label = f"ai.hermes.gateway{'-' + suffix if suffix else ''}"
    account = pwd.getpwuid(os.getuid())  # windows-footgun: ok — native launchd only
    account_home = Path(account.pw_dir)
    plist = account_home / "Library/LaunchAgents" / f"{label}.plist"
    from hermes_cli.gateway_runtime_service_identity import verify_launchd_loaded, verify_launchd_plist, read_definition
    installed = _exists(plist)
    domains = [f"gui/{os.getuid()}", f"user/{os.getuid()}"]  # windows-footgun: ok — native launchd only
    found = []
    loaded = []
    for domain in domains:
        result = _run(["launchctl", "print", f"{domain}/{label}"], deadline)
        if result.returncode == 0:
            loaded.append(result.stdout)
            found.append(ExistingService("launchd", ("launchctl", "kickstart", f"{domain}/{label}"),
                                         "state = running" in result.stdout))
            continue
        # launchctl's native absent-service code; other errors retain uncertainty.
        if result.returncode != 113:
            raise RuntimeStartError("service_manager_unavailable")
    if len(found) > 1:
        raise RuntimeStartError("service_scope_conflict", "conflict")
    if found:
        _verify_binding(verify_launchd_loaded, loaded[0], home, uid=os.getuid(), username=account.pw_name)  # windows-footgun: ok — native launchd only
        return found[0]
    if installed:
        definition = _verify_binding(plistlib.loads, read_definition(plist))
        _verify_binding(verify_launchd_plist, definition, label, home)
        # Load ONLY the existing file, never bootout/rewrite or kickstart -k.
        return ExistingService("launchd", ("launchctl", "bootstrap", domains[0], str(plist)))
    return None


def _windows_task_name(home: Path) -> str:
    suffix = service_suffix(home)
    return f"Hermes_Gateway{'_' + suffix if suffix else ''}"


def refresh_ready_owner_launcher(home: Path, observed) -> None:
    """Repair a ready owner's logon launcher (``refresh_dead_launcher``). Ensure returns a ready owner
    before discovery, yet one can run on the new payload while its launcher still names the deleted
    interpreter: started by ``hermes gateway start``, or the old payload removed once it outlived it."""
    if observed.state != "ready" or sys.platform != "win32":
        return
    from hermes_cli.gateway_runtime import control_home_for
    from hermes_cli.gateway_windows_store import refresh_dead_launcher
    owner = control_home_for(home, observed.endpoint)
    refresh_dead_launcher(owner, _windows_task_name(owner))


def _windows(home: Path, deadline: float) -> ExistingService | None:
    from hermes_cli.gateway_windows import _decode_schtasks_output
    from hermes_cli.gateway_windows_store import launcher_blocked, refresh_dead_launcher
    name = _windows_task_name(home)
    # Before the task runs it, and for the next logon: a Store update deletes the launcher's interpreter.
    refresh_dead_launcher(home, name)

    def query(refusal: str, *argv: str, executable: str | None = None) -> str:
        # schtasks/whoami write the console code page, and /XML declares UTF-16 over those bytes:
        # decode like the drift check does (#116193) instead of the locale codec or raw bytes (#139083).
        result = _run(list(argv), deadline, encoding=None, executable=executable)
        if result.returncode:
            output = _decode_schtasks_output(result.stderr or result.stdout or b"")
            raise RuntimeStartError(refusal, detail=_child_failure(argv, result.returncode, output))
        return _decode_schtasks_output(result.stdout or b"")

    rows = csv.reader(io.StringIO(query("service_manager_unavailable", "schtasks.exe", "/Query", "/FO", "CSV", "/NH")))
    # Orphaned TaskCache entries print localized one-field diagnostics among the rows (#142140). Only a
    # well-formed row can name our task, so skipping the rest can only fall through to the unmanaged path.
    if any(len(row) == 3 and row[0].lstrip("\\") == name for row in rows):
        from hermes_cli.gateway_runtime_service_identity import LogonOnlyTask, verify_windows_task
        unverified = "service_identity_unverified"
        definition = query(unverified, "schtasks.exe", "/Query", "/TN", name, "/XML")
        # By path: Git for Windows' GNU whoami (rejects /USER) can come first by bare name (#157356).
        accounts = list(csv.reader(io.StringIO(query(unverified, "whoami.exe", "/USER", "/FO", "CSV", "/NH",
                                                     executable=system_tool("whoami.exe")))))
        if len(accounts) != 1 or len(accounts[0]) != 2:
            raise RuntimeStartError("service_identity_unverified", detail=(
                f"whoami.exe /USER printed {len(accounts)} row(s) of {[len(row) for row in accounts]} field(s), "
                "expected one account and SID"))
        try:
            _verify_binding(verify_windows_task, definition, home, *accounts[0], task_name=name)
        except LogonOnlyTask:
            # The registration installers made before the wscript launcher still runs this home's .cmd
            # wrapper, with a logon trigger and no restart policy. Running it would open a console
            # window, so it is left for the next logon like a Startup-folder entry (below). Re-registering
            # it is `hermes gateway start` / `install`, never client startup.
            return None
        if launcher_blocked(home, name):
            # A Store install with its app execution alias off (else the repair above replaced this
            # launcher): the task cannot start Python inside the package, the unmanaged start can.
            return None
        return ExistingService("windows", ("schtasks.exe", "/Run", "/TN", name))
    # A Startup-folder entry (the fallback when Scheduled Task install was declined/blocked) is login
    # persistence only, with no start verb or identity to verify. Starting a stopped owner is the
    # same detached direct spawn manual `hermes gateway start` uses beside it; the unmanaged path
    # pins the explicit home and refuses a job-bound (no-breakaway) child, and the runtime lock
    # plus host attach arbitrate against the entry firing again at the next login.
    return None


def _no_supervisor(home: Path, deadline: float) -> None:
    """Android/Termux has no service manager (main refuses `gateway install/start` there and says
    "Run manually: hermes gateway"): an unmanaged detached start is its only owner. Python 3.13+
    reports ``sys.platform == "android"``; older Termux interpreters report linux and reach the
    systemd probe, which finds no unit and lands on the same unmanaged start."""


def discover_existing_gateway_service(home: Path, *, deadline: float) -> ExistingService | None:
    backend = _s6 if gateway_service_inputs._s6_running() else {
        "linux": _systemd, "darwin": _launchd, "win32": _windows, "android": _no_supervisor,
    }.get(sys.platform)
    if backend is None:
        raise RuntimeStartError("unsupported_supervisor_platform")
    try:
        return backend(home, deadline)
    except (subprocess.TimeoutExpired, _UserDiscoveryDeadline):
        raise TimeoutError from None
    except (OSError, ValueError) as exc:
        raise RuntimeStartError("service_manager_unavailable") from exc


def start_existing_gateway_service(service: ExistingService, *, deadline: float) -> None:
    """Request start once; only live control readiness can establish success."""
    if service.running:
        return
    if service.backend == "s6":
        from hermes_cli.service_manager import S6ServiceManager
        try:
            S6ServiceManager().start(service.start_argv[0])
        except subprocess.TimeoutExpired:
            raise TimeoutError from None
        except (OSError, RuntimeError, ValueError) as exc:
            raise RuntimeStartError("service_start_failed") from exc
        return
    try:
        result = _run(service.start_argv, deadline, encoding=None)
    except subprocess.TimeoutExpired:
        raise TimeoutError from None
    except OSError as exc:
        raise RuntimeStartError("service_start_failed") from exc
    if result.returncode:
        raise RuntimeStartError("service_start_failed")
