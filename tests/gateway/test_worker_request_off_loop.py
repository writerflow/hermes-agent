"""worker.persist's claim and verify reads run off the owner loop: a slow SQLite read in
worker_claim_origin / worker_retry_target must not stall every other session, timer and socket
(a stalled loop drops every managed worker). A profile that retires while those reads wait must
refuse the write. Covers all three call-site modules (session_worker, session_worker_child,
session_worker_delegation). Real live child process, real psutil checks."""
import asyncio
import contextlib
import sqlite3
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

# The blocking read asks the loop to set an event and waits for it. A loop that is blocked by
# the read itself never runs the callback, so the wait times out. No wall-clock threshold.
LOOP_TURN_TIMEOUT_S = 5.0
OPERATIONS = ['tool.x', 'child.reserve', 'delegation.x']


@contextlib.contextmanager
def _worker_process():
    import psutil
    from hermes_cli.process_identity import worker_birth
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    try:
        yield child.pid, worker_birth(psutil.Process(child.pid))
    finally:
        child.kill()
        child.wait(timeout=10)


class _EmptyDB:
    """worker_executions has no row, so _verify ends in not_found after its read."""
    @contextlib.contextmanager
    def _read_ctx(self):
        conn = sqlite3.connect(':memory:')
        conn.row_factory = sqlite3.Row
        conn.execute('CREATE TABLE worker_executions (execution_id TEXT, session_id TEXT, '
                     'generation INTEGER, adoption_digest TEXT)')
        conn.execute('CREATE TABLE worker_receipts (execution_id TEXT, sequence INTEGER, result_json TEXT)')
        try:
            yield conn
        finally:
            conn.close()


def _connection():
    authority = SimpleNamespace(profile_id='p', db=_EmptyDB(), epoch=1, retired=False,
                                authorize=lambda *args: None, _require_admission_open=lambda: None)
    return SimpleNamespace(authority=authority,
                           actor=SimpleNamespace(profile_id='p', capabilities=frozenset({'worker:adopt'}),
                                                 subject='s'))


def _params(pid, birth, operation):
    return dict(profile_id='p', session_id='s', execution_id='e', generation=1, pid=pid,
                birth=birth, secret='x' * 32, epoch=1, sequence=1, operation=operation, payload={})


@pytest.mark.platforms("linux")
@pytest.mark.parametrize('operation', OPERATIONS)
@pytest.mark.parametrize('slow', ['worker_claim_origin', 'worker_retry_target'])
def test_worker_persist_reads_never_block_the_loop(monkeypatch, slow, operation):
    import hermes_state_worker_compression as compression
    from gateway import session_worker
    from hermes_state_runtime import RuntimeStoreError

    turns, loop_holder = [], []

    def blocking(real):
        def read(db, params):
            turned = threading.Event()
            loop_holder[0].call_soon_threadsafe(turned.set)  # runs only if the loop is free
            turns.append(turned.wait(LOOP_TURN_TIMEOUT_S))
            return real(db, params)
        return read
    monkeypatch.setattr(compression, slow, blocking(lambda db, params: params['session_id']))
    connection = _connection()

    async def scenario(pid, birth):
        loop_holder.append(asyncio.get_running_loop())
        with pytest.raises(RuntimeStoreError, match='not_found'):
            await session_worker.worker_request(connection, None, _params(pid, birth, operation),
                                                operation='persist')

    with _worker_process() as (pid, birth):
        asyncio.run(scenario(pid, birth))
    assert turns, 'the slow read never ran; the test proves nothing'
    assert turns == [True], f'{slow} ({operation}) stalled the event loop'


def _spy_writes(monkeypatch, writes):
    """Every write entry point of the three call sites records instead of writing."""
    from gateway import session_worker, session_worker_child, session_worker_delegation

    def record(name):
        def write(*args, **kwargs):
            writes.append(name)
            return {}
        return write
    for module, names in ((session_worker, ('mutate_worker_execution', 'adopt_worker_execution',
                                            'register_worker_execution')),
                          (session_worker_child, ('apply_worker_receipt',)),
                          (session_worker_delegation, ('persist_worker_delegation',))):
        for name in names:
            monkeypatch.setattr(module, name, record(name))
    monkeypatch.setattr(session_worker_child, 'delegation_limits', lambda *args: (0, 0))


@pytest.mark.platforms("linux")
@pytest.mark.parametrize('operation', ['tool.x', 'child.reserve', 'delegation.x', 'adopt', 'register'])
def test_worker_persist_refuses_write_when_profile_retires_during_reads(monkeypatch, operation):
    import hermes_state_worker_compression as compression
    from gateway import session_worker
    from hermes_state_runtime import RuntimeStoreError

    connection = _connection()
    writes = []
    _spy_writes(monkeypatch, writes)

    def retiring_read(db, params):
        connection.authority.retired = True  # retirement completes while the claim read waits
        return params['session_id']
    monkeypatch.setattr(compression, 'worker_claim_origin', retiring_read)
    monkeypatch.setattr(session_worker, '_verify', lambda *args: None)  # the verify read passes

    async def scenario(pid, birth):
        params = _params(pid, birth, operation)
        verb = 'persist'
        if operation in ('adopt', 'register'):
            verb = operation
            params = {key: value for key, value in params.items()
                      if key not in ('epoch', 'sequence', 'operation', 'payload')}
        if operation == 'register':
            params['kind'] = 'compute'
        with pytest.raises(RuntimeStoreError, match='runtime_retired'):
            await session_worker.worker_request(connection, None, params, operation=verb)

    with _worker_process() as (pid, birth):
        asyncio.run(scenario(pid, birth))
    assert writes == [], f'a write went out after the profile retired: {writes}'
