"""The ``attached`` event names the attachment it recorded (OPS-780 plan v2, section 3.1).

A filename can be reused after a delete, so a consumer that matches an event to an attachment
must use ``attachment_id``; ``sha256`` is recorded when the writer computed one.
"""
from __future__ import annotations

import hashlib

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def conn(tmp_path, isolated_kanban_paths):
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    with kbc.connect_closing() as c:
        yield c


def _attached(conn, tid):
    return [e.payload for e in kb.list_events(conn, tid) if e.kind == "attached"]


def test_event_carries_the_new_attachment_id_and_the_hash_when_given(conn):
    tid = kb.create_task(conn, title="t")
    digest = hashlib.sha256(b"payload").hexdigest()
    att_id = kb.store_attachment_bytes(conn, tid, "p.bin", b"payload", sha256=digest)
    (event,) = _attached(conn, tid)
    assert event == {
        "filename": "p.bin", "size": 7, "by": None, "attachment_id": att_id, "sha256": digest}


def test_event_without_a_hash_has_no_sha256_key(conn):
    tid = kb.create_task(conn, title="t")
    att_id = kb.store_attachment_bytes(conn, tid, "p.bin", b"payload")
    (event,) = _attached(conn, tid)
    assert event["attachment_id"] == att_id
    assert "sha256" not in event


def test_attachment_ids_are_never_reused_after_a_delete(conn):
    tid = kb.create_task(conn, title="t")
    first = kb.store_attachment_bytes(conn, tid, "p.bin", b"one")
    kb.delete_attachment(conn, first)
    second = kb.store_attachment_bytes(conn, tid, "p.bin", b"two")
    assert second != first
    assert [e["attachment_id"] for e in _attached(conn, tid)] == [first, second]
