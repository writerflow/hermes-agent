"""``read_workspace_file``: fd-anchored read of one file inside a managed scratch workspace.

OPS-780 plan v2 sections 3.1 and 4. Containment is enforced on open file descriptors, not on a
path string checked beforehand, so a directory component swapped for a symlink between a check
and the open cannot redirect the read. The helper fails closed everywhere it cannot prove that.
"""
from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

import pytest

from hermes_cli import kanban_db_workspace as ws_mod
from hermes_cli.kanban_db_workspace import WorkspaceFileError, read_workspace_file

pytestmark = pytest.mark.platforms("linux")

PAYLOAD = (bytes(range(256)) * 50)[:12662]
SECRET = b"OUTSIDE-SECRET-must-never-be-read"
CAP = 25 * 1024 * 1024


@pytest.fixture
def workspace(tmp_path, isolated_kanban_paths) -> Path:
    root = tmp_path / ".hermes" / "kanban" / "workspaces" / "t_demo"
    root.mkdir(parents=True)
    (root / "out.bin").write_bytes(PAYLOAD)
    (root / "sub").mkdir()
    (root / "sub" / "data.bin").write_bytes(PAYLOAD)
    return root


@pytest.fixture
def outside(tmp_path) -> Path:
    out = tmp_path / "outside"
    out.mkdir()
    (out / "data.bin").write_bytes(SECRET)
    (out / "secret.bin").write_bytes(SECRET)
    return out


def _read(workspace, source_path, *, board="default", max_bytes=CAP):
    return read_workspace_file(workspace, source_path, task_board=board, max_bytes=max_bytes)


def test_reads_relative_nested_and_absolute_paths(workspace):
    assert _read(workspace, "out.bin") == PAYLOAD
    assert _read(workspace, "./out.bin") == PAYLOAD
    assert _read(workspace, "sub/data.bin") == PAYLOAD
    assert _read(workspace, str(workspace / "sub" / "data.bin")) == PAYLOAD
    assert hashlib.sha256(_read(workspace, "out.bin")).hexdigest() == hashlib.sha256(PAYLOAD).hexdigest()


@pytest.mark.parametrize("spelling", [
    "../outside/secret.bin", "sub/../../outside/secret.bin", "sub/../out.bin",
])
def test_rejects_parent_traversal(workspace, outside, spelling):
    with pytest.raises(WorkspaceFileError, match=r"'\.\.'"):
        _read(workspace, spelling)


def test_rejects_absolute_path_outside_workspace(workspace, outside):
    with pytest.raises(WorkspaceFileError, match="outside the workspace"):
        _read(workspace, str(outside / "secret.bin"))
    sibling = workspace.parent / "t_other"
    sibling.mkdir()
    (sibling / "x.bin").write_bytes(SECRET)
    with pytest.raises(WorkspaceFileError, match="outside the workspace"):
        _read(workspace, str(sibling / "x.bin"))


@pytest.mark.parametrize("spelling", ["", "   ", "a\x00b", "sub//data.bin", "sub/"])
def test_rejects_malformed_paths(workspace, spelling):
    with pytest.raises(WorkspaceFileError, match="invalid source_path"):
        _read(workspace, spelling)


def test_rejects_symlink_to_file(workspace, outside):
    os.symlink(outside / "secret.bin", workspace / "link.bin")
    with pytest.raises(WorkspaceFileError, match="symbolic link"):
        _read(workspace, "link.bin")


def test_rejects_symlink_directory_component(workspace, outside):
    os.symlink(outside, workspace / "linkdir")
    with pytest.raises(WorkspaceFileError, match="symbolic link"):
        _read(workspace, "linkdir/secret.bin")


def test_rejects_directory(workspace):
    with pytest.raises(WorkspaceFileError, match="not a regular file"):
        _read(workspace, "sub")


def test_rejects_fifo_without_blocking(workspace):
    os.mkfifo(workspace / "pipe")
    with pytest.raises(WorkspaceFileError, match="not a regular file"):
        _read(workspace, "pipe")


def test_rejects_hardlink_and_says_to_copy_first(workspace):
    os.link(workspace / "out.bin", workspace / "alias.bin")
    with pytest.raises(WorkspaceFileError, match="multiple hard links") as err:
        _read(workspace, "alias.bin")
    assert "copy the file" in str(err.value)


def test_rejects_missing_file(workspace):
    with pytest.raises(WorkspaceFileError, match="does not exist"):
        _read(workspace, "nope.bin")


def test_rejects_workspace_that_is_not_managed_scratch(tmp_path, isolated_kanban_paths):
    plain = tmp_path / "plain-checkout"
    plain.mkdir()
    (plain / "a.bin").write_bytes(PAYLOAD)
    with pytest.raises(WorkspaceFileError, match="managed scratch workspaces only"):
        _read(plain, "a.bin")


def test_rejects_workspace_root_that_is_a_symlink(tmp_path, isolated_kanban_paths, outside):
    managed = tmp_path / ".hermes" / "kanban" / "workspaces"
    managed.mkdir(parents=True)
    os.symlink(outside, managed / "t_linked")
    with pytest.raises(WorkspaceFileError):
        _read(managed / "t_linked", "secret.bin")


def test_rejects_board_mismatch(workspace):
    with pytest.raises(WorkspaceFileError, match="board"):
        _read(workspace, "out.bin", board="other")


@pytest.mark.parametrize("board", ["default", "alpha"])
def test_override_root_belongs_to_the_board_the_caller_is_pinned_to(
        tmp_path, monkeypatch, isolated_kanban_paths, board):
    """The dispatcher pins ``HERMES_KANBAN_WORKSPACES_ROOT`` for every board it serves, so an
    override root carries no board of its own: it is the workspace root of the pinned board
    (Maya F1). Only a named board's own root is checked against the task board."""
    override = tmp_path / "ws-override"
    task_dir = override / "t_demo"
    task_dir.mkdir(parents=True)
    (task_dir / "a.bin").write_bytes(PAYLOAD)
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACES_ROOT", str(override))
    assert ws_mod._managed_scratch_path_info(task_dir) == (True, None)
    assert _read(task_dir, "a.bin", board=board) == PAYLOAD


def test_override_root_does_not_launder_another_boards_named_root(
        tmp_path, monkeypatch, isolated_kanban_paths):
    override = tmp_path / "ws-override"
    override.mkdir()
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACES_ROOT", str(override))
    foreign = tmp_path / ".hermes" / "kanban" / "boards" / "beta" / "workspaces" / "t_demo"
    foreign.mkdir(parents=True)
    (foreign / "a.bin").write_bytes(PAYLOAD)
    with pytest.raises(WorkspaceFileError, match="belongs to board beta, not board alpha"):
        _read(foreign, "a.bin", board="alpha")


def test_fails_closed_without_dir_fd_support(workspace, monkeypatch):
    monkeypatch.setattr(os, "supports_dir_fd", set())
    with pytest.raises(WorkspaceFileError, match="dir_fd"):
        _read(workspace, "out.bin")


def test_fails_closed_without_proc_self_fd(workspace, monkeypatch):
    real_isdir = os.path.isdir
    monkeypatch.setattr(
        os.path, "isdir", lambda p: False if str(p) == "/proc/self/fd" else real_isdir(p))
    with pytest.raises(WorkspaceFileError, match="/proc/self/fd"):
        _read(workspace, "out.bin")


def test_remote_style_path_fails_closed_and_names_host_local_only(workspace):
    with pytest.raises(WorkspaceFileError, match="host-local"):
        _read(workspace, "/workspace/out.bin")


def test_oversize_is_rejected_without_reading(workspace, monkeypatch):
    def no_read(fd, n):
        raise AssertionError("os.read must not run for an oversize file")

    monkeypatch.setattr(os, "read", no_read)
    with pytest.raises(WorkspaceFileError, match="exceeds"):
        _read(workspace, "out.bin", max_bytes=100)


def test_file_that_grows_during_the_read_is_rejected(workspace, monkeypatch):
    real_read = os.read
    state = {"done": False}

    def growing_read(fd, n):
        if not state["done"]:
            state["done"] = True
            with open(workspace / "out.bin", "ab") as f:
                f.write(b"more")
        return real_read(fd, n)

    monkeypatch.setattr(os, "read", growing_read)
    with pytest.raises(WorkspaceFileError, match="changed while"):
        _read(workspace, "out.bin")


# --- F3: fd-anchored containment (Theo F3) -------------------------------------------------------


def _hook_open(monkeypatch, trigger, action):
    """Run ``action`` once, right before the first ``os.open`` that matches ``trigger``."""
    real_open = os.open
    state = {"fired": False}

    def hooked(path, flags, mode=0o777, *, dir_fd=None):
        if not state["fired"] and trigger(path, dir_fd):
            state["fired"] = True
            action()
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", hooked)
    return state


def _naive_read(workspace: Path, rel: str) -> bytes:
    """The pattern the plan rejects: realpath containment check, then ``O_NOFOLLOW`` on the
    final component only."""
    full = os.path.join(workspace, rel)
    if not os.path.realpath(full).startswith(os.path.realpath(workspace) + os.sep):
        raise WorkspaceFileError("outside")
    fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        return os.read(fd, CAP)
    finally:
        os.close(fd)


def _swap_dir_for_symlink(workspace: Path, outside: Path):
    def action():
        os.rename(workspace / "sub", workspace / "sub.orig")
        os.symlink(outside, workspace / "sub")
    return action


def test_harness_detects_the_gap_in_a_naive_check_then_open(workspace, outside, monkeypatch):
    """Sensitivity proof: with the same swap hook, realpath+O_NOFOLLOW reads outside bytes."""
    full = os.path.join(workspace, "sub/data.bin")
    _hook_open(monkeypatch, lambda p, d: p == full, _swap_dir_for_symlink(workspace, outside))
    assert _naive_read(workspace, "sub/data.bin") == SECRET


def test_directory_component_swapped_for_symlink_between_walk_steps_is_rejected(
        workspace, outside, monkeypatch):
    state = _hook_open(
        monkeypatch, lambda p, d: p == "sub" and d is not None,
        _swap_dir_for_symlink(workspace, outside))
    with pytest.raises(WorkspaceFileError, match="symbolic link"):
        _read(workspace, "sub/data.bin")
    assert state["fired"]


def test_final_component_swapped_for_symlink_is_rejected(workspace, outside, monkeypatch):
    def action():
        os.unlink(workspace / "sub" / "data.bin")
        os.symlink(outside / "data.bin", workspace / "sub" / "data.bin")

    state = _hook_open(monkeypatch, lambda p, d: p == "data.bin" and d is not None, action)
    with pytest.raises(WorkspaceFileError, match="symbolic link"):
        _read(workspace, "sub/data.bin")
    assert state["fired"]


def test_replacing_the_workspace_parent_after_the_root_fd_is_open_never_reads_outside(
        workspace, tmp_path, outside, monkeypatch):
    """The root fd anchors the walk inside the original tree. A parent swapped in afterwards
    must not make the call return outside bytes (it is rejected as moved, or reads the
    original tree)."""
    parent = workspace.parent
    evil = tmp_path / "evil" / "t_demo"
    evil.mkdir(parents=True)
    (evil / "out.bin").write_bytes(SECRET)

    def action():
        os.rename(parent, tmp_path / "workspaces.orig")
        os.symlink(tmp_path / "evil", parent)

    state = _hook_open(monkeypatch, lambda p, d: p == "out.bin" and d is not None, action)
    try:
        data = _read(workspace, "out.bin")
    except WorkspaceFileError:
        data = None
    assert state["fired"]
    assert data in (None, PAYLOAD)
    assert data != SECRET
    assert data is None, "a moved workspace root must be rejected, not read"


def test_no_descriptor_leaks_on_success_or_rejection(workspace, outside):
    before = set(os.listdir("/proc/self/fd"))
    _read(workspace, "sub/data.bin")
    for bad in ("../outside/secret.bin", "nope.bin", "sub"):
        with pytest.raises(WorkspaceFileError):
            _read(workspace, bad)
    assert set(os.listdir("/proc/self/fd")) - before == set()
    assert stat.S_ISREG(os.stat(workspace / "out.bin").st_mode)
