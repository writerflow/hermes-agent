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
    def __init__(self, cfg):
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

    def factory(cfg):
        made.append(FakeGuardSession(cfg))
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
