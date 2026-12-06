import textwrap

import pytest

from hti import pytest_hostgate

from helpers import write_config

HOST_TESTS = textwrap.dedent('''
    import pytest

    @pytest.mark.host
    def test_one(host_gate):
        pass

    @pytest.mark.host
    def test_two():
        pass
''')


def _run(pytester, monkeypatch, env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    pytester.makeini('[pytest]\nmarkers =\n    host: h\n')
    pytester.makepyfile(test_host=HOST_TESTS)
    return pytester.inline_run('-p', 'hti.pytest_hostgate', '-p', 'no:cacheprovider')


def test_host_tests_skip_without_the_variable(pytester, monkeypatch):
    monkeypatch.delenv('HTI_HOST_TESTS', raising=False)
    res = _run(pytester, monkeypatch, {})
    res.assertoutcome(skipped=2)


def test_host_tests_refuse_without_preflight_pass(pytester, monkeypatch, tmp_path):
    cfg = write_config(tmp_path, tmp_path / 'absent-root', live_roots=[str(tmp_path / 'x')])
    res = _run(pytester, monkeypatch, {'HTI_HOST_TESTS': '1', 'HTI_RUN_CONFIG': str(cfg)})
    passed, skipped, failed = res.listoutcomes()
    assert not passed and not skipped
    assert len(failed) == 2  # every host test fails, also one that does not ask for the fixture
    text = '\n'.join(str(r.longrepr) for r in failed)
    assert 'preflight refused' in text and 'does not exist' in text


def test_host_tests_need_a_run_config(pytester, monkeypatch):
    monkeypatch.delenv('HTI_RUN_CONFIG', raising=False)
    res = _run(pytester, monkeypatch, {'HTI_HOST_TESTS': '1'})
    res.assertoutcome(failed=2)


class FakeGuardSession:
    def __init__(self, cfg, on_event=None):
        self.calls = 0
        self.started = self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def pause_reason(self):
        self.calls += 1
        return 'fake pause: watchdog kill line' if self.calls > 1 else None


def test_host_session_runs_guard(pytester, monkeypatch, tmp_path):
    made = []

    def factory(cfg, on_event):
        made.append(FakeGuardSession(cfg, on_event))
        return made[-1]

    monkeypatch.setattr(pytest_hostgate, 'GUARD_FACTORY', factory)
    monkeypatch.setattr(pytest_hostgate, 'PREFLIGHT', lambda cfg: (True, []))
    cfg = write_config(tmp_path, tmp_path, live_roots=[str(tmp_path / 'x')])
    res = _run(pytester, monkeypatch, {'HTI_HOST_TESTS': '1', 'HTI_RUN_CONFIG': str(cfg)})
    passed, skipped, failed = res.listoutcomes()
    assert len(made) == 1 and made[0].started and made[0].stopped
    during = [r for r in failed if r.when == 'call' and r.nodeid.endswith('test_one')]
    assert during, 'a guard pause during a host test fails that test in its call phase'
    assert 'paused during the test: fake pause' in str(during[0].longrepr)


class EmittingGuard:
    """A fake session guard that hands events to the gate's on_event, as GuardSession does."""
    def __init__(self, cfg, on_event):
        self.on_event = on_event
        self.started = self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def pause_reason(self):
        return None

    def emit(self, kind):
        from hti.guard import GuardEvent
        self.on_event(GuardEvent(kind, f'fake {kind}', 0.0))


PAUSE_THEN_RESUME = textwrap.dedent('''
    import pytest

    @pytest.mark.host
    def test_paused_and_resumed(host_gate):
        host_gate.guard.emit('pause')
        host_gate.guard.emit('resume')

    @pytest.mark.host
    def test_quiet(host_gate):
        pass
''')


def test_pause_then_resume_within_a_test_still_fails_it(pytester, monkeypatch, tmp_path):
    """Review M3: the gate records every pause or abort during a test; a later resume does not hide it."""
    monkeypatch.setattr(pytest_hostgate, 'GUARD_FACTORY', EmittingGuard)
    monkeypatch.setattr(pytest_hostgate, 'PREFLIGHT', lambda cfg: (True, []))
    cfg = write_config(tmp_path, tmp_path, live_roots=[str(tmp_path / 'x')])
    for k, v in {'HTI_HOST_TESTS': '1', 'HTI_RUN_CONFIG': str(cfg)}.items():
        monkeypatch.setenv(k, v)
    pytester.makeini('[pytest]\nmarkers =\n    host: h\n')
    pytester.makepyfile(test_host=PAUSE_THEN_RESUME)
    res = pytester.inline_run('-p', 'hti.pytest_hostgate', '-p', 'no:cacheprovider')
    passed, skipped, failed = res.listoutcomes()
    assert [r.nodeid.split('::')[-1] for r in failed] == ['test_paused_and_resumed']
    assert 'fake pause' in str(failed[0].longrepr)
    assert [r.nodeid.split('::')[-1] for r in passed if r.when == 'call'] == ['test_quiet']


class FakeLoad:
    def __init__(self):
        self.stopped = 0

    def stop(self):
        self.stopped += 1


class FakeOwner:
    def __init__(self):
        self.ended = 0

    def end_now(self):
        self.ended += 1


def test_gate_pause_stops_registered_load_and_owner_outage():
    from hti.guard import GuardEvent
    ctl = pytest_hostgate.GateControl()
    load, owner = FakeLoad(), FakeOwner()
    ctl.register(loadgen=load, quiet_owner=owner)
    ctl.on_event(GuardEvent('pause', 'pressure', 1.0))
    assert load.stopped == 1 and owner.ended == 1
    ctl.on_event(GuardEvent('resume', 'cleared', 2.0))
    assert load.stopped == 1 and owner.ended == 1
    ctl.on_event(GuardEvent('abort', 'disk', 3.0, purge=True))
    assert load.stopped == 2 and owner.ended == 2
    assert [e['event'] for e in ctl.events] == ['pause', 'resume', 'abort']
    ctl.unregister(loadgen=load, quiet_owner=owner)
    ctl.on_event(GuardEvent('pause', 'again', 4.0))
    assert load.stopped == 2 and owner.ended == 2


def test_session_guard_is_built_with_the_gate_on_event(pytester, monkeypatch, tmp_path):
    made = []

    def factory(cfg, on_event):
        made.append(on_event)
        return EmittingGuard(cfg, on_event)

    monkeypatch.setattr(pytest_hostgate, 'GUARD_FACTORY', factory)
    monkeypatch.setattr(pytest_hostgate, 'PREFLIGHT', lambda cfg: (True, []))
    cfg = write_config(tmp_path, tmp_path, live_roots=[str(tmp_path / 'x')])
    res = _run(pytester, monkeypatch, {'HTI_HOST_TESTS': '1', 'HTI_RUN_CONFIG': str(cfg)})
    assert len(made) == 1 and getattr(made[0], '__self__', None).__class__.__name__ == 'GateControl'


def test_gate_register_refuses_once_paused_or_aborted():
    """PR 53 advisory A2: nothing new may start under a paused or aborted guard."""
    from hti.guard import GuardEvent
    ctl = pytest_hostgate.GateControl()
    ctl.on_event(GuardEvent('pause', 'pressure', 1.0))
    with pytest.raises(pytest_hostgate.GateClosed, match='paused'):
        ctl.register(loadgen=FakeLoad())
    ctl.on_event(GuardEvent('resume', 'cleared', 2.0))
    ctl.register(loadgen=FakeLoad())
    ctl.on_event(GuardEvent('abort', 'second strike', 3.0))
    with pytest.raises(pytest_hostgate.GateClosed, match='aborted'):
        ctl.register(quiet_owner=FakeOwner())


def test_gate_abort_runs_registered_teardowns():
    """PR 53 advisory A2: on any abort the gate runs `hti stop` for every run a host test registered.
    PR 54 review F3: a disk abort (purge=True) passes purge=True, so each run gets `hti stop --purge`."""
    from hti.guard import GuardEvent
    ctl = pytest_hostgate.GateControl()
    stopped = []
    ctl.register(teardown=lambda purge: stopped.append(('run-a', purge)))
    ctl.register(teardown=lambda purge: (_ for _ in ()).throw(RuntimeError('stop failed')))
    ctl.register(teardown=lambda purge: stopped.append(('run-c', purge)))
    ctl.on_event(GuardEvent('pause', 'pressure', 1.0))
    assert stopped == []
    with pytest.raises(RuntimeError, match='stop failed'):
        ctl.on_event(GuardEvent('abort', 'pause handler failed: x', 2.0))
    assert stopped == [('run-a', False), ('run-c', False)], 'one failing teardown does not skip the others'


def test_gate_purge_abort_asks_each_teardown_to_purge():
    from hti.guard import GuardEvent
    ctl = pytest_hostgate.GateControl()
    stopped = []
    ctl.register(teardown=lambda purge: stopped.append(purge))
    ctl.on_event(GuardEvent('abort', 'disk', 2.0, purge=True))
    assert stopped == [True]


def test_gate_register_rechecks_after_an_abort_lands_mid_register():
    """PR 54 review F5: an abort between the check and the append does not leave a live registration."""
    from hti.guard import GuardEvent
    ctl = pytest_hostgate.GateControl()
    real = ctl.run

    class Racy:
        fired = False

        def __getattr__(self, name):
            return getattr(real, name)

        @property
        def paused(self):
            if not Racy.fired:      # the guard thread aborts right after register's first check
                Racy.fired = True
                ctl.on_event(GuardEvent('abort', 'second strike', 1.0))
                return False
            return real.paused

        @property
        def aborted(self):
            return real.aborted
    ctl.run = Racy()
    stops = []
    load = type('L', (), {'stop': lambda s: stops.append(1)})()
    with pytest.raises(pytest_hostgate.GateClosed):
        ctl.register(loadgen=load)
    assert load not in ctl._loads.items


def test_gate_check_refuses_while_paused():
    from hti.guard import GuardEvent
    ctl = pytest_hostgate.GateControl()
    ctl.check()
    ctl.on_event(GuardEvent('pause', 'pressure', 1.0))
    with pytest.raises(pytest_hostgate.GateClosed):
        ctl.check()
