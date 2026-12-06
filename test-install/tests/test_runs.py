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
