import os
import subprocess
from pathlib import Path

import pytest

from hti import budgets

PIN_COMMIT = 'a6d60eda2aa6d0bf59189a79647ca8e35600a141'
RAW = f'https://raw.githubusercontent.com/NousResearch/hermes-agent/{PIN_COMMIT}/'


@pytest.fixture(scope='session')
def pin_source(tmp_path_factory):
    """Reads pin files: from HTI_PIN_SOURCE_DIR (an exported tree) if set, else from GitHub at the
    pinned commit (content addressed by the commit ID). Fetched files are cached for the session."""
    local = os.environ.get('HTI_PIN_SOURCE_DIR')
    cache = tmp_path_factory.mktemp('pin-src')

    def read(rel):
        if local:
            return (Path(local) / rel).read_text(encoding='utf-8')
        p = cache / rel
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            # curl, not urllib: urllib stalled on this host's IPv6 route where curl falls back
            subprocess.run(['curl', '-sfL', '--max-time', '60', '-o', str(p), RAW + rel], check=True)
        return p.read_text(encoding='utf-8')

    return read


def test_budget_table_loads_with_marks():
    table = budgets.load_budgets()
    by = {b.name: b for b in table}
    assert by['managed_finish_wait'].seconds == 30 and by['managed_finish_wait'].mark == 'worker-ending'
    assert by['rpc_reply'].seconds == 75 and by['receipt_recovery'].seconds == 180
    assert by['owner_silence'].seconds == 180
    assert {by[n].mark for n in ('rpc_timeout', 'event_stall', 'websocket_open')} == {'retried'}
    assert by['orphan_grace'].mark == 'not-reached' and by['orphan_grace'].seconds == 10
    assert by['admission_answer'].seconds == (5 + 1) * 120 + 60
    assert [b.name for b in budgets.worker_ending()] == [
        'managed_finish_wait', 'rpc_reply', 'receipt_recovery', 'owner_silence']


def test_budget_table_matches_pin_source(pin_source):
    """Every source line of the budget table is present at its recorded file:line at the pin.

    Plan Task 4 marks this `host`; it reads only pin source, so it runs in L1 (deviation noted in the PR)."""
    assert budgets.verify(budgets.load_budgets(), budgets.load_reason_map(), pin_source) == []


def test_reason_map_matches_pin_source(pin_source):
    reasons = budgets.load_reason_map()
    assert {r.match for r in reasons} == {'managed_finish_timeout', 'worker_receipt_timeout',
                                          'Kanban owner silent for', 'managed_worker_pipe_closed'}
    assert budgets.verify([], reasons, pin_source) == []


def test_verify_detects_a_moved_line():
    def fake(rel):
        return 'x\n' * 600
    problems = budgets.verify(budgets.load_budgets()[:1], [], fake)
    assert problems and 'agent/managed_worker.py:499' in problems[0]


def test_attribute_receipt_timeout_75_or_180():
    assert budgets.attribute('worker_receipt_timeout', []).name == 'rpc_reply'
    assert budgets.attribute('worker_receipt_timeout', ['INFO something else']).seconds == 75
    ctx = ['WARNING worker.persist seq 4: timed out; resending on a new connection (120s left)']
    hit = budgets.attribute('RuntimeError: worker_receipt_timeout', ctx)
    assert hit.name == 'receipt_recovery' and hit.seconds == 180
    assert budgets.attribute('managed_finish_timeout', []).seconds == 30
    assert budgets.attribute('GatewayClientError: Kanban owner silent for 181s: closed', []).name == 'owner_silence'
    assert budgets.attribute('managed_worker_pipe_closed', []) == 'pipe_close'


def test_attribute_unknown_reason_is_unattributed():
    assert budgets.attribute('KeyError: profile', []) == 'unattributed'
    assert budgets.attribute('', []) == 'unattributed'
    assert budgets.attribute(None, []) == 'unattributed'


def test_durations_report_flags_each_budget_exceeded():
    rep = budgets.durations_report([10, 60, 150])
    rows = {(r['budget'], r['duration']): r['exceeds'] for r in rep}
    assert rows[('managed_finish_wait', 10)] is False
    assert rows[('managed_finish_wait', 60)] is True
    assert rows[('managed_finish_wait', 150)] is True
    assert rows[('rpc_reply', 60)] is False and rows[('rpc_reply', 150)] is True
    assert rows[('owner_silence', 150)] is False and rows[('receipt_recovery', 150)] is False
    assert {r['budget'] for r in rep} == {'managed_finish_wait', 'rpc_reply', 'receipt_recovery', 'owner_silence'}
