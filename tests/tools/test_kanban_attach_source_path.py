"""``kanban_attach(source_path=...)`` and ``kanban_attachments(verify=true)`` (OPS-780 plan v2).

A dispatched worker attaches a file it already wrote to its own managed scratch workspace, gets
the sha256 of the stored bytes back, and can verify the stored blob later. Path attach needs the
dispatcher-owned worker for that card (Theo F1); inline ``content_base64`` is unchanged.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.platforms("linux")

PAYLOAD = (bytes(range(256)) * 50)[:12662]
PAYLOAD_SHA = hashlib.sha256(PAYLOAD).hexdigest()
SECRET = b"OUTSIDE-SECRET-must-never-be-attached"


def _conn():
    from hermes_cli import kanban_db_connect as kbc
    return kbc.connect()


def _make_worker(monkeypatch, tmp_path, *, title="owner", kind="scratch", workspace_path=None):
    """A claimed card plus its workspace directory; returns ``(tid, workspace)``."""
    from hermes_cli import kanban_db as kb
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    conn = _conn()
    try:
        tid = kb.create_task(
            conn, title=title, assignee="test-worker", workspace_kind=kind,
            workspace_path=str(workspace_path) if workspace_path else None)
        kb.claim_task(conn, tid)
        run_id = kb._current_run_id(conn, tid)
    finally:
        conn.close()
    workspace = Path(workspace_path) if workspace_path else kb.workspaces_root() / tid
    workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", str(workspace))
    return tid, workspace


@pytest.fixture
def owner(monkeypatch, tmp_path, isolated_kanban_paths):
    monkeypatch.setenv("HERMES_PROFILE", "test-worker")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    tid, workspace = _make_worker(monkeypatch, tmp_path)
    (workspace / "out.bin").write_bytes(PAYLOAD)
    return tid, workspace


def _attach(args):
    from tools import kanban_tools as kt
    return json.loads(kt._handle_attach(args))


def _attachments(args=None):
    from tools import kanban_tools as kt
    return json.loads(kt._handle_attachments(args or {}))


def _rows(tid):
    from hermes_cli import kanban_db as kb
    conn = _conn()
    try:
        return kb.list_attachments(conn, tid)
    finally:
        conn.close()


def _blobs(tid):
    from hermes_cli import kanban_db as kb
    d = kb.task_attachments_dir(tid)
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def _assert_nothing_stored(tid):
    assert _rows(tid) == []
    assert _blobs(tid) == []


def _attached_events(tid):
    from hermes_cli import kanban_db as kb
    conn = _conn()
    try:
        return [e.payload for e in kb.list_events(conn, tid) if e.kind == "attached"]
    finally:
        conn.close()


# --- 1. happy path --------------------------------------------------------------------------------


def test_attach_from_source_path_stores_identical_bytes_and_reports_hashes(owner):
    tid, _ = owner
    d = _attach({"filename": "out.bin", "source_path": "out.bin"})
    assert d.get("ok") is True, d
    assert d["sha256"] == PAYLOAD_SHA
    assert d["source_size"] == len(PAYLOAD) == 12662
    assert d["size"] == len(PAYLOAD)
    assert d["readback_verified"] is True
    (row,) = _rows(tid)
    assert d["attachment_id"] == row.id
    assert d["stored_filename"] == Path(row.stored_path).name == row.filename
    assert row.size == len(PAYLOAD)
    assert Path(row.stored_path).read_bytes() == PAYLOAD
    assert hashlib.sha256(Path(row.stored_path).read_bytes()).hexdigest() == PAYLOAD_SHA
    (event,) = _attached_events(tid)
    assert event["attachment_id"] == row.id
    assert event["sha256"] == PAYLOAD_SHA
    assert event["filename"] == row.filename and event["size"] == len(PAYLOAD)


def test_attach_accepts_an_absolute_path_inside_the_workspace(owner):
    _tid, workspace = owner
    d = _attach({"filename": "abs.bin", "source_path": str(workspace / "out.bin")})
    assert d.get("ok") is True, d
    assert d["sha256"] == PAYLOAD_SHA


def test_a_reused_filename_gets_a_collision_free_stored_name(owner):
    tid, _ = owner
    first = _attach({"filename": "out.bin", "source_path": "out.bin"})
    second = _attach({"filename": "out.bin", "source_path": "out.bin"})
    assert first["stored_filename"] != second["stored_filename"]
    assert len(_rows(tid)) == 2


# --- 2. exactly one of content_base64 / source_path ----------------------------------------------


def test_neither_content_nor_source_path_is_rejected(owner):
    tid, _ = owner
    d = _attach({"filename": "x.bin"})
    assert "exactly one of content_base64 or source_path" in d.get("error", ""), d
    _assert_nothing_stored(tid)


def test_both_content_and_source_path_are_rejected(owner):
    import base64
    tid, _ = owner
    d = _attach({"filename": "x.bin", "source_path": "out.bin",
                 "content_base64": base64.b64encode(b"x").decode()})
    assert "exactly one of content_base64 or source_path" in d.get("error", ""), d
    _assert_nothing_stored(tid)


def test_worker_guidance_and_docs_tell_workers_about_source_path():
    """Theo advisory 3: workers keep sending base64 until the guidance they read names source_path."""
    from agent.prompt_builder import KANBAN_GUIDANCE
    assert "source_path" in KANBAN_GUIDANCE
    root = Path(__file__).resolve().parents[2]
    for doc in ("website/docs/reference/tools-reference.md", "website/docs/user-guide/features/kanban.md"):
        row = next(ln for ln in (root / doc).read_text().splitlines() if ln.startswith("| `kanban_attach` "))
        assert "source_path" in row, doc


def test_expected_sha256_with_inline_content_is_rejected_not_ignored(owner):
    """Theo advisory 1: a pin that is silently ignored reads as a verified attach."""
    import base64
    tid, _ = owner
    d = _attach({"filename": "inline.bin", "content_base64": base64.b64encode(b"hello").decode(),
                 "expected_sha256": "0" * 64})
    assert "expected_sha256" in d.get("error", "") and "source_path" in d["error"], d
    _assert_nothing_stored(tid)


def test_inline_base64_attach_is_unchanged_and_now_records_the_attachment_id(owner):
    import base64
    tid, _ = owner
    d = _attach({"filename": "inline.bin", "content_base64": base64.b64encode(PAYLOAD).decode()})
    assert d.get("ok") is True, d
    assert "sha256" not in d and "readback_verified" not in d
    (row,) = _rows(tid)
    assert Path(row.stored_path).read_bytes() == PAYLOAD
    (event,) = _attached_events(tid)
    assert event["attachment_id"] == row.id
    assert "sha256" not in event


# --- 3. rejections leave no row and no blob ------------------------------------------------------


def test_path_outside_the_workspace_is_rejected(owner, tmp_path):
    tid, _ = owner
    outside = tmp_path / "outside.bin"
    outside.write_bytes(SECRET)
    for spelling in (str(outside), "../outside.bin", "sub/../../outside.bin"):
        d = _attach({"filename": "x.bin", "source_path": spelling})
        assert "source_path" in d.get("error", ""), (spelling, d)
        assert "outside the workspace" in d["error"] or "'..'" in d["error"], (spelling, d)
    _assert_nothing_stored(tid)


def test_symlink_file_and_symlink_directory_are_rejected(owner, tmp_path):
    tid, workspace = owner
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.bin").write_bytes(SECRET)
    os.symlink(outside / "secret.bin", workspace / "link.bin")
    os.symlink(outside, workspace / "linkdir")
    for spelling in ("link.bin", "linkdir/secret.bin"):
        d = _attach({"filename": "x.bin", "source_path": spelling})
        assert "symbolic link" in d.get("error", ""), (spelling, d)
    _assert_nothing_stored(tid)


def test_directory_fifo_hardlink_and_missing_file_are_rejected(owner):
    tid, workspace = owner
    (workspace / "dir").mkdir()
    os.mkfifo(workspace / "pipe")
    os.link(workspace / "out.bin", workspace / "alias.bin")
    expectations = {
        "dir": "not a regular file", "pipe": "not a regular file",
        "alias.bin": "copy the file", "missing.bin": "does not exist",
    }
    for spelling, text in expectations.items():
        d = _attach({"filename": "x.bin", "source_path": spelling})
        assert text in d.get("error", ""), (spelling, d)
    _assert_nothing_stored(tid)


def test_missing_workspace_env_is_rejected(owner, monkeypatch):
    tid, _ = owner
    monkeypatch.delenv("HERMES_KANBAN_WORKSPACE")
    d = _attach({"filename": "x.bin", "source_path": "out.bin"})
    assert "HERMES_KANBAN_WORKSPACE" in d.get("error", ""), d
    _assert_nothing_stored(tid)


def test_owner_cannot_attach_a_path_to_another_card(owner):
    from hermes_cli import kanban_db as kb
    tid, _ = owner
    conn = _conn()
    try:
        other = kb.create_task(conn, title="other card")
    finally:
        conn.close()
    d = _attach({"task_id": other, "filename": "x.bin", "source_path": "out.bin"})
    assert "scoped to task" in d.get("error", ""), d
    _assert_nothing_stored(other)
    _assert_nothing_stored(tid)


@pytest.mark.parametrize("kind", ["dir", "worktree"])
def test_dir_and_worktree_workspaces_are_out_of_scope(monkeypatch, tmp_path, isolated_kanban_paths, kind):
    monkeypatch.setenv("HERMES_PROFILE", "test-worker")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    plain = tmp_path / f"{kind}-checkout"
    plain.mkdir()
    (plain / "out.bin").write_bytes(PAYLOAD)
    tid, _ = _make_worker(monkeypatch, tmp_path, kind=kind, workspace_path=plain)
    d = _attach({"filename": "x.bin", "source_path": "out.bin"})
    assert "managed scratch workspaces only" in d.get("error", ""), d
    _assert_nothing_stored(tid)


def test_scratch_card_whose_env_workspace_is_not_managed_scratch_is_rejected(owner, monkeypatch, tmp_path):
    tid, _ = owner
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "out.bin").write_bytes(PAYLOAD)
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", str(plain))
    d = _attach({"filename": "x.bin", "source_path": "out.bin"})
    assert "managed scratch workspaces only" in d.get("error", ""), d
    _assert_nothing_stored(tid)


def test_workspace_of_another_board_is_rejected(monkeypatch, tmp_path, isolated_kanban_paths):
    monkeypatch.setenv("HERMES_PROFILE", "test-worker")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    tid, workspace = _make_worker(monkeypatch, tmp_path)
    (workspace / "out.bin").write_bytes(PAYLOAD)
    foreign = tmp_path / ".hermes" / "kanban" / "boards" / "other" / "workspaces" / tid
    foreign.mkdir(parents=True)
    (foreign / "out.bin").write_bytes(PAYLOAD)
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", str(foreign))
    d = _attach({"filename": "x.bin", "source_path": "out.bin"})
    assert "belongs to board" in d.get("error", ""), d
    _assert_nothing_stored(tid)


# --- 3b. Maya F1 / Theo must-fix 1: the dispatcher pins one board per worker ------------------


@pytest.fixture
def dispatched_on_alpha(monkeypatch, tmp_path, isolated_kanban_paths):
    """What ``_default_spawn`` gives a worker on a non-default board: its board, its DB and its
    workspaces root are all pinned (``kanban_db_dispatch.py``); the attachments root is not."""
    from hermes_cli import kanban_db as kb
    monkeypatch.setenv("HERMES_PROFILE", "test-worker")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.create_board("alpha")
    monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.kanban_db_path(board="alpha")))
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACES_ROOT", str(kb.workspaces_root(board="alpha")))
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "alpha")
    tid, workspace = _make_worker(monkeypatch, tmp_path)
    (workspace / "out.bin").write_bytes(PAYLOAD)
    return tid, workspace


def _tree_blobs(tid, board):
    from hermes_cli import kanban_db as kb
    d = kb.attachments_root(board=board) / tid
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def test_worker_on_a_non_default_board_can_attach_a_path(dispatched_on_alpha):
    from hermes_cli import kanban_db as kb
    tid, workspace = dispatched_on_alpha
    assert os.environ["HERMES_KANBAN_WORKSPACES_ROOT"] == str(workspace.parent)
    d = _attach({"filename": "x.bin", "source_path": "out.bin"})
    assert d.get("ok") is True and d["sha256"] == PAYLOAD_SHA, d
    (row,) = _rows(tid)
    assert Path(row.stored_path).parent == kb.attachments_root(board="alpha") / tid
    assert Path(row.stored_path).read_bytes() == PAYLOAD
    assert _tree_blobs(tid, "default") == []


def test_worker_on_a_non_default_board_may_name_its_own_board(dispatched_on_alpha):
    tid, _ = dispatched_on_alpha
    d = _attach({"filename": "x.bin", "source_path": "out.bin", "board": "alpha"})
    assert d.get("ok") is True, d
    assert len(_tree_blobs(tid, "alpha")) == 1 and _tree_blobs(tid, "default") == []


@pytest.mark.parametrize("other", ["default", "beta"])
def test_worker_cannot_redirect_a_path_attach_to_another_board(dispatched_on_alpha, other):
    """Maya probe A2: ``board="default"`` used to store the blob in the default board's tree while
    the row stayed in the worker's own board DB. Now it is refused and nothing is stored."""
    tid, _ = dispatched_on_alpha
    d = _attach({"filename": "x.bin", "source_path": "out.bin", "board": other})
    err = d.get("error", "")
    assert "alpha" in err and other in err, d
    assert 'board="default"' not in err  # the refusal must not point at the redirect it forbids
    assert _rows(tid) == []
    assert _tree_blobs(tid, "alpha") == [] and _tree_blobs(tid, other) == []


# --- 3a. F1: only the dispatcher-owned worker for the card may use source_path ------------------


@pytest.fixture
def inherited(owner):
    """``HERMES_KANBAN_TASK`` and ``HERMES_KANBAN_WORKSPACE`` are set, but this run does not own
    the card (a cron run fired from the worker)."""
    from agent.delegation_context import non_dispatcher_owned_context, owned_kanban_task
    tid, workspace = owner
    with non_dispatcher_owned_context():
        assert owned_kanban_task() == ""
        yield tid, workspace


def test_inherited_run_cannot_attach_a_path_to_another_card(inherited):
    from hermes_cli import kanban_db as kb
    tid, _ = inherited
    conn = _conn()
    try:
        other = kb.create_task(conn, title="victim card")
    finally:
        conn.close()
    d = _attach({"task_id": other, "filename": "x.bin", "source_path": "out.bin"})
    assert "only available to the worker that owns this card" in d.get("error", ""), d
    _assert_nothing_stored(other)
    _assert_nothing_stored(tid)


def test_inherited_run_cannot_attach_a_path_to_the_inherited_card(inherited):
    tid, _ = inherited
    d = _attach({"filename": "x.bin", "source_path": "out.bin"})
    assert "does not own the inherited HERMES_KANBAN_TASK" in d.get("error", ""), d
    d = _attach({"task_id": tid, "filename": "x.bin", "source_path": "out.bin"})
    assert "does not own it" in d.get("error", "") or "inherited" in d.get("error", ""), d
    _assert_nothing_stored(tid)


def test_orchestrator_cannot_use_source_path(owner, monkeypatch):
    tid, _ = owner
    monkeypatch.delenv("HERMES_KANBAN_TASK")
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID")
    monkeypatch.delenv("HERMES_KANBAN_WORKSPACE")
    d = _attach({"task_id": tid, "filename": "x.bin", "source_path": "out.bin"})
    assert "only available to the worker that owns this card" in d.get("error", ""), d
    _assert_nothing_stored(tid)


def test_orchestrator_inline_content_still_works(owner, monkeypatch):
    import base64
    tid, _ = owner
    monkeypatch.delenv("HERMES_KANBAN_TASK")
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID")
    monkeypatch.delenv("HERMES_KANBAN_WORKSPACE")
    d = _attach({"task_id": tid, "filename": "inline.bin",
                 "content_base64": base64.b64encode(b"hello").decode()})
    assert d.get("ok") is True, d
    assert Path(_rows(tid)[0].stored_path).read_bytes() == b"hello"


# --- 4. expected_sha256 --------------------------------------------------------------------------


def test_expected_sha256_match_is_accepted(owner):
    d = _attach({"filename": "out.bin", "source_path": "out.bin", "expected_sha256": PAYLOAD_SHA})
    assert d.get("ok") is True, d
    d = _attach({"filename": "out2.bin", "source_path": "out.bin",
                 "expected_sha256": PAYLOAD_SHA.upper()})
    assert d.get("ok") is True, d


def test_expected_sha256_mismatch_is_rejected_before_any_write(owner):
    tid, _ = owner
    d = _attach({"filename": "out.bin", "source_path": "out.bin", "expected_sha256": "0" * 64})
    assert "expected_sha256 does not match" in d.get("error", ""), d
    assert PAYLOAD_SHA in d["error"]
    _assert_nothing_stored(tid)


@pytest.mark.parametrize("bad", ["abc", "g" * 64, "0" * 63])
def test_malformed_expected_sha256_is_rejected(owner, bad):
    tid, _ = owner
    d = _attach({"filename": "out.bin", "source_path": "out.bin", "expected_sha256": bad})
    assert "expected_sha256 must be 64 hex characters" in d.get("error", ""), d
    _assert_nothing_stored(tid)


# --- 5. cap and mutation -------------------------------------------------------------------------


def test_oversize_source_is_rejected(owner, monkeypatch):
    from hermes_cli import kanban_db as kb
    tid, _ = owner
    monkeypatch.setattr(kb, "KANBAN_ATTACHMENT_MAX_BYTES", 1024)
    d = _attach({"filename": "out.bin", "source_path": "out.bin"})
    assert "exceeds" in d.get("error", ""), d
    _assert_nothing_stored(tid)


def test_source_mutated_during_the_read_is_rejected(owner, monkeypatch):
    tid, workspace = owner
    real_read = os.read
    state = {"done": False}

    def growing_read(fd, n):
        if not state["done"]:
            state["done"] = True
            with open(workspace / "out.bin", "ab") as f:
                f.write(b"more")
        return real_read(fd, n)

    monkeypatch.setattr(os, "read", growing_read)
    d = _attach({"filename": "out.bin", "source_path": "out.bin"})
    assert "changed while" in d.get("error", ""), d
    _assert_nothing_stored(tid)


# --- 6. read-back verification rolls back --------------------------------------------------------


def test_readback_mismatch_removes_blob_and_row(owner, monkeypatch):
    from hermes_cli import kanban_db as kb
    tid, _ = owner
    real_store = kb.store_attachment_bytes

    def corrupting_store(conn, task_id, filename, data, **kw):
        att_id = real_store(conn, task_id, filename, data, **kw)
        Path(kb.get_attachment(conn, att_id).stored_path).write_bytes(data[:-1] + b"\xff")
        return att_id

    monkeypatch.setattr(kb, "store_attachment_bytes", corrupting_store)
    d = _attach({"filename": "out.bin", "source_path": "out.bin"})
    assert "read-back hash mismatch" in d.get("error", ""), d
    _assert_nothing_stored(tid)


# --- 7. kanban_attachments(verify=true) ----------------------------------------------------------


def test_default_attachments_output_is_unchanged(owner):
    tid, _ = owner
    _attach({"filename": "out.bin", "source_path": "out.bin"})
    out = _attachments()
    assert out["ok"] is True and out["task_id"] == tid
    (entry,) = out["attachments"]
    assert set(entry) == {"id", "filename", "content_type", "size", "uploaded_by", "stored_path",
                          "created_at"}
    assert "truncated" not in out
    assert _attachments({"verify": False}) == out


def test_verify_reports_hash_presence_size_and_event_match(owner):
    _tid, _ = owner
    _attach({"filename": "out.bin", "source_path": "out.bin"})
    out = _attachments({"verify": True})
    assert out["truncated"] is False
    (entry,) = out["attachments"]
    assert entry["sha256"] == PAYLOAD_SHA
    assert entry["blob_present"] is True
    assert entry["size_on_disk"] == len(PAYLOAD)
    assert entry["matches_attach_event"] is True


def test_verify_rejects_a_misspelt_flag_instead_of_reading_it_as_false(owner):
    """Theo advisory 2: ``"flase"`` must not quietly mean "do not verify"."""
    _attach({"filename": "out.bin", "source_path": "out.bin"})
    d = _attachments({"verify": "flase"})
    assert "verify must be a boolean" in d.get("error", ""), d
    assert "attachments" not in d


def test_verify_accepts_the_string_form_of_the_flag(owner):
    _attach({"filename": "out.bin", "source_path": "out.bin"})
    assert _attachments({"verify": "true"})["attachments"][0]["sha256"] == PAYLOAD_SHA


def test_verify_reports_a_tampered_blob(owner):
    tid, _ = owner
    _attach({"filename": "out.bin", "source_path": "out.bin"})
    Path(_rows(tid)[0].stored_path).write_bytes(PAYLOAD[:-1] + b"\x00")
    (entry,) = _attachments({"verify": True})["attachments"]
    assert entry["sha256"] == hashlib.sha256(PAYLOAD[:-1] + b"\x00").hexdigest() != PAYLOAD_SHA
    assert entry["matches_attach_event"] is False


def test_verify_reports_a_missing_blob(owner):
    tid, _ = owner
    _attach({"filename": "out.bin", "source_path": "out.bin"})
    Path(_rows(tid)[0].stored_path).unlink()
    (entry,) = _attachments({"verify": True})["attachments"]
    assert entry["blob_present"] is False
    assert entry["sha256"] is None


def test_verify_never_follows_a_planted_symlink_or_fifo(owner, tmp_path):
    """Theo B2: the call is open to every caller, so a planted link or pipe at ``stored_path``
    must neither redirect the read nor hang it."""
    tid, _ = owner
    _attach({"filename": "a.bin", "source_path": "out.bin"})
    _attach({"filename": "b.bin", "source_path": "out.bin"})
    first, second = [Path(r.stored_path) for r in _rows(tid)]
    secret = tmp_path / "secret.bin"
    secret.write_bytes(SECRET)
    first.unlink()
    os.symlink(secret, first)
    second.unlink()
    os.mkfifo(second)
    entries = _attachments({"verify": True})["attachments"]
    for entry in entries:
        assert entry["sha256"] is None, entry
        assert entry["hash_skipped"] == "unsafe", entry
        assert entry["blob_present"] is True, entry


def test_verify_caps_files_and_bytes_per_call(owner, monkeypatch):
    from tools import kanban_tools as kt
    _tid, _ = owner
    for name in ("a.bin", "b.bin", "c.bin"):
        _attach({"filename": name, "source_path": "out.bin"})
    monkeypatch.setattr(kt, "_VERIFY_MAX_FILES", 2)
    out = _attachments({"verify": True})
    assert out["truncated"] is True
    hashed = [a for a in out["attachments"] if a.get("sha256")]
    skipped = [a for a in out["attachments"] if a.get("hash_skipped") == "cap"]
    assert [a["filename"] for a in hashed] == ["a.bin", "b.bin"]  # oldest first
    assert [a["filename"] for a in skipped] == ["c.bin"]
    # A file that was not hashed has no verdict: unknown is None, never False (False reads as tampering).
    assert [a["matches_attach_event"] for a in skipped] == [None]
    assert [a["matches_attach_event"] for a in hashed] == [True, True]
    monkeypatch.setattr(kt, "_VERIFY_MAX_FILES", 50)
    monkeypatch.setattr(kt, "_VERIFY_MAX_BYTES", len(PAYLOAD) * 2)
    out = _attachments({"verify": True})
    assert out["truncated"] is True
    capped = [a for a in out["attachments"] if a.get("hash_skipped") == "cap"]
    assert [a["filename"] for a in capped] == ["c.bin"]
    assert [a["matches_attach_event"] for a in capped] == [None]


def test_matches_attach_event_follows_attachment_id_not_filename(owner):
    """A filename can be reused after a delete: the event match must not cross attachments."""
    from hermes_cli import kanban_db as kb
    tid, workspace = owner
    first = _attach({"filename": "same.bin", "source_path": "out.bin"})
    conn = _conn()
    try:
        kb.delete_attachment(conn, first["attachment_id"])
    finally:
        conn.close()
    (workspace / "other.bin").write_bytes(b"different bytes")
    second = _attach({"filename": "same.bin", "source_path": "other.bin"})
    assert second["attachment_id"] != first["attachment_id"]
    (entry,) = _attachments({"verify": True})["attachments"]
    assert entry["sha256"] == hashlib.sha256(b"different bytes").hexdigest()
    assert entry["matches_attach_event"] is True
    Path(_rows(tid)[0].stored_path).write_bytes(PAYLOAD)  # now equals the *deleted* attachment's bytes
    (entry,) = _attachments({"verify": True})["attachments"]
    assert entry["sha256"] == PAYLOAD_SHA
    assert entry["matches_attach_event"] is False


def test_event_without_attachment_id_gives_unknown_not_false(owner):
    """Events written before OPS-780 carry no ``attachment_id``: unknown (null), not a mismatch."""
    import base64
    tid, _ = owner
    _attach({"filename": "inline.bin", "content_base64": base64.b64encode(PAYLOAD).decode()})
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT id, payload FROM task_events WHERE task_id = ? AND kind = 'attached'",
            (tid,)).fetchone()
        old = {k: v for k, v in json.loads(row["payload"]).items() if k != "attachment_id"}
        conn.execute("UPDATE task_events SET payload = ? WHERE id = ?", (json.dumps(old), row["id"]))
        conn.commit()
    finally:
        conn.close()
    (entry,) = _attachments({"verify": True})["attachments"]
    assert entry["sha256"] == PAYLOAD_SHA
    assert entry["matches_attach_event"] is None
