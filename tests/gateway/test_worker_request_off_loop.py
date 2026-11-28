"""worker.persist's claim and verify reads run off the owner loop: a slow SQLite read in
worker_claim_origin / worker_retry_target must not stall every other session, timer and socket
(a stalled loop drops every managed worker). Real live child process, real psutil checks."""
import asyncio
import contextlib
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

SLOW_S = 0.6
MAX_LOOP_GAP_S = 0.25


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


@pytest.mark.platforms("linux")
@pytest.mark.parametrize('slow', ['worker_claim_origin', 'worker_retry_target'])
def test_worker_persist_reads_never_block_the_loop(monkeypatch, slow):
    import hermes_state_worker_compression as compression
    from gateway import session_authorities, session_worker
    from hermes_state_runtime import RuntimeStoreError

    def blocking(real):
        def read(db, params):
            time.sleep(SLOW_S)  # health: allow HX013 -- a blocking read IS the behaviour under test
            return real(db, params)
        return read
    monkeypatch.setattr(session_authorities, 'require_serving', lambda authority: None)
    monkeypatch.setattr(compression, slow, blocking(
        lambda db, params: params['session_id']))
    authority = SimpleNamespace(profile_id='p', db=_EmptyDB(), epoch=1)
    connection = SimpleNamespace(authority=authority,
                                 actor=SimpleNamespace(profile_id='p', capabilities=frozenset({'worker:adopt'}),
                                                       subject='s'))

    async def scenario(pid, birth):
        gaps, stop = [], asyncio.Event()

        async def heartbeat():
            last = time.monotonic()
            while not stop.is_set():
                await asyncio.sleep(0.01)
                now = time.monotonic()
                gaps.append(now - last)
                last = now
        beat = asyncio.create_task(heartbeat())
        await asyncio.sleep(0.05)
        params = dict(profile_id='p', session_id='s', execution_id='e', generation=1, pid=pid,
                      birth=birth, secret='x' * 32, epoch=1, sequence=1, operation='tool.x', payload={})
        started = time.monotonic()
        with pytest.raises(RuntimeStoreError, match='not_found'):
            await session_worker.worker_request(connection, None, params, operation='persist')
        elapsed = time.monotonic() - started
        stop.set()
        await beat
        return elapsed, max(gaps)

    with _worker_process() as (pid, birth):
        elapsed, worst_gap = asyncio.run(scenario(pid, birth))
    assert elapsed >= SLOW_S, 'the slow read never ran; the test proves nothing'
    assert worst_gap < MAX_LOOP_GAP_S, f'{slow} stalled the event loop for {worst_gap:.2f}s'
