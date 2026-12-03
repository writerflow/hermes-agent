"""Signed Dashboard hold administration through the production CLI parser."""

import argparse
from contextlib import closing
import multiprocessing
import os
import json
import sqlite3
import time
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from hermes_cli import kanban, kanban_db, kanban_db_connect


def make_planning_hold(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    kanban_db.create_board("planning")
    path = kanban_db.kanban_db_path("planning")
    with kanban_db_connect.connect_closing(board="planning") as conn:
        prerequisite = kanban_db.create_task(conn, title="Prerequisite")
        task = kanban_db.create_task(
            conn, title="Planning review", body="Approved plan text",
            assignee="reviewer", parents=[prerequisite], triage=True,
        )
        conn.execute(
            "UPDATE tasks SET block_identity_state = 'known', block_identity = ? WHERE id = ?",
            ("planning:review-42", task),
        )
        conn.commit()
        board_id = conn.execute("SELECT board_scope_id FROM kanban_board_identity").fetchone()[0]
        generation = conn.execute(
            "SELECT action_generation FROM tasks WHERE id = ?", (task,)
        ).fetchone()[0]
    return path, {
        "version": 1, "action": "enroll", "board": "planning",
        "board_instance": board_id, "task": task, "expected_action_generation": generation,
        "planning_wait": "planning:review-42",
        "resolver": {"provider": "test", "issuer": "test-issuer", "org_id": "org", "user_id": "resolver"},
        "decision_id": str(uuid4()), "expires_at": int(time.time()) + 3600,
    }



@pytest.fixture
def planning_hold(tmp_path, monkeypatch):
    return make_planning_hold(tmp_path, monkeypatch)


def invoke(tmp_path, action, decision, key):
    document = tmp_path / "decision.json"
    signature = tmp_path / "decision.sig"
    contents = json.dumps(decision).encode()
    document.write_bytes(contents)
    signature.write_bytes(key.sign(contents))
    parser = argparse.ArgumentParser()
    kanban.build_parser(parser.add_subparsers())
    args = parser.parse_args([
        "kanban", "--board", "planning", "triage-release-hold", action,
        "--decision", str(document), "--signature", str(signature),
    ])
    return kanban.kanban_command(args)


@pytest.mark.platforms("posix")
def test_signed_enrollment_persists_once(planning_hold, tmp_path, monkeypatch):
    path, decision = planning_hold
    key = Ed25519PrivateKey.generate()
    from hermes_cli.kanban_state_operations import dashboard_triage_release as release

    config = release.AdminConfig(path, decision["board_instance"], 1001, (1002,), key.public_key())
    monkeypatch.setattr(release, "load_admin_config", lambda board: config)
    monkeypatch.setattr(release, "effective_uid", lambda: 1002)
    assert invoke(tmp_path, "enroll", decision, key) != 0
    with closing(sqlite3.connect(path)) as reader:
        assert reader.execute("SELECT count(*) FROM dashboard_triage_holds").fetchone() == (0,)

    monkeypatch.setattr(release, "effective_uid", lambda: 1001)
    assert invoke(tmp_path, "enroll", decision, key) == 0
    with closing(sqlite3.connect(path)) as reader:
        assert reader.execute(
            "SELECT task_id, resolver_user_id, decision_id FROM dashboard_triage_holds"
        ).fetchall() == [(decision["task"], "resolver", decision["decision_id"])]
    assert invoke(tmp_path, "enroll", decision, key) == 0
    with closing(sqlite3.connect(path)) as reader:
        assert reader.execute("SELECT count(*) FROM dashboard_triage_holds").fetchone() == (1,)



@pytest.mark.platforms("posix")
def test_signed_cancellation_and_invalid_enrollment(planning_hold, tmp_path, monkeypatch):
    path, decision = planning_hold
    key = Ed25519PrivateKey.generate()
    from hermes_cli.kanban_state_operations import dashboard_triage_release as release

    config = release.AdminConfig(path, decision["board_instance"], 1001, (1002,), key.public_key())
    monkeypatch.setattr(release, "load_admin_config", lambda board: config)
    monkeypatch.setattr(release, "effective_uid", lambda: 1001)
    for changed in (
        {"task": "t_different"},
        {"expected_action_generation": decision["expected_action_generation"] + 1},
        {"expires_at": int(time.time()) - 1},
    ):
        assert invoke(tmp_path, "enroll", {**decision, **changed}, key) != 0
    assert invoke(tmp_path, "enroll", decision, Ed25519PrivateKey.generate()) != 0
    with closing(sqlite3.connect(path)) as reader:
        assert reader.execute("SELECT count(*) FROM dashboard_triage_holds").fetchone() == (0,)

    assert invoke(tmp_path, "enroll", decision, key) == 0
    with closing(sqlite3.connect(path)) as reader:
        hold, = reader.execute("SELECT hold_id FROM dashboard_triage_holds").fetchone()
    cancellation = {
        **decision, "action": "cancel", "decision_id": str(uuid4()), "hold_id": hold,
    }
    assert invoke(tmp_path, "cancel", cancellation, key) == 0
    assert invoke(tmp_path, "enroll", {**decision, "decision_id": str(uuid4())}, key) == 0
    assert invoke(tmp_path, "cancel", {**cancellation, "decision_id": str(uuid4())}, key) != 0
    with closing(sqlite3.connect(path)) as reader:
        active, = reader.execute(
            "SELECT hold_id FROM dashboard_triage_holds WHERE ended_by IS NULL"
        ).fetchone()
        status, = reader.execute("SELECT status FROM tasks WHERE id = ?", (decision["task"],)).fetchone()
    assert active != hold
    assert status == "triage"


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("archive", [False, True])
@pytest.mark.parametrize("first", ["enroll", "remove"])
def test_physical_board_lock_across_profiles(planning_hold, monkeypatch, tmp_path, archive, first):
    import fcntl
    from hermes_cli import kanban_db_boards
    from hermes_cli.kanban_state_operations import dashboard_triage_release as release

    path, decision = planning_hold
    key = Ed25519PrivateKey.generate()
    config = release.AdminConfig(path, decision["board_instance"], 1001, (1002,), key.public_key())
    alias = tmp_path.parent / f"{tmp_path.name}-alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    process_context = multiprocessing.get_context("fork")
    held = process_context.Event()
    proceed = process_context.Event()
    messages = process_context.Queue()

    def child(action):
        os.environ["HERMES_HOME"] = str(tmp_path / "profiles" / action)
        os.environ["HERMES_KANBAN_HOME"] = str(alias if action == "remove" else tmp_path)
        native_lock = fcntl.flock

        def inspect_lock(fd, flags):
            metadata = os.fstat(fd)
            messages.put((action, (metadata.st_dev, metadata.st_ino)))
            return native_lock(fd, flags)

        def pause_first(original):
            def apply(*args, **kwargs):
                held.set()
                assert proceed.wait(timeout=20)
                return original(*args, **kwargs)
            return apply

        with monkeypatch.context() as child_patch:
            child_patch.setattr(fcntl, "flock", inspect_lock)
            if action == "enroll":
                child_patch.setattr(release, "effective_uid", lambda: 1001)
                child_patch.setattr(release, "load_admin_config", lambda slug: config)
                if first == action:
                    child_patch.setattr(release, "_apply_decision", pause_first(release._apply_decision))
                status = invoke(tmp_path, "enroll", decision, key)
                messages.put((action, status == 0))
            else:
                child_patch.setattr(release, "optional_admin_config", lambda slug: None)
                if first == action:
                    child_patch.setattr(kanban_db_boards, "_remove_locked_board",
                                        pause_first(kanban_db_boards._remove_locked_board))
                try:
                    kanban_db.remove_board("planning", archive=archive)
                except release.ReleaseConflict:
                    messages.put((action, False))
                else:
                    messages.put((action, True))

    second = "remove" if first == "enroll" else "enroll"
    leader = process_context.Process(target=child, args=(first,))
    follower = process_context.Process(target=child, args=(second,))
    leader.start()
    try:
        assert held.wait(timeout=20)
        follower.start()
        label, leading_inode = messages.get(timeout=20)
        assert label == first
        assert messages.get(timeout=20) == (second, leading_inode)
        proceed.set()
        assert dict(messages.get(timeout=20) for _ in range(2)) == {first: True, second: False}
    finally:
        proceed.set()
        for process in (leader, follower):
            if process.pid is not None:
                process.join(timeout=5)
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=5)
        messages.close()
    assert path.is_file() == (first == "enroll")
    if first == "enroll":
        with closing(sqlite3.connect(path)) as reader:
            assert reader.execute(
                "SELECT count(*) FROM dashboard_triage_holds WHERE ended_by IS NULL",
            ).fetchone() == (1,)


@pytest.mark.platforms("posix")
def test_admin_uses_trusted_board_from_other_home(planning_hold, tmp_path, monkeypatch):
    from hermes_cli.kanban_state_operations import dashboard_triage_release as release

    path, decision = planning_hold
    key = Ed25519PrivateKey.generate()
    config = release.AdminConfig(path, decision["board_instance"], 1001, (1002,), key.public_key())
    monkeypatch.setattr(release, "load_admin_config", lambda board: config)
    monkeypatch.setattr(release, "effective_uid", lambda: 1001)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "administrator"))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "administrator"))
    assert invoke(tmp_path, "enroll", decision, key) == 0
    assert not (tmp_path / "administrator" / "kanban.db").exists()
    with closing(sqlite3.connect(path)) as reader:
        assert reader.execute("SELECT count(*) FROM dashboard_triage_holds").fetchone() == (1,)


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("archive", [False, True])
def test_removal_refuses_mismatched_board_identity(planning_hold, archive):
    from hermes_cli.kanban_state_operations import dashboard_triage_release as release

    path, _ = planning_hold
    kanban_db.create_board("other")
    other = kanban_db.kanban_db_path("other")
    with closing(sqlite3.connect(other)) as source, closing(sqlite3.connect(path)) as target:
        source.backup(target)
    kanban_db.set_current_board("planning")
    with pytest.raises(release.ReleaseConflict, match="identity changed"):
        kanban_db.remove_board("planning", archive=archive)
    assert kanban_db.get_current_board() == "planning"
    assert path.is_file()
    with closing(sqlite3.connect(path)) as target:
        assert target.execute("SELECT board FROM kanban_board_identity").fetchone() == ("other",)


@pytest.mark.platforms("posix")
def test_dashboard_hold_config_refuses_a_symlink(tmp_path, monkeypatch):
    from errno import ELOOP
    from types import SimpleNamespace

    from hermes_cli.kanban_state_operations import dashboard_triage_release as release

    target = tmp_path / "source.json"
    target.write_bytes(b"{}")
    config = tmp_path / "planning.json"
    config.write_bytes(b"{}")
    monkeypatch.setattr(release, "_config_directory", lambda: tmp_path)
    original_fstat = os.fstat

    def trusted_test_owner(fd):
        actual = original_fstat(fd)
        return SimpleNamespace(st_uid=0, st_mode=actual.st_mode & ~0o022, st_size=actual.st_size)

    monkeypatch.setattr(release, "os", SimpleNamespace(**(vars(os) | {"fstat": trusted_test_owner})))
    assert release._trusted_config_bytes("planning") == b"{}"
    config.unlink()
    config.symlink_to(target)
    with pytest.raises(OSError) as refusal:
        release._trusted_config_bytes("planning")
    assert refusal.value.errno == ELOOP


@pytest.mark.platforms("posix")
def test_dashboard_hold_config_uses_the_canonical_macos_path(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from hermes_cli.kanban_state_operations import dashboard_triage_release as release

    config_dir = tmp_path / "private/etc/hermes/kanban-triage-release"
    config_dir.mkdir(parents=True)
    (tmp_path / "etc").symlink_to("private/etc", target_is_directory=True)
    (config_dir / "planning.json").write_bytes(b"{}")
    original_open = os.open
    original_fstat = os.fstat

    def open_test_root(path, flags, **kwargs):
        return original_open(tmp_path if path == "/" else path, flags, **kwargs)

    def trusted_test_owner(fd):
        actual = original_fstat(fd)
        return SimpleNamespace(st_uid=0, st_mode=actual.st_mode & ~0o022, st_size=actual.st_size)

    monkeypatch.setattr(release, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(release, "os", SimpleNamespace(**(vars(os) | {
        "open": open_test_root, "fstat": trusted_test_owner,
    })))
    assert release._trusted_config_bytes("planning") == b"{}"
