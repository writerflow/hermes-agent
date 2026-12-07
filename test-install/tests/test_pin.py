"""The host binding to the pin (v0.23.6): test-install config, containers and gateway clients.

All L1: a fake Docker runner stands in for the daemon and the gateway. Whether each binding
reaches the pin's real paths is checked by the host tests (deferred behind the host gate).
"""
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from hti import config as hti_config
from hti import pin
from hti.docker import DockerCLI
from hti.drivers import HitCounter

from helpers import FakeRunner, Result, write_config

KEY = 'k' * 43


def _cfg(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    return hti_config.load(write_config(tmp_path, root, live_roots=[str(tmp_path / 'x')]))


# ---------- test-install home ----------

def test_test_config_points_every_profile_at_the_fake_model(tmp_path):
    from hti.profiles import Seeded
    seeded = Seeded(configs={'root': {'agent': {'max_turns': 20}}, 'adrian': {}, 'theo': {}})
    data = tmp_path / 'data'
    data.mkdir()
    pin.prepare_home(data, seeded, KEY)
    for cfg_path in (data / 'config.yaml', data / 'profiles' / 'adrian' / 'config.yaml',
                     data / 'profiles' / 'theo' / 'config.yaml'):
        doc = yaml.safe_load(cfg_path.read_text())
        assert doc['model'] == {'provider': 'custom', 'base_url': 'http://fake-model:8000/v1',
                                'default': 'hti-text', 'context_length': 128000}
        assert doc['gateway']['multiplex_profiles'] is True
    assert yaml.safe_load((data / 'config.yaml').read_text())['agent']['max_turns'] == 20


def test_env_files_hold_the_run_key_with_mode_600(tmp_path):
    from hti.profiles import Seeded
    data = tmp_path / 'data'
    data.mkdir()
    pin.prepare_home(data, Seeded(configs={'root': {}, 'adrian': {}}), KEY)
    for env in (data / '.env', data / 'profiles' / 'adrian' / '.env'):
        text = env.read_text()
        assert f'API_SERVER_KEY={KEY}\n' in text and 'API_SERVER_ENABLED=true\n' in text
        assert 'API_SERVER_HOST=0.0.0.0\n' in text and 'OPENAI_API_KEY=sk-fake-hti\n' in text
        assert stat.S_IMODE(env.stat().st_mode) == 0o600


def test_new_api_key_is_random_and_long():
    a, b = pin.new_api_key(), pin.new_api_key()
    assert a != b and len(a) >= 40


# ---------- containers ----------

def test_driver_container_is_read_only_internal_and_unprivileged(tmp_path):
    argv = pin.driver_run_argv(_cfg(tmp_path), 'R', 'hti-pin:v0.23.6')
    assert argv[:3] == ['-d', '--name', 'hti-driver-R']
    assert '--read-only' in argv and argv[argv.index('--network') + 1] == 'hti-R'
    assert argv[argv.index('--user') + 1] == '65534:65534'
    assert '--mount' not in argv and '-v' not in argv and '--publish' not in argv
    assert 'hti.container=driver' in argv and 'hti.run=R' in argv
    assert argv[-3:] == ['hti-pin:v0.23.6', 'sleep', 'infinity']
    # PR 54 review F7
    assert argv[argv.index('--cap-drop') + 1] == 'ALL'
    assert argv[argv.index('--security-opt') + 1] == 'no-new-privileges'


def test_docker_exec_passes_env_flags():
    runner = FakeRunner()
    DockerCLI(runner).exec('c', ['true'], user='hermes', env={'HERMES_HOME': '/opt/data/profiles/a'})
    assert runner.calls[0] == ['docker', 'exec', '-u', 'hermes', '-e', 'HERMES_HOME=/opt/data/profiles/a',
                               'c', 'true']


# ---------- HTTP through the driver container ----------

def test_http_call_sends_the_key_on_stdin_never_in_argv():
    seen = {}

    def answer(argv, input=None, timeout=None):
        seen['argv'], seen['input'] = argv, input
        return Result(0, json.dumps({'status': 200, 'body': {'ok': True}}))
    docker = DockerCLI(lambda argv, input=None, timeout=None: answer(argv, input, timeout))
    status, body = pin.http_call(docker, 'hti-driver-R', 'http://hti-gw-R:8642/health', key=KEY)
    assert (status, body) == (200, {'ok': True})
    assert KEY not in ' '.join(seen['argv'])
    assert json.loads(seen['input'])['key'] == KEY
    assert seen['argv'][:6] == ['docker', 'exec', '-i', 'hti-driver-R', 'python3', '-c']


def test_profile_urls_use_the_p_prefix_except_for_root():
    assert pin.gateway_url('R', 'root', '/health') == 'http://hti-gw-R:8642/health'
    assert pin.gateway_url('R', 'adrian', '/v1/chat/completions') == \
        'http://hti-gw-R:8642/p/adrian/v1/chat/completions'


def test_api_turn_counts_only_a_200_with_choices(monkeypatch):
    calls = []
    answers = iter([(200, {'choices': [{'message': {'content': 'ok'}}]}), (200, {'error': 'x'}), (500, {})])
    monkeypatch.setattr(pin, 'http_call', lambda docker, driver, url, key=None, body=None, timeout=60:
                        (calls.append((url, body)), next(answers))[1])
    turn = pin.ApiTurn(docker=None, run_id='R', key=lambda: KEY)
    assert [turn('adrian'), turn('root'), turn('theo')] == [True, False, False]
    assert calls[0][0] == 'http://hti-gw-R:8642/p/adrian/v1/chat/completions'
    assert calls[0][1]['model'] == 'hti-text' and calls[0][1]['messages'][-1]['role'] == 'user'
    assert calls[0][1]['messages'][-1]['content'] != calls[2][1]['messages'][-1]['content']


# ---------- clients inside the gateway container ----------

def test_hermes_argv_selects_the_profile():
    assert pin.hermes_argv('root', 'cron', 'list') == ['hermes', 'cron', 'list']
    assert pin.hermes_argv('adrian', 'cron', 'list') == ['hermes', '-p', 'adrian', 'cron', 'list']


def test_kanban_submit_creates_a_card_and_acknowledges_only_with_an_id():
    runner = FakeRunner([(['docker', 'exec', '-u', 'hermes', 'hti-gw-R', 'hermes', 'kanban', '--board', 'hti-R',
                           'create'], Result(0, json.dumps({'id': 't_1', 'status': 'running'})))])
    sub = pin.KanbanSubmitter(DockerCLI(runner), 'R')
    assert sub('adrian') is True
    argv = runner.calls[-1]
    assert argv[argv.index('--assignee') + 1] == 'adrian'
    assert argv[argv.index('--model') + 1] == 'hti-card'
    key = argv[argv.index('--idempotency-key') + 1]
    title = argv[argv.index('create') + 1]
    assert key.startswith('hti-R-') and title == f'hti-card {key}' and '--json' in argv
    assert sub.cards == {'t_1': {'card': key, 'profile': 'adrian', 'closed': False}}
    bad = pin.KanbanSubmitter(DockerCLI(FakeRunner([(['docker', 'exec'], Result(0, 'Created t_2'))])), 'R')
    assert bad('adrian') is False


def test_kanban_snapshots_from_show_json_and_the_worker_log():
    show = {'task': {'id': 't_1', 'status': 'done'}, 'runs': [
        {'id': 1, 'profile': 'adrian', 'status': 'failed', 'outcome': 'gave_up', 'error': None,
         'started_at': 100, 'ended_at': 200},
        {'id': 2, 'profile': 'adrian', 'status': 'done', 'outcome': 'completed', 'error': None,
         'started_at': 210, 'ended_at': 260}]}
    runner = FakeRunner([
        (['docker', 'exec', '-u', 'hermes', 'hti-gw-R', 'hermes', 'kanban', '--board', 'hti-R', 'show'],
         Result(0, json.dumps(show))),
        (['docker', 'exec', '-u', 'hermes', 'hti-gw-R', 'hermes', 'kanban', '--board', 'hti-R', 'log'],
         Result(0, 'start\nKanban owner silent for 30s: gave up\n'))])
    sub = pin.KanbanSubmitter(DockerCLI(runner), 'R')
    sub.cards = {'t_1': {'card': 'hti-R-1', 'profile': 'adrian', 'closed': False}}
    snaps = sub.snapshots()
    assert [s['run_key'] for s in snaps] == ['t_1:1', 't_1:2']
    assert snaps[0]['card'] == 'hti-R-1' and snaps[0]['log'][-1] == 'Kanban owner silent for 30s: gave up'
    assert snaps[1]['log'] == [], 'a completed run needs no worker log'
    assert sub.cards['t_1']['closed'] is True, 'a done task with every run ended is not read again'
    assert sub.in_flight() == []


def test_kanban_in_flight_lists_running_runs_by_profile():
    show = {'task': {'id': 't_1', 'status': 'running'}, 'runs': [
        {'id': 1, 'profile': 'adrian', 'status': 'running', 'outcome': None, 'started_at': 100, 'ended_at': None}]}
    runner = FakeRunner([(['docker', 'exec'], Result(0, json.dumps(show)))])
    sub = pin.KanbanSubmitter(DockerCLI(runner), 'R')
    sub.cards = {'t_1': {'card': 'c', 'profile': 'adrian', 'closed': False}}
    sub.snapshots()
    assert sub.in_flight() == [('t_1:1', 'adrian')]


def test_cron_submit_argv_and_deliveries_counted_from_output_files(tmp_path):
    runner = FakeRunner()
    cron = pin.CronDriver(DockerCLI(runner), 'R', data_dir=tmp_path)
    assert cron('adrian') is True
    argv = runner.calls[-1]
    assert argv[:9] == ['docker', 'exec', '-u', 'hermes', 'hti-gw-R', 'hermes', '-p', 'adrian', 'cron']
    assert argv[9:11] == ['create', 'every 1m'] and argv[argv.index('--deliver') + 1] == 'local'
    assert argv[argv.index('--repeat') + 1] == '1'
    out = tmp_path / 'profiles' / 'adrian' / 'cron' / 'output' / 'job1'
    out.mkdir(parents=True)
    (out / 'a.md').write_text('x')
    (out / 'b.md').write_text('y')
    assert cron.deliveries() == {'adrian': 2}


def test_ws_rpc_runs_the_pin_client_inside_the_gateway_as_hermes_with_the_profile_home():
    runner = FakeRunner([(['docker', 'exec'], Result(0, json.dumps({'ok': True, 'result': {'sessions': []}})))])
    rpc = pin.WsRpc(DockerCLI(runner), 'R', 'session.list')
    assert rpc('adrian') is True
    argv = runner.calls[-1]
    assert argv[:7] == ['docker', 'exec', '-i', '-u', 'hermes', '-e', 'HERMES_HOME=/opt/data/profiles/adrian']
    assert argv[7:10] == ['hti-gw-R', '/opt/hermes/.venv/bin/python', '-']
    assert rpc.last_request == {'method': 'session.list', 'params': {}}
    root = pin.WsRpc(DockerCLI(FakeRunner([(['docker', 'exec'], Result(0, json.dumps({'ok': False})))])),
                     'R', 'session.list')
    assert root('root') is False


def test_ws_client_script_uses_the_pin_client_inside_outside_restart_wait():
    assert 'outside_restart_wait' in pin.WS_SCRIPT and 'connect_gateway' in pin.WS_SCRIPT


# ---------- checks ----------

def _proc(cmd, fds=None):
    return {'cmdline': cmd, 'fds': fds or {}}


def test_profiles_on_one_gateway_counts_answers_and_gateway_processes():
    snap = {1: _proc(['/init']), 2: _proc(['s6-supervise', 'profile-gateways']),
            3: _proc(['/opt/hermes/.venv/bin/python', '-m', 'hermes_cli.main', 'gateway', 'run']),
            4: _proc(['python', '-m', 'agent.managed_worker'])}
    codes = {f'p{i}': 200 for i in range(14)} | {'root': 200}
    res = pin.profiles_on_one_gateway(codes, snap)
    assert res == {'profiles': 15, 'answering': 15, 'gateway_processes': 1, 'gateway_pids': [3],
                   'not_answering': {}, 'ok': True}
    codes['p3'] = 404
    snap[5] = _proc(['hermes', 'gateway', 'run', '--profile', 'p3'])
    bad = pin.profiles_on_one_gateway(codes, snap)
    assert bad['ok'] is False and bad['gateway_processes'] == 2 and bad['not_answering'] == {'p3': 404}


def test_owner_of_turn_in_flight_waits_for_a_managed_worker(monkeypatch):
    snaps = iter([{1: _proc(['x'])},
                  {7: _proc(['python', '-m', 'gateway.run'], {'5': 'pipe:[9]'}),
                   8: _proc(['python', '-m', 'agent.managed_worker'], {'0': 'pipe:[9]'})}])
    monkeypatch.setattr(pin.owner, 'snapshot_container', lambda docker, cid: next(snaps))
    started = []
    run = pin.PinRun.__new__(pin.PinRun)
    run.docker, run.container, run.run_id = None, 'hti-gw-R', 'R'
    run.start_slow_turn = lambda profile='root': started.append(profile)
    assert run.owner_of_turn_in_flight(poll_s=0, timeout_s=5, sleep=lambda s: None) == 7
    assert started == ['root']


def test_pin_run_registers_its_teardown_with_the_gate_and_purges_on_exit(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    events = []
    gate = SimpleNamespace(config=cfg, pin_image='hti-pin:v0.23.6', run_id=lambda n: f'host-1-{n}',
                           check=lambda: events.append(('check',)),
                           register=lambda **kw: events.append(('register', sorted(kw))),
                           unregister=lambda **kw: events.append(('unregister', sorted(kw))))

    def fake_launch(cfg_, run_id, image, docker=None, control=False, extra_env=None, prepare=None):
        data = Path(cfg_.root) / run_id / 'data'
        data.mkdir(parents=True)
        prepare(data)
        events.append(('launch', run_id, image, control, dict(extra_env or {})))
        return SimpleNamespace(container_id='cid', run_id=run_id)

    monkeypatch.setattr(pin.launcher, 'launch', fake_launch)
    monkeypatch.setattr(pin.launcher, 'stop', lambda cfg_, run_id, docker=None, purge=False, purge_images=False:
                        events.append(('stop', run_id, purge)))
    monkeypatch.setattr(pin, 'start_sidecars', lambda run: events.append(('sidecars', run.run_id)))
    from hti.profiles import Seeded
    with pin.PinRun(gate, 'x', docker=DockerCLI(FakeRunner()), seeded=Seeded(configs={'root': {}})) as run:
        assert (Path(cfg.root) / 'host-1-x' / 'data' / '.env').exists()
        assert KEY not in json.dumps(events)
    kinds = [e[0] for e in events]
    assert kinds == ['check', 'launch', 'register', 'sidecars', 'unregister', 'stop']
    assert events[-1] == ('stop', 'host-1-x', True)
    assert events[2] == ('register', ['teardown'])


def test_pin_run_checks_the_gate_before_it_launches(tmp_path, monkeypatch):
    """PR 54 review F5: a paused or aborted gate refuses before any container starts."""
    from hti.pytest_hostgate import GateClosed
    cfg = _cfg(tmp_path)
    launched = []

    def closed():
        raise GateClosed('paused')
    gate = SimpleNamespace(config=cfg, pin_image='img', run_id=lambda n: f'h-{n}', check=closed,
                           register=lambda **k: None, unregister=lambda **k: None)
    monkeypatch.setattr(pin.launcher, 'launch', lambda *a, **k: launched.append(1))
    from hti.profiles import Seeded
    with pytest.raises(GateClosed):
        pin.PinRun(gate, 'z', docker=DockerCLI(FakeRunner()), seeded=Seeded(configs={'root': {}})).__enter__()
    assert launched == []


def test_pin_run_teardown_purges_when_the_gate_asks(tmp_path, monkeypatch):
    """PR 54 review F3: the registered teardown runs `hti stop --purge` on a purge abort."""
    run = pin.PinRun.__new__(pin.PinRun)
    run.cfg, run.run_id, run.docker = _cfg(tmp_path), 'R', None
    seen = []
    monkeypatch.setattr(pin.launcher, 'stop', lambda cfg_, run_id, docker=None, purge=False: seen.append(purge))
    run._teardown(purge=True)
    run._teardown(purge=False)
    assert seen == [True, False]


def test_pin_run_never_puts_the_api_key_in_launch_env(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    seen = {}

    def fake_launch(cfg_, run_id, image, docker=None, control=False, extra_env=None, prepare=None):
        seen['env'] = dict(extra_env or {})
        data = Path(cfg_.root) / run_id / 'data'
        data.mkdir(parents=True)
        prepare(data)
        return SimpleNamespace(container_id='cid', run_id=run_id)
    monkeypatch.setattr(pin.launcher, 'launch', fake_launch)
    monkeypatch.setattr(pin.launcher, 'stop', lambda *a, **k: None)
    monkeypatch.setattr(pin, 'start_sidecars', lambda run: None)
    gate = SimpleNamespace(config=cfg, pin_image='img', run_id=lambda n: f'h-{n}', register=lambda **k: None,
                           unregister=lambda **k: None, check=lambda: None)
    from hti.profiles import Seeded
    with pin.PinRun(gate, 'y', docker=DockerCLI(FakeRunner()), extra_env={'HTI_U1_DELAY_S': '10.0'},
                    seeded=Seeded(configs={'root': {}})) as run:
        assert run.api_key not in json.dumps(seen['env'])
    assert seen['env'] == {'HTI_U1_DELAY_S': '10.0'}


def test_gate_guard_forwards_gate_events_to_the_window_and_registers_teardown():
    from hti import pytest_hostgate
    from hti.guard import GuardEvent
    ctl = pytest_hostgate.GateControl()
    gate = SimpleNamespace(control=ctl, register=ctl.register, unregister=ctl.unregister,
                           guard=SimpleNamespace(pause_reason=lambda: None))
    got, torn = [], []
    shim = pin.GateGuard(gate, on_event=got.append, teardown=lambda purge: torn.append(purge))
    shim.start()
    ctl.on_event(GuardEvent('pause', 'pressure', 1.0))
    ctl.on_event(GuardEvent('abort', 'second strike', 2.0))
    assert [e.kind for e in got] == ['pause', 'abort'] and torn == [False]
    shim.stop()
    assert ctl._listeners == [] and ctl._teardowns.items == []


def test_kanban_snapshots_survive_a_driver_thread_creating_cards():
    """PR 54 review R2-1: the Kanban driver thread adds cards while the loop thread reads snapshots."""
    import threading
    show = {'task': {'id': 't', 'status': 'running'},
            'runs': [{'id': 1, 'profile': 'a', 'status': 'running', 'outcome': None, 'started_at': 1,
                      'ended_at': None}]}
    made = {'n': 0}
    sub = None

    class Docker:
        def exec(self, container, argv, **kw):
            if 'create' in argv and 'boards' not in argv:
                made['n'] += 1
                return SimpleNamespace(returncode=0, stdout=json.dumps({'id': f't_new{made["n"]}'}))
            if 'show' in argv:
                t = threading.Thread(target=sub, args=('b',))   # the driver thread creates a card now
                t.start()
                t.join(2)
                return SimpleNamespace(returncode=0, stdout=json.dumps(show))
            return SimpleNamespace(returncode=0, stdout='')
    sub = pin.KanbanSubmitter(Docker(), 'R')
    sub.cards = {'t_1': {'card': 'c1', 'profile': 'a', 'closed': False}}
    snaps = sub.snapshots()
    assert [s['task_id'] for s in snaps] == ['t_1']
    assert made['n'] == 1 and 't_new1' in sub.cards
    assert sub.in_flight() == [('t_1:1', 'a')]


# ---------- WRI-2753: owner admission of each Kanban run ----------

def test_kanban_snapshots_carry_the_owner_admission_of_each_run():
    """Each snapshot carries its run's last `owner_admitted` event (pin hermes_cli/kanban.py show --json)."""
    req = 'kanban:["hti-R","t1",2]'
    show = {'task': {'id': 't1', 'status': 'running'}, 'runs': [
        {'id': 1, 'profile': 'a', 'status': 'failed', 'outcome': 'completed', 'error': None,
         'started_at': 100, 'ended_at': 200},
        {'id': 2, 'profile': 'a', 'status': 'running', 'outcome': None, 'error': None,
         'started_at': 210, 'ended_at': None}],
        'events': [
            {'kind': 'claimed', 'payload': {}, 'created_at': 205, 'run_id': 2},
            {'kind': 'owner_admitted', 'payload': {'db': '/opt/data/old.db', 'session_id': 's0',
                                                   'request_id': 'x'}, 'created_at': 206, 'run_id': 2},
            {'kind': 'owner_admitted', 'payload': json.dumps({'db': '/opt/data/state.db', 'session_id': 's2',
                                                              'request_id': req, 'pid': 9}),
             'created_at': 207, 'run_id': 2}]}
    runner = FakeRunner([(['docker', 'exec'], Result(0, json.dumps(show)))])
    sub = pin.KanbanSubmitter(DockerCLI(runner), 'R')
    sub.cards = {'t1': {'card': 'c', 'profile': 'a', 'closed': False}}
    snaps = {s['run_key']: s for s in sub.snapshots()}
    assert snaps['t1:1']['owner_admitted'] is None
    assert snaps['t1:2']['owner_admitted'] == {'db': '/opt/data/state.db', 'session_id': 's2', 'request_id': req}


def test_kanban_submitter_inserts_cards_under_the_lock():
    """PR 54 advisory AR3-1: the driver thread inserts a card only while it holds the submitter's lock."""
    runner = FakeRunner([(['docker', 'exec', '-u', 'hermes', 'hti-gw-R', 'hermes', 'kanban', '--board', 'hti-R',
                           'create'], Result(0, json.dumps({'id': 't_1'})))])
    sub = pin.KanbanSubmitter(DockerCLI(runner), 'R')

    class Guarded(dict):
        def __setitem__(self, key, value):
            assert sub._lock.locked(), 'card inserted without the lock'
            super().__setitem__(key, value)
    sub.cards = Guarded()
    assert sub('a') is True and 't_1' in sub.cards
