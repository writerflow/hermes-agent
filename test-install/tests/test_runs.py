"""runs.jsonl rows from Kanban run snapshots, outages and the side-effect file."""
import json

from hti.runs import RunTracker


def _outages(path, *rows):
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows))


def _snap(**kw):
    base = {'run_key': 't1:1', 'task_id': 't1', 'card': 'c1', 'profile': 'a', 'status': 'done',
            'outcome': 'completed', 'error': None, 'started_at': 100, 'ended_at': 300, 'log': []}
    base.update(kw)
    return base


def _rows(path):
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def test_run_alive_across_a_quiet_outage_is_attributed_to_it(tmp_path):
    out = tmp_path / 'outages.jsonl'
    _outages(out, {'id': 'o1', 'kind': 'quiet_owner', 'start': 150.0, 'end': 210.0, 'duration_s': 60.0})
    t = RunTracker(tmp_path / 'runs.jsonl', out, clock=lambda: 400)
    t.update([_snap(outcome='gave_up', status='failed', error='Kanban owner silent for 30s: no answer')])
    (row,) = _rows(tmp_path / 'runs.jsonl')
    assert row['run_id'] == 't1:1' and row['outage_id'] == 'o1'
    assert row['worker_alive_at_start'] is True and row['alive_at_owner_return'] is True
    assert row['outcome'] == 'gave_up' and row['exit_reason'].startswith('Kanban owner silent for 30s')


def test_run_started_after_the_outage_has_no_outage(tmp_path):
    out = tmp_path / 'outages.jsonl'
    _outages(out, {'id': 'o1', 'kind': 'quiet_owner', 'start': 50.0, 'end': 60.0, 'duration_s': 10.0})
    t = RunTracker(tmp_path / 'runs.jsonl', out, clock=lambda: 400)
    t.update([_snap()])
    assert _rows(tmp_path / 'runs.jsonl')[0]['outage_id'] is None


def test_running_runs_wait_and_each_run_is_written_once(tmp_path):
    out = tmp_path / 'outages.jsonl'
    _outages(out)
    t = RunTracker(tmp_path / 'runs.jsonl', out, clock=lambda: 400)
    t.update([_snap(ended_at=None, outcome=None, status='running')])
    assert _rows(tmp_path / 'runs.jsonl') == []
    t.update([_snap()])
    t.update([_snap()])
    assert len(_rows(tmp_path / 'runs.jsonl')) == 1


def test_final_flush_writes_still_running_runs_and_marks_lost_after_15_minutes(tmp_path):
    out = tmp_path / 'outages.jsonl'
    _outages(out, {'id': 'o1', 'kind': 'quiet_owner', 'start': 150.0, 'end': 210.0, 'duration_s': 60.0})
    t = RunTracker(tmp_path / 'runs.jsonl', out, clock=lambda: 210 + 901)
    t.update([_snap(ended_at=None, outcome=None, status='running')])
    t.flush()
    (row,) = _rows(tmp_path / 'runs.jsonl')
    assert row['outcome'] == 'running' and row['lost_after_15m'] is True and row['alive_at_owner_return'] is True


def test_exit_reason_from_the_worker_log_when_the_run_has_no_error(tmp_path):
    out = tmp_path / 'outages.jsonl'
    _outages(out)
    t = RunTracker(tmp_path / 'runs.jsonl', out, clock=lambda: 400)
    log = ['starting', 'worker exit: managed_finish_timeout (finish wait 30s)', 'bye']
    t.update([_snap(outcome='crashed', status='crashed', log=log)])
    row = _rows(tmp_path / 'runs.jsonl')[0]
    assert row['exit_reason'] == 'worker exit: managed_finish_timeout (finish wait 30s)'
    assert row['log_context'] == log


def test_call_ids_come_from_the_side_effect_file_by_card(tmp_path):
    out = tmp_path / 'outages.jsonl'
    _outages(out)
    side = tmp_path / 'hti-side-effects.log'
    side.write_text('c1 call_a\nc2 call_b\nc1 call_a\n')
    t = RunTracker(tmp_path / 'runs.jsonl', out, side_effects=side, clock=lambda: 400)
    t.update([_snap()])
    assert _rows(tmp_path / 'runs.jsonl')[0]['call_ids'] == ['call_a', 'call_a']


def test_blocked_outcome_is_booked_to_failures(tmp_path):
    out = tmp_path / 'outages.jsonl'
    _outages(out)
    t = RunTracker(tmp_path / 'runs.jsonl', out, clock=lambda: 400)
    t.update([_snap(outcome='blocked', status='blocked')])
    assert _rows(tmp_path / 'runs.jsonl')[0]['booked_to_failures'] is True


# ---------- WRI-2753: intended parks and adoptability ----------

REQ = 'kanban:["hti-R","t1",1]'
OWNER = {'db': '/opt/data/state.db', 'session_id': 's1', 'request_id': REQ}


class FakeState:
    """Pin-shaped answers of hti.state.StateReader.read: epoch, admission rows, worker rows."""

    def __init__(self, epoch=5, admissions=(), workers=(), error=None):
        self.epoch, self.admissions, self.workers, self.error = epoch, list(admissions), list(workers), error
        self.calls = []

    def __call__(self, db, *, request_id=None, session_ids=(), payload_like=None, principal_id=None):
        self.calls.append({'db': db, 'request_id': request_id, 'session_ids': list(session_ids)})
        if self.error:
            return {'epoch': None, 'admissions': [], 'workers': [], 'error': self.error}
        adm = [a for a in self.admissions if request_id is None or a['request_id'] == request_id]
        return {'epoch': self.epoch, 'admissions': adm, 'workers': list(self.workers), 'error': None}


def _adm(aid='a1', status='terminal', outcome='interrupted', owner_epoch=4, request_id=REQ, session='s1'):
    return {'admission_id': aid, 'request_id': request_id, 'principal_id': 'kanban', 'target_session_id': session,
            'status': status, 'outcome': outcome, 'owner_epoch': owner_epoch, 'generation': 1}


def _events(path, *rows):
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows))
    return path


def _park_line(aid):
    return f'Lost automation admission {aid} on session s1 settled interrupted (not replayed)'


def _tracker(tmp_path, state, *outage_rows, events=(), clock=lambda: 400, **kw):
    out = tmp_path / 'outages.jsonl'
    _outages(out, *outage_rows)
    ev = _events(tmp_path / 'gateway_events.jsonl', *events)
    return RunTracker(tmp_path / 'runs.jsonl', out, clock=clock, state=state, events_path=ev, **kw)


RESTART = {'id': 'o1', 'kind': 'stop_restart', 'start': 200.0, 'end': 200.0}


def test_run_settled_by_boot_recovery_is_an_intended_park(tmp_path):
    state = FakeState(epoch=5, admissions=[_adm('a1', owner_epoch=4)])
    t = _tracker(tmp_path, state, RESTART,
                 events=[{'kind': 'boot_park', 'admission_id': 'a1', 'session_id': 's1', 't': 210.0,
                          'line': _park_line('a1')}])
    t.update([_snap(outcome='crashed', status='crashed', ended_at=205, owner_admitted=OWNER)])
    (row,) = _rows(tmp_path / 'runs.jsonl')
    assert row['admission_id'] == 'a1'
    assert row['intended_park'] is True and row['park_kind'] == 'boot'
    assert row['park_outage_id'] == 'o1'
    assert _park_line('a1') in json.dumps(row['park_evidence'])
    assert row['observed']['park'] is True
    assert state.calls[0]['db'] == '/opt/data/state.db' and state.calls[0]['request_id'] == REQ


def test_park_line_for_another_admission_does_not_mark_the_run(tmp_path):
    state = FakeState(epoch=5, admissions=[_adm('a1', status='terminal', outcome='completed', owner_epoch=5)])
    t = _tracker(tmp_path, state, RESTART,
                 events=[{'kind': 'boot_park', 'admission_id': 'a2', 'session_id': 's1', 't': 210.0,
                          'line': _park_line('a2')}])
    t.update([_snap(outcome='crashed', status='crashed', ended_at=205, owner_admitted=OWNER)])
    (row,) = _rows(tmp_path / 'runs.jsonl')
    assert row['intended_park'] is False and row['park_kind'] is None
