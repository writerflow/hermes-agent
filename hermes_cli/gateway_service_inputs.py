"""Installer inputs shared with cold service discovery."""

from __future__ import annotations

import os
import sys
from pathlib import Path


SYSTEMD_IDENTITY_PROPERTIES = (
    "User", "DynamicUser", "ExecStart", "Environment", "EnvironmentFiles",
    "PassEnvironment", "UnsetEnvironment", "PAMName", "RootDirectory", "RootImage",
    "ExecStartPre", "ExecCondition", "DropInPaths",
)
# `systemctl show --all` (systemd 259) prints no line at all for these when the
# list is empty, so their absence carries no identity uncertainty.
SYSTEMD_OMITTED_WHEN_EMPTY = ("EnvironmentFiles", "ExecStartPre", "ExecCondition")


class Unverified(ValueError):
    """``str()`` stays the reason code callers map; ``check`` names the rule the definition broke."""

    def __init__(self, check: str):
        super().__init__("service_identity_unverified")
        self.check = check


class ForeignRoot(ValueError):
    """The service serves another install root (a different HOME), not another profile of ours."""

    def __init__(self, theirs: Path):
        super().__init__("foreign_root")
        self.check = f"the service runs another Hermes home: {theirs}"


def _s6_running() -> bool:
    """True when s6-svscan is PID 1 in this container.

    Must work for the unprivileged hermes user too: ``/proc/1/exe`` is unreadable for other UIDs
    (``resolve()`` silently yields the literal ``exe``), which made runtime registration inert in
    production. Probe the world-readable ``/proc/1/comm`` AND ``/run/s6/basedir`` — either alone
    can false-positive.

    The obvious probe — ``Path('/proc/1/exe').resolve()`` — only works as root: for any other UID, the
    symlink at ``/proc/1/exe`` is unreadable and ``resolve()`` silently returns the path unchanged, so the
    resolved name is the literal ``"exe"`` and detection always fails. Since every Hermes runtime call
    inside the container drops to hermes via ``s6-setuidgid``, that silent failure made the entire
    service-manager runtime-registration path inert in production (PR #30136 review).
    """
    try:
        comm = Path("/proc/1/comm").read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return comm == "s6-svscan" and Path("/run/s6/basedir").is_dir()


def project_root() -> Path:
    from hermes_cli._startup_fast import project_root_str

    return Path(project_root_str())


def complete_posix_path() -> None:
    if os.name == "posix":
        path = os.environ.get("PATH", "")
        missing = {"/bin", "/usr/bin", "/usr/sbin", "/sbin"} - set(path.split(os.pathsep))
        if missing:
            os.environ["PATH"] = path + os.pathsep + os.pathsep.join(sorted(missing))


def profile_name_from_home(home: Path, default: Path) -> str | None:
    from hermes_constants import PROFILE_ID_RE

    try:
        parts = home.relative_to((default / "profiles").resolve()).parts
    except ValueError:
        return None
    if len(parts) == 1 and PROFILE_ID_RE.match(parts[0]):
        return parts[0]
    return None


def profile_arg(home: str | Path, default_root: str | Path | None = None) -> str:
    from hermes_constants import get_default_hermes_root

    home = Path(home).resolve()
    default = Path(default_root).resolve() if default_root else get_default_hermes_root().resolve()
    if home == default:
        return ""
    name = profile_name_from_home(home, default)
    return f"--profile {name}" if name else ""


def python_path(root: Path) -> str:
    from hermes_cli._launchers import resolve_store_python

    return str(resolve_store_python(root) or sys.executable)


def user_systemd_unit_dir() -> Path:
    from hermes_constants import get_real_home

    config_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(config_home) if config_home else Path(get_real_home()) / ".config"
    return base / "systemd" / "user"


def path_exists_safe(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def runtime_dir_is_ours(runtime_dir: str) -> bool:
    try:
        return Path(runtime_dir).stat().st_uid == os.getuid()  # windows-footgun: ok — systemd only
    except OSError:
        return False


def bind_user_systemd_env(*, owns_runtime=runtime_dir_is_ours, path_exists=path_exists_safe) -> None:
    runtime = f"/run/user/{os.getuid()}"  # windows-footgun: ok — systemd only
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if (not xdg or not owns_runtime(xdg)) and owns_runtime(runtime):
        os.environ["XDG_RUNTIME_DIR"] = runtime

    if "DBUS_SESSION_BUS_ADDRESS" not in os.environ:
        bus_path = Path(os.environ.get("XDG_RUNTIME_DIR", runtime)) / "bus"
        if path_exists(bus_path):
            os.environ["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_path}"


def systemctl_command(system: bool = False, *, bind_user_env=bind_user_systemd_env) -> list[str]:
    if not system:
        bind_user_env()
    return ["systemctl"] if system else ["systemctl", "--user"]
