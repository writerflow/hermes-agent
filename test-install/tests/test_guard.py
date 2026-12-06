import os
import shutil
from pathlib import Path

import pytest

from hti import guard as g
from hti.guard import Guard, GuardConfig, LiveReader, Observation, Thresholds

from helpers import FakeStatvfs, GiB, Result, tree_hash

FIX = Path(__file__).resolve().parent / 'fixtures' / 'live'
KILL_LINE = (FIX / 'gateway-kill.log').read_text().splitlines()[1]
MIN = 60.0


def _guard(threshold=10.0):
    return Guard(GuardConfig(disk_abort={'docker_root': 84, 'run_root': 95}), Thresholds(threshold, 'test'))


def obs(t, **kw):
    base = dict(t=t, log_lines=[], main_pid=100, n_restarts=0, gw_some_avg60=0.0, host_some_avg60=1.0,
                host_full_avg60=0.5, mounts={'docker_root': 82, 'run_root': 10})
    base.update(kw)
    return Observation(**base)


def kinds(events):
    return [e.kind for e in events]


def test_watchdog_kill_line_pauses_at_once():
    gd = _guard()
    assert gd.step(obs(0)) == []
    ev = gd.step(obs(10, log_lines=[KILL_LINE]))
    assert kinds(ev) == ['pause'] and 'strike' in ev[0].reason
    assert gd.state == 'paused'
    # A quiet ordinary log line does nothing.
    gd2 = _guard()
    gd2.step(obs(0))
    assert gd2.step(obs(10, log_lines=(FIX / 'gateway-quiet.log').read_text().splitlines())) == []


def test_mainpid_change_or_nrestarts_increase_pauses():
    gd = _guard()
    gd.step(obs(0))
    assert kinds(gd.step(obs(10, main_pid=101))) == ['pause']
    gd2 = _guard()
    gd2.step(obs(0))
    assert kinds(gd2.step(obs(10, n_restarts=1))) == ['pause']
    # Both at once are one strike, not two.
    gd3 = _guard()
    gd3.step(obs(0))
    assert kinds(gd3.step(obs(10, main_pid=101, n_restarts=1, log_lines=[KILL_LINE]))) == ['pause']
    assert gd3.strikes == 1


def test_resume_after_60_quiet_minutes_and_second_strike_aborts():
    gd = _guard()
    gd.step(obs(0))
    gd.step(obs(10, log_lines=[KILL_LINE]))
    assert gd.step(obs(10 + 59 * MIN)) == []
    assert gd.state == 'paused'
    assert kinds(gd.step(obs(10 + 60 * MIN))) == ['resume']
    ev = gd.step(obs(10 + 61 * MIN, main_pid=102))
    assert kinds(ev) == ['abort'] and gd.state == 'aborted'
    assert gd.step(obs(10 + 62 * MIN)) == []


def test_gateway_io_pressure_over_threshold_for_5_min_pauses_and_10_min_below_resumes():
    gd = _guard(threshold=10.0)
    gd.step(obs(0))
    assert gd.step(obs(10, gw_some_avg60=12.0)) == []
    assert gd.step(obs(10 + 4 * MIN, gw_some_avg60=12.0)) == []
    # dipping below resets the 5-minute clock
    assert gd.step(obs(10 + 4.5 * MIN, gw_some_avg60=9.0)) == []
    assert gd.step(obs(10 + 5 * MIN, gw_some_avg60=12.0)) == []
    assert gd.step(obs(10 + 9.9 * MIN, gw_some_avg60=12.0)) == []
    ev = gd.step(obs(10 + 10 * MIN, gw_some_avg60=12.0))
    assert kinds(ev) == ['pause'] and 'pressure' in ev[0].reason
    assert gd.step(obs(11 * MIN, gw_some_avg60=5.0)) == []
    assert gd.step(obs(20.9 * MIN, gw_some_avg60=5.0)) == []
    assert kinds(gd.step(obs(21 * MIN, gw_some_avg60=5.0))) == ['resume']
    # the host figure alone never pauses
    gd2 = _guard()
    gd2.step(obs(0))
    for i in range(1, 20):
        assert gd2.step(obs(i * MIN, host_some_avg60=90.0, host_full_avg60=60.0)) == []


def test_disk_84_percent_on_any_watched_mount_aborts_and_requests_purge():
    gd = _guard()
    gd.step(obs(0))
    ev = gd.step(obs(10, mounts={'docker_root': 84, 'run_root': 10}))
    assert kinds(ev) == ['abort'] and ev[0].purge is True and 'docker_root' in ev[0].reason
    gd2 = _guard()
    gd2.step(obs(0))
    assert kinds(gd2.step(obs(10, mounts={'docker_root': 82, 'run_root': 95}))) == ['abort']


def test_any_read_failure_pauses():
    gd = _guard()
    gd.step(obs(0))
    ev = gd.step(obs(10, read_error='io.pressure: Permission denied'))
    assert kinds(ev) == ['pause'] and 'read' in ev[0].reason
    # a first observation that fails also pauses
    gd2 = _guard()
    assert kinds(gd2.step(obs(0, read_error='systemctl failed'))) == ['pause']
    # reads that work again for 10 minutes resume
    assert gd.step(obs(10 + 9 * MIN)) == []
    assert kinds(gd.step(obs(10 + 10 * MIN + 1))) == ['resume']


def test_paused_time_not_counted_in_window():
    gd = _guard()
    gd.step(obs(0))
    gd.step(obs(100, log_lines=[KILL_LINE]))
    gd.step(obs(100 + 60 * MIN))  # resume
    assert gd.window_seconds(100 + 60 * MIN + 50) == pytest.approx(150)
    assert [e['kind'] for e in gd.log] == ['pause', 'resume']


# ---------- live reader ----------

def _live_tree(tmp_path):
    live = tmp_path / 'live'
    (live / 'logs').mkdir(parents=True)
    shutil.copy(FIX / 'gateway-quiet.log', live / 'logs' / 'gateway.log')
    cg = live / 'cgroup' / 'user.slice/user-1000.slice/user@1000.service/app.slice/hermes-gateway.service'
    cg.mkdir(parents=True)
    shutil.copy(FIX / 'io.pressure', cg / 'io.pressure')
    (live / 'proc').mkdir()
    shutil.copy(FIX / 'proc-pressure-io', live / 'proc' / 'io')
    return live


def _reader(live, opened):
    def opener(path, flags, *a):
        opened.append((str(path), flags))
        return os.open(path, flags, *a)

    show = (FIX / 'systemctl-show.txt').read_text()
    return LiveReader(
        log_path=live / 'logs' / 'gateway.log', cgroup_root=live / 'cgroup', proc_pressure=live / 'proc' / 'io',
        mounts={'docker_root': '/var/lib/docker'}, runner=lambda argv: Result(0, show, ''),
        statvfs=lambda p: FakeStatvfs(used=82, avail=18), opener=opener)


def test_guard_reader_opens_live_files_read_only(tmp_path):
    live = _live_tree(tmp_path)
    before = tree_hash(live)
    opened = []
    reader = _reader(live, opened)
    first = reader.observe(0)
    assert first.read_error is None
    assert first.log_lines == []  # tails from the end
    assert first.main_pid == 3237752 and first.n_restarts == 0
    assert first.gw_some_avg60 == 0.0 and first.host_some_avg60 == 3.96 and first.host_full_avg60 == 0.88
    assert first.mounts == {'docker_root': 82}
    assert tree_hash(live) == before
    # new lines appended by the (fake) live gateway are read on the next observation
    with open(live / 'logs' / 'gateway.log', 'a') as fh:
        fh.write(KILL_LINE + '\n')
    second = reader.observe(10)
    assert second.log_lines == [KILL_LINE]
    write_bits = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
    assert opened and all(flags & write_bits == 0 for _p, flags in opened)
    assert {Path(p).name for p, _f in opened} >= {'gateway.log', 'io.pressure', 'io'}


def test_reader_failure_is_reported_not_raised(tmp_path):
    live = _live_tree(tmp_path)
    (live / 'proc' / 'io').unlink()
    o = _reader(live, []).observe(0)
    assert o.read_error and 'io' in o.read_error
    bad = LiveReader(log_path=live / 'logs' / 'gateway.log', cgroup_root=live / 'cgroup',
                     proc_pressure=live / 'proc' / 'io', mounts={},
                     runner=lambda argv: Result(1, '', 'Failed to connect to bus'))
    assert 'systemctl' in bad.observe(0).read_error


class SeqReader:
    def __init__(self, seq):
        self.seq = list(seq)

    def observe(self, t):
        return self.seq.pop(0) if len(self.seq) > 1 else self.seq[0]


def test_raising_handler_escalates_to_abort_and_the_guard_keeps_observing():
    """Review M2: a pause handler that raises (say loadgen.stop) must not end the guard thread."""
    got = []

    def on_event(ev):
        got.append(ev)
        if ev.kind == 'pause':
            raise RuntimeError('loadgen.stop failed')

    reader = SeqReader([obs(0, read_error='EIO'), obs(10, mounts={'docker_root': 84, 'run_root': 10})])
    session = g.GuardSession(reader, _guard(), on_event=on_event, clock=iter(range(0, 1000, 10)).__next__)
    session.tick()
    session.tick()
    assert [e.kind for e in got][:1] == ['pause']
    assert 'abort' in [e.kind for e in got], 'a later 84 % reading (or the handler failure) still aborts'
    assert session.handler_errors and 'loadgen.stop failed' in session.handler_errors[0]
    assert session.guard.state == 'aborted'


def test_guard_thread_survives_a_raising_handler():
    got = []

    def on_event(ev):
        got.append(ev.kind)
        if ev.kind == 'pause':
            raise RuntimeError('boom')

    reader = SeqReader([obs(0, read_error='EIO'), obs(10, read_error='EIO'),
                        obs(20, mounts={'docker_root': 84, 'run_root': 10})])
    session = g.GuardSession(reader, _guard(), on_event=on_event, interval=0.01)
    session.start()
    try:
        import time
        end = time.monotonic() + 5
        while 'abort' not in got and time.monotonic() < end:
            time.sleep(0.02)
    finally:
        session.stop()
    assert 'abort' in got


def test_guard_session_reads_the_configured_gateway_log(tmp_path, monkeypatch):
    """Review m4: the log path comes from cfg.gateway_log, not live_roots[0]."""
    from hti import baseline
    from hti import config as hti_config
    from helpers import write_config
    seen = {}
    monkeypatch.setattr(baseline, 'check_thresholds_file',
                        lambda cfg: type('T', (), {'threshold': 5.0, 'rule': 'interim'})())
    monkeypatch.setattr(g, 'LiveReader', lambda log, mounts, **k: seen.setdefault('log', log))
    root = tmp_path / 'root'
    root.mkdir()
    cfg = hti_config.load(write_config(tmp_path, root, live_roots=[str(tmp_path / 'x')],
                                       extra=f'gateway_log = "{tmp_path}/gw.log"'))
    g.GuardSession.for_config(cfg)
    assert Path(seen['log']) == tmp_path / 'gw.log'


def test_handler_failure_aborts_with_no_later_abort_reading():
    """PR 53 advisory A1: the escalation itself aborts; no reading after it would abort."""
    got = []

    def on_event(ev):
        got.append(ev)
        if ev.kind == 'pause':
            raise RuntimeError('loadgen.stop failed')

    reader = SeqReader([obs(0, read_error='EIO')])   # a read failure pauses; nothing here aborts
    session = g.GuardSession(reader, _guard(), on_event=on_event, clock=iter(range(0, 1000, 10)).__next__)
    session.tick()
    assert kinds(got) == ['pause', 'abort']
    assert got[1].reason.startswith('pause handler failed: ') and 'loadgen.stop failed' in got[1].reason
    assert session.guard.state == 'aborted'
    session.tick()
    assert kinds(got) == ['pause', 'abort'], 'an aborted guard emits nothing more'


def test_reader_crash_inside_the_loop_aborts_and_ends_the_thread():
    """PR 53 advisory A1: an exception the reader does not turn into read_error, raised in _loop."""
    got = []

    class CrashAfterFirst:
        def __init__(self):
            self.n = 0

        def observe(self, t):
            self.n += 1
            if self.n > 1:
                raise ZeroDivisionError('reader bug')
            return obs(t)

    session = g.GuardSession(CrashAfterFirst(), _guard(), on_event=got.append, interval=0.01)
    session.start()          # the first tick runs on the caller's thread and reads cleanly
    session._thread.join(timeout=5)
    try:
        assert not session._thread.is_alive(), 'the loop ends once the guard has aborted'
        assert kinds(got) == ['abort']
        assert got[0].reason.startswith('guard tick failed: ') and 'reader bug' in got[0].reason
        assert any('ZeroDivisionError' in e for e in session.handler_errors)
    finally:
        session.stop()
