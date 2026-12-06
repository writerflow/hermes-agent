import json
from pathlib import Path

from hti import observer

from helpers import FakeRunner


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_liveness_series_one_per_second_and_rtt_recorded(tmp_path):
    clock = Clock()

    def probe():
        clock.t += 0.25          # the call takes 250 ms
        return clock.t < 2.0     # third and fourth probes fail

    def sleep(s):
        clock.t += s

    lp = observer.LivenessProbe(tmp_path / 'liveness.csv', probe, clock=clock, sleep=sleep)
    lp.run(count=4)
    rows = [l.split(',') for l in (tmp_path / 'liveness.csv').read_text().splitlines()]
    assert rows[0] == ['t', 'rtt_s', 'ok']
    ts = [float(r[0]) for r in rows[1:]]
    assert ts == [0.0, 1.0, 2.0, 3.0]
    assert [float(r[1]) for r in rows[1:]] == [0.25] * 4
    assert [r[2] for r in rows[1:]] == ['1', '1', '0', '0']


def test_liveness_probe_that_raises_is_a_failed_sample(tmp_path):
    clock = Clock()

    def probe():
        raise TimeoutError('no answer')

    lp = observer.LivenessProbe(tmp_path / 'l.csv', probe, clock=clock, sleep=lambda s: None)
    lp.run(count=1)
    assert (tmp_path / 'l.csv').read_text().splitlines()[1].endswith(',0')


def test_run_outcome_records_failure_source():
    worker_log = ('2026-12-06 10:00:01 INFO agent.managed_worker: turn started\n'
                  'Traceback (most recent call last):\n'
                  '  File "agent/managed_worker.py", line 500, in _finish\n'
                  "ValueError: managed_finish_timeout\n")
    assert observer.failure_source(worker_log=worker_log) == ('managed-worker.log', 'ValueError: managed_finish_timeout')
    stderr = 'hermes_cli.gateway_client.GatewayClientError: Kanban owner silent for 181s: connection closed\n'
    assert observer.failure_source(submitter_stderr=stderr) == (
        'submitter stderr', 'hermes_cli.gateway_client.GatewayClientError: Kanban owner silent for 181s: connection closed')
    assert observer.failure_source() == ('none', '')
    # the worker log wins when both name a reason
    assert observer.failure_source(worker_log=worker_log, submitter_stderr=stderr)[0] == 'managed-worker.log'


def test_side_effect_counter_detects_duplicate_call_ids(tmp_path):
    p = tmp_path / 'hti-side-effects.log'
    p.write_text('call_a\ncall_b\ncall_a\n\ncall_c\ncall_a\n')
    assert observer.duplicate_call_ids(p) == {'call_a': 3}
    assert observer.duplicate_call_ids(tmp_path / 'missing.log') == {}


def test_record_meta_stores_image_id_and_role(tmp_path):
    info = {'Id': 'sha256:abc', 'Config': {'Labels': {'hti.role': 'control'}}}
    meta = observer.write_meta(tmp_path, 'R', image_tag='hti-control-u1:v0.23.6', image_inspect=info)
    on_disk = json.loads((tmp_path / 'R' / 'record' / 'meta.json').read_text())
    assert on_disk == meta
    assert meta['image_id'] == 'sha256:abc' and meta['role'] == 'control' and meta['image_tag'] == 'hti-control-u1:v0.23.6'
    meta2 = observer.write_meta(tmp_path, 'S', image_tag='x', image_inspect={'Id': 'sha256:d', 'Config': {}})
    assert meta2['role'] == 'unlabelled'
