import pytest

from hti.guard import GuardEvent
from hti.runcontrol import RunControl


class Log:
    def __init__(self):
        self.calls = []


class Part:
    def __init__(self, log, name, fail=None):
        self.log, self.name, self.fail = log, name, fail

    def __getattr__(self, method):
        def call(*a, **k):
            self.log.calls.append(f'{self.name}.{method}')
            if self.fail == method:
                raise RuntimeError(f'{self.name}.{method} failed')
        return call


def _rc(log, **fail):
    return RunControl(scheduler=Part(log, 'scheduler', fail.get('scheduler')),
                      loadgen=Part(log, 'loadgen', fail.get('loadgen')),
                      quiet_owner=Part(log, 'owner', fail.get('owner')),
                      record=Part(log, 'record'), purge=lambda reason: log.calls.append('purge'))


def test_guard_pause_stops_running_loadgen_and_conts_owner():
    log = Log()
    _rc(log).apply([GuardEvent('pause', 'strike: watchdog kill line', 10.0)])
    assert log.calls == ['scheduler.stop_scheduling', 'loadgen.stop', 'owner.end_now', 'record.write']
    log2 = Log()
    _rc(log2).apply([GuardEvent('abort', 'disk docker_root at 84 %', 20.0, purge=True)])
    assert log2.calls == ['scheduler.stop_scheduling', 'loadgen.stop', 'owner.end_now', 'record.write', 'purge']


def test_owner_is_conted_even_if_stopping_the_load_fails():
    log = Log()
    with pytest.raises(RuntimeError, match='loadgen.stop'):
        _rc(log, loadgen='stop').apply([GuardEvent('pause', 'pressure', 1.0)])
    assert log.calls == ['scheduler.stop_scheduling', 'loadgen.stop', 'owner.end_now', 'record.write']


def test_resume_records_then_restarts_scheduling():
    log = Log()
    rc = _rc(log)
    rc.apply([GuardEvent('pause', 'pressure', 1.0)])
    log.calls.clear()
    rc.apply([GuardEvent('resume', 'pressure back below', 2.0)])
    assert log.calls == ['record.write', 'scheduler.resume_scheduling']
    assert rc.paused is False
