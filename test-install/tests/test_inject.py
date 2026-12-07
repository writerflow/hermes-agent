import json
import threading
import time

import pytest

from hti import inject, launcher
from hti import config as hti_config
from hti.docker import DockerCLI
from hti.inject import QuietOwner, StopRestart

from helpers import FakeRunner, write_config


class Rec:
    def __init__(self):
        self.rows = []

    def write(self, row):
        self.rows.append(row)


def _signals(runner):
    return [(c[-2], c[-1]) for c in runner.calls if 'kill' in c]


def _qo(tmp_path, runner, wait=None, ready=lambda: True):
    return QuietOwner(DockerCLI(runner), 'gw', owner_pid=lambda: 70, record=Rec(),
                      marker=tmp_path / 'owner-stopped.json', ready=ready, wait=wait)


def test_quiet_owner_sends_stop_then_cont_to_owner_only(tmp_path):
    runner = FakeRunner()
    qo = _qo(tmp_path, runner, wait=lambda s: False)
    out = qo.run(60)
    assert _signals(runner) == [('-STOP', '70'), ('-CONT', '70')]
    assert all(c[:5] == ['docker', 'exec', '-u', 'root', 'gw'] for c in runner.calls)
    assert out['kind'] == 'quiet_owner' and out['counts_for_u2'] is True and out['planned_s'] == 60
    assert qo.record.rows[-1]['kind'] == 'quiet_owner'
    assert not (tmp_path / 'owner-stopped.json').exists()


def test_outage_waits_for_three_turns_on_three_profiles(tmp_path):
    assert not inject.gate_ready([('t1', 'a'), ('t2', 'a'), ('t3', 'b')])
    assert not inject.gate_ready([('t1', 'a'), ('t2', 'b')])
    assert inject.gate_ready([('t1', 'a'), ('t2', 'b'), ('t3', 'c')])
    runner = FakeRunner()
    polls = iter([False, False, True])
    qo = _qo(tmp_path, runner, wait=lambda s: False, ready=lambda: next(polls))
    qo.run(10, ready_poll_s=0, ready_timeout_s=60)
    assert _signals(runner) == [('-STOP', '70'), ('-CONT', '70')]
    # never ready: no signal at all
    runner2 = FakeRunner()
    qo2 = _qo(tmp_path, runner2, wait=lambda s: False, ready=lambda: False)
    assert qo2.run(10, ready_poll_s=0, ready_timeout_s=0) is None
    assert _signals(runner2) == []


def test_end_now_sends_cont_immediately_and_is_idempotent(tmp_path):
    runner = FakeRunner()
    qo = _qo(tmp_path, runner)  # real Event wait
    t = threading.Thread(target=qo.run, args=(60,))
    started = time.monotonic()
    t.start()
    while not (tmp_path / 'owner-stopped.json').exists():
        time.sleep(0.01)
    qo.end_now()
    qo.end_now()
    t.join(timeout=5)
    assert not t.is_alive() and time.monotonic() - started < 5
    assert _signals(runner) == [('-STOP', '70'), ('-CONT', '70')]
    assert qo.record.rows[-1]['ended_early'] is True
    # end_now with no outage running does nothing
    qo.end_now()
    assert _signals(runner) == [('-STOP', '70'), ('-CONT', '70')]


def test_cont_is_sent_even_if_harness_is_interrupted(tmp_path):
    runner = FakeRunner()

    def interrupted(_s):
        raise KeyboardInterrupt

    qo = _qo(tmp_path, runner, wait=interrupted)
    with pytest.raises(KeyboardInterrupt):
        qo.run(60)
    assert _signals(runner) == [('-STOP', '70'), ('-CONT', '70')]
    assert not (tmp_path / 'owner-stopped.json').exists()


def test_stop_sends_cont_from_marker_after_a_crash(tmp_path):
    root = tmp_path / 'root'
    (root / 'R').mkdir(parents=True)
    cfg = hti_config.load(write_config(tmp_path, root, live_roots=[str(tmp_path / 'x')]))
    (root / 'R' / 'owner-stopped.json').write_text(json.dumps({'container': 'gw', 'pid': 70}))
    runner = FakeRunner()
    launcher.stop(cfg, 'R', docker=DockerCLI(runner))
    assert ['docker', 'exec', '-u', 'root', 'gw', 'kill', '-CONT', '70'] in runner.calls
    assert not (root / 'R' / 'owner-stopped.json').exists()


def test_stop_restart_outage_is_labelled_not_counting_for_u2():
    runner = FakeRunner()
    rec = Rec()
    out = StopRestart(DockerCLI(runner), 'gw', owner_pid=lambda: 70, record=rec).run()
    assert _signals(runner) == [('-TERM', '70')]
    assert out['kind'] == 'stop_restart' and out['counts_for_u2'] is False
    assert rec.rows[-1] == out


def test_ready_turning_true_after_end_now_sends_no_stop(tmp_path):
    """Review F1: a pause (end_now) while the outage waits for ready() cancels it for good."""
    runner = FakeRunner()
    calls = {'n': 0}
    qo = None

    def ready():
        calls['n'] += 1
        if calls['n'] == 1:
            qo.end_now()          # the guard pauses while the outage is still waiting
            return False
        return True               # the run tracker refreshed in_flight during the pause
    qo = _qo(tmp_path, runner, wait=lambda s: False, ready=ready)
    assert qo.run(60, ready_poll_s=0.01) is None
    assert not [c for c in runner.calls if '-STOP' in c]
    assert qo.record.rows == [] and not (tmp_path / 'owner-stopped.json').exists()


def test_end_now_before_run_cancels_it_even_when_ready_is_true(tmp_path):
    """The cancel flag is checked under the lock just before STOP, and run() never clears it."""
    runner = FakeRunner()
    qo = _qo(tmp_path, runner, wait=lambda s: False)
    qo.end_now()
    assert qo.run(60) is None
    assert not [c for c in runner.calls if '-STOP' in c]


def test_end_now_wakes_the_ready_wait_at_once(tmp_path):
    runner = FakeRunner()
    qo = _qo(tmp_path, runner, wait=lambda s: False, ready=lambda: False)
    t = threading.Thread(target=qo.run, args=(60,), kwargs={'ready_poll_s': 30.0})
    t.start()
    time.sleep(0.1)
    start = time.monotonic()
    qo.end_now()
    t.join(5)
    assert not t.is_alive() and time.monotonic() - start < 2.0


def test_quiet_owner_inner_cancel_check_sends_no_stop(tmp_path):
    """PR 54 advisory R2-3: an end_now that lands after the outer check (here, while the owner pid is
    read) is caught by the check under the lock, so no STOP is sent and no marker is written."""
    runner = FakeRunner()
    qo = None

    def owner_pid():
        qo.end_now()
        return 70
    qo = QuietOwner(DockerCLI(runner), 'gw', owner_pid=owner_pid, record=Rec(),
                    marker=tmp_path / 'owner-stopped.json', ready=lambda: True, wait=lambda s: False)
    assert qo.run(60) is None
    assert not [c for c in runner.calls if '-STOP' in c]
    assert not (tmp_path / 'owner-stopped.json').exists() and qo.record.rows == []
