"""Host binding to the pin (v0.23.6): the test install's home, its side containers and the
clients that drive the gateway's paths.

What a `PinRun` sets up, all under the run root and on the run's internal network:
- the gateway container (`launcher.launch`), whose `/opt/data` gets, before it starts,
  seeded profile configs (allowlisted keys only) with the test overlay that points every
  profile at the fake model, and a `.env` per profile holding the run's random API key.
  The key is written there (mode 600, inside the 700 run folder) and passed on the stdin
  of the calls that use it; this module does not put it in an argv, the launch env or the record;
- the fake model server (`fake-model` on the network) and a driver container
  (`hti-driver-<run>`: read-only, user nobody, no mounts) that makes the HTTP calls.

Clients (each is `client(profile) -> bool`, true only for an acknowledged operation):
- `ApiTurn`: an API-server turn, `POST /v1/chat/completions` (`/p/<profile>/…` for a named profile);
- `KanbanSubmitter`: `hermes kanban create` on the run's own board, assigned to the profile;
  the gateway's dispatcher then starts a Kanban worker for it;
- `CronDriver`: `hermes -p <profile> cron create "every 1m" … --repeat 1 --deliver local`;
- `WsRpc`: one RPC over the gateway WebSocket through the pin's own `connect_gateway`, run
  inside the gateway container as the image's user. The `websocket` site uses `session.list`.
  The `hosted_rpc` site uses `session.create`. Whether that reaches the hosted-RPC create path
  the u1 control patch delays (`gateway/session_hosted_rpc.py`) is not known from reading:
  `test_u1_positive_control_fires` (host) decides it.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path

from . import launcher, owner, profiles

LIVE_ROOT = Path('/home/macpro/.hermes')     # read only, by profiles.seed (allowlisted config.yaml keys)
API_PORT = 8642
GW_USER = 'hermes'
VENV_PY = '/opt/hermes/.venv/bin/python'
FAKE_MODEL_URL = 'http://fake-model:8000/v1'
SIDE_EFFECTS = 'hti-side-effects.log'
FAKE_MODEL_DIR = Path(__file__).resolve().parent.parent / 'fake_model'


def new_api_key() -> str:
    return secrets.token_urlsafe(32)


def test_overlay(model='hti-text', base_url=FAKE_MODEL_URL) -> dict:
    """config.yaml keys the test install adds to every seeded profile (shape from the pin's chaos tests)."""
    return {
        'model': {'provider': 'custom', 'base_url': base_url, 'default': model, 'context_length': 128000},
        'agent': {'api_max_retries': 1, 'auto_recovery_cycles': 0},
        'compression': {'enabled': False},
        'memory': {'memory_enabled': False},
        'gateway': {'multiplex_profiles': True},
        'terminal': {'backend': 'local'},
    }


test_overlay.__test__ = False   # not a pytest test


def _env_text(api_key) -> str:
    return ''.join(f'{k}={v}\n' for k, v in (
        ('API_SERVER_ENABLED', 'true'), ('API_SERVER_KEY', api_key), ('API_SERVER_HOST', '0.0.0.0'),
        ('API_SERVER_PORT', str(API_PORT)), ('OPENAI_API_KEY', 'sk-fake-hti')))


def _write_private(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as fh:
        fh.write(text)
    os.chmod(path, 0o600)


def prepare_home(data: Path, seeded, api_key, model='hti-text'):
    """Write the test install's own configs and .env files under the run's data folder."""
    data = Path(data)
    profiles.write(seeded, data, overlay=test_overlay(model))
    for name in seeded.configs:
        home = data if name == 'root' else data / 'profiles' / name
        _write_private(home / '.env', _env_text(api_key))
    (data / 'hti-work').mkdir(exist_ok=True)


def profile_names(seeded) -> list[str]:
    return ['root'] + sorted(n for n in seeded.configs if n != 'root')


def gw_name(run_id) -> str:
    return f'hti-gw-{run_id}'


def driver_name(run_id) -> str:
    return f'hti-driver-{run_id}'


def gateway_url(run_id, profile, path) -> str:
    prefix = '' if profile == 'root' else f'/p/{profile}'
    return f'http://{gw_name(run_id)}:{API_PORT}{prefix}{path}'


def driver_run_argv(cfg, run_id, image):
    return ['-d', '--name', driver_name(run_id),
            '--label', f'hti.run={run_id}', '--label', 'hti.container=driver',
            '--read-only', '--tmpfs', '/tmp', '--network', f'hti-{run_id}',
            '--user', '65534:65534', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
            '--memory', '256m', '--cpus', '0.5',
            '--entrypoint', '', image, 'sleep', 'infinity']


# ---------- HTTP through the driver container ----------

HTTP_SCRIPT = r'''
import json, sys, urllib.request, urllib.error
req = json.loads(sys.stdin.read())
headers = {"Content-Type": "application/json"}
if req.get("key"):
    headers["Authorization"] = "Bearer " + req["key"]
data = json.dumps(req["body"]).encode() if req.get("body") is not None else None
r = urllib.request.Request(req["url"], data=data, headers=headers, method="POST" if data else "GET")
try:
    with urllib.request.urlopen(r, timeout=req.get("timeout", 60)) as resp:
        status, raw = resp.status, resp.read()
except urllib.error.HTTPError as e:
    status, raw = e.code, e.read()
except Exception as e:
    print(json.dumps({"status": 0, "body": {"error": type(e).__name__ + ": " + str(e)[:300]}}))
    sys.exit(0)
try:
    body = json.loads(raw or b"{}")
except ValueError:
    body = {"text": raw[:300].decode("utf-8", "replace")}
print(json.dumps({"status": status, "body": body}))
'''


def http_call(docker, driver, url, key=None, body=None, timeout=60):
    """(status, JSON body) of one HTTP call made from the driver container; the key goes on stdin."""
    req = json.dumps({'url': url, 'key': key, 'body': body, 'timeout': timeout})
    res = docker.exec(driver, ['python3', '-c', HTTP_SCRIPT], input=req, check=False, timeout=timeout + 30)
    try:
        out = json.loads(res.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return 0, {'error': f'driver exec exited {res.returncode}: {res.stderr.strip()[:300]}'}
    return int(out.get('status') or 0), out.get('body') or {}


class Health:
    def __init__(self, docker, run_id, key):
        self.docker, self.run_id, self.key = docker, run_id, key

    def __call__(self, profile='root') -> int:
        status, _ = http_call(self.docker, driver_name(self.run_id), gateway_url(self.run_id, profile, '/health'),
                              key=self.key(), timeout=10)
        return status


class ApiTurn:
    def __init__(self, docker, run_id, key, model='hti-text', timeout=120):
        self.docker, self.run_id, self.key, self.model, self.timeout = docker, run_id, key, model, timeout
        self.n = 0

    def __call__(self, profile) -> bool:
        self.n += 1
        body = {'model': self.model, 'messages': [
            {'role': 'user', 'content': f'hti turn {self.run_id}-{self.n} for {profile}'}]}
        status, out = http_call(self.docker, driver_name(self.run_id),
                                gateway_url(self.run_id, profile, '/v1/chat/completions'),
                                key=self.key(), body=body, timeout=self.timeout)
        return status == 200 and bool(out.get('choices'))


# ---------- clients inside the gateway container ----------

def hermes_argv(profile, *args) -> list[str]:
    return ['hermes', *([] if profile == 'root' else ['-p', profile]), *args]


def board_slug(run_id) -> str:
    return 'hti-' + re.sub(r'[^A-Za-z0-9-]', '-', run_id)


def owner_admissions(events) -> dict:
    """run id -> {db, session_id, request_id} of that run's last `owner_admitted` event.

    The pin's `run_task` appends this event before it submits the card attempt's admission
    (`gateway/session_kanban.py`), so a run without one has no owner admission.
    """
    out = {}
    for ev in events:
        if ev.get('kind') != 'owner_admitted':
            continue
        payload = ev.get('payload')
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                continue
        if not isinstance(payload, dict):
            continue
        out[ev.get('run_id')] = {k: payload.get(k) for k in ('db', 'session_id', 'request_id')}
    return out


class KanbanSubmitter:
    """Creates one card per call on the run's own board and reads back the runs of its cards.

    `__call__` runs on the Kanban driver's thread and `snapshots` on the window loop, so
    this class reads and writes `cards` and `_running` under `_lock` (PR 54 review R2-1).
    The `hermes kanban` calls themselves run outside the lock.
    """

    def __init__(self, docker, run_id, model='hti-card'):
        self.docker, self.run_id, self.model = docker, run_id, model
        self.board = board_slug(run_id)
        self.cards: dict[str, dict] = {}
        self.n = 0
        self._board_ready = False
        self._running: list[tuple[str, str]] = []
        self._lock = threading.Lock()

    def _hermes(self, *args, timeout=60):
        return self.docker.exec(gw_name(self.run_id), hermes_argv('root', *args), user=GW_USER, check=False,
                                timeout=timeout)

    def _kanban(self, *args, timeout=60):
        return self._hermes('kanban', '--board', self.board, *args, timeout=timeout)

    def ensure_board(self):
        if not self._board_ready:
            self._hermes('kanban', 'boards', 'create', self.board)   # an existing board is fine
            self._board_ready = True

    def __call__(self, profile) -> bool:
        self.ensure_board()
        self.n += 1
        card = f'{self.board}-{self.n}'
        res = self._kanban('create', f'hti-card {card}', '--body', f'Work the card. hti-card {card}',
                           '--assignee', profile, '--idempotency-key', card, '--model', self.model,
                           '--provider', 'custom', '--json')
        try:
            task_id = json.loads(res.stdout).get('id') if res.returncode == 0 else None
        except (ValueError, AttributeError):
            task_id = None
        if not task_id:
            return False
        with self._lock:
            self.cards[task_id] = {'card': card, 'profile': profile, 'closed': False}
        return True

    def snapshots(self) -> list[dict]:
        snaps, running = [], []
        with self._lock:
            open_cards = [(task_id, dict(info)) for task_id, info in self.cards.items() if not info['closed']]
        for task_id, info in open_cards:
            res = self._kanban('show', task_id, '--json')
            try:
                show = json.loads(res.stdout)
            except ValueError:
                continue
            runs = show.get('runs') or []
            admitted = owner_admissions(show.get('events') or [])
            log = None
            for r in runs:
                ended = r.get('ended_at')
                failed = ended is not None and r.get('outcome') != 'completed'
                if failed and log is None:
                    log = self._kanban('log', task_id, '--tail', '20000').stdout.splitlines()
                snap = {'run_key': f'{task_id}:{r.get("id")}', 'task_id': task_id, 'card': info['card'],
                        'profile': r.get('profile') or info['profile'], 'status': r.get('status'),
                        'outcome': r.get('outcome'), 'error': r.get('error'), 'started_at': r.get('started_at'),
                        'ended_at': ended, 'log': list(log or []) if failed else [],
                        'owner_admitted': admitted.get(r.get('id'))}
                snaps.append(snap)
                if ended is None:
                    running.append((snap['run_key'], snap['profile']))
            status = (show.get('task') or {}).get('status')
            if status in ('done', 'archived') and runs and all(r.get('ended_at') is not None for r in runs):
                with self._lock:
                    self.cards[task_id]['closed'] = True
        with self._lock:
            self._running = running
        return snaps

    def in_flight(self) -> list[tuple[str, str]]:
        """(run, profile) of every run still running at the last `snapshots` call."""
        with self._lock:
            return list(self._running)


class CronDriver:
    def __init__(self, docker, run_id, data_dir):
        self.docker, self.run_id, self.data = docker, run_id, Path(data_dir)
        self.n = 0

    def __call__(self, profile) -> bool:
        self.n += 1
        name = f'hti-{self.run_id}-cron-{self.n}'
        res = self.docker.exec(gw_name(self.run_id), hermes_argv(
            profile, 'cron', 'create', 'every 1m', f'hti cron {name}: answer ok', '--name', name,
            '--deliver', 'local', '--repeat', '1'), user=GW_USER, check=False, timeout=60)
        return res.returncode == 0

    def deliveries(self) -> dict:
        """Files under each profile's cron output folder (read on the host through the data mount)."""
        out = {}
        homes = [('root', self.data)]
        pdir = self.data / 'profiles'
        if pdir.is_dir():
            homes += [(d.name, d) for d in sorted(pdir.iterdir()) if d.is_dir()]
        for name, home in homes:
            outdir = home / 'cron' / 'output'
            if outdir.is_dir():
                n = sum(1 for p in outdir.rglob('*') if p.is_file())
                if n:
                    out[name] = n
        return out


WS_SCRIPT = r'''
import asyncio, json
from hermes_cli.gateway_client import connect_gateway, outside_restart_wait


async def _go(req):
    with outside_restart_wait():
        async with connect_gateway() as client:
            return await client.rpc(req["method"], **req["params"])


def main(raw):
    req = json.loads(raw)
    try:
        res = asyncio.run(asyncio.wait_for(_go(req), req.get("timeout", 60)))
        print(json.dumps({"ok": True, "result": res}, default=str))
    except Exception as e:
        print(json.dumps({"ok": False, "error": (type(e).__name__ + ": " + str(e))[:500]}))
'''


class WsRpc:
    """One gateway WebSocket RPC per call, through the pin's client, inside the gateway container.

    `connect_gateway` (pin) attaches to the running owner of the profile's home; if none is
    ready it may start one (pin behaviour). The 15-profile host check counts gateway processes.
    """

    def __init__(self, docker, run_id, method, params=None, timeout=60):
        self.docker, self.run_id, self.method, self.timeout = docker, run_id, method, timeout
        self.params = params or (lambda profile, n: {})
        self.n = 0
        self.last_request = None

    def __call__(self, profile) -> bool:
        self.n += 1
        req = {'method': self.method, 'params': self.params(profile, self.n), 'timeout': self.timeout}
        self.last_request = {'method': req['method'], 'params': req['params']}
        home = '/opt/data' if profile == 'root' else f'/opt/data/profiles/{profile}'
        script = WS_SCRIPT + f'\nmain({json.dumps(json.dumps(req))})\n'
        res = self.docker.exec(gw_name(self.run_id), [VENV_PY, '-'], user=GW_USER, input=script,
                               env={'HERMES_HOME': home}, check=False, timeout=self.timeout + 30)
        try:
            return bool(json.loads(res.stdout.strip().splitlines()[-1]).get('ok'))
        except (ValueError, IndexError, AttributeError):
            return False


def hosted_rpc_params(profile, n):
    return {'title': f'hti-hosted-{n}', 'source': 'gui', 'hidden': True}


# ---------- checks ----------

def _gateway_process(cmdline) -> bool:
    if owner.WORKER_MARK in ' '.join(cmdline) or owner._is_wrapper(cmdline):
        return False
    return ('gateway' in cmdline and 'run' in cmdline) or 'gateway.run' in cmdline


def profiles_on_one_gateway(codes: dict, snap: dict, expected=15) -> dict:
    """Every profile answers /health (or /p/<name>/health) and exactly one gateway process serves them."""
    pids = sorted(pid for pid, info in snap.items() if _gateway_process(info['cmdline']))
    bad = {p: c for p, c in codes.items() if c != 200}
    return {'profiles': len(codes), 'answering': len(codes) - len(bad), 'gateway_processes': len(pids),
            'gateway_pids': pids, 'not_answering': bad,
            'ok': len(codes) == expected and not bad and len(pids) == 1}


# ---------- a pin run for host tests and controls ----------

def start_sidecars(run):
    """The fake model server and the driver container, on the run's internal network."""
    rdir = Path(run.cfg.root) / run.run_id
    shutil.copytree(FAKE_MODEL_DIR, rdir / 'fake_model', ignore=shutil.ignore_patterns('__pycache__'))
    run.docker.run(launcher.fake_model_run_argv(run.cfg, run.run_id, run.image))
    run.docker.run(driver_run_argv(run.cfg, run.run_id, run.image))


class GateGuard:
    """WindowRun's guard during host tests: the session guard's events, through the host gate."""

    def __init__(self, gate, on_event, teardown):
        self.gate, self.on_event, self.teardown = gate, on_event, teardown

    def start(self):
        self.gate.register(listener=self.on_event, teardown=self.teardown)

    def stop(self):
        self.gate.unregister(listener=self.on_event, teardown=self.teardown)

    def pause_reason(self):
        return self.gate.guard.pause_reason()


def stacks_text(sample) -> str:
    """A py-spy-shaped dump of a parsed sample, so the record holds what `parse_dump` reads back."""
    lines = [f'Process {sample.pid}: owner', '']
    for th in sample.threads:
        lines.append(f'Thread {th.ident} ({th.state}): "{th.name}"')
        for f in th.frames:
            lines.append(f'    {f.function} ({f.file}{":" + str(f.line) if f.line is not None else ""})')
    return '\n'.join(lines) + '\n'


class StandaloneGate:
    """The gate side of a PinRun outside host tests (`hti window`): no session guard to register
    with; the window's own GuardSession and RunControl do the stopping."""

    def __init__(self, cfg, image, run_id):
        self.config, self.pin_image, self._run_id = cfg, image, run_id

    def run_id(self, name):
        return self._run_id

    def check(self):
        pass

    def register(self, **kw):
        pass

    def unregister(self, **kw):
        pass


class PinRun:
    """Context manager: a guarded launch of the pin (or a control) image with its side containers.

    On entry it checks the host gate before it launches anything, then registers its `hti stop`
    with the gate, so a guard abort stops it (`hti stop --purge` when the abort asks for a purge). On exit
    it copies the record to `<root>/evidence/<run-id>/` and runs `hti stop --purge`
    (`hti stop` without purge when `purge_on_exit` is false, as `hti window` uses it).
    """

    def __init__(self, gate, name, *, image=None, control=False, extra_env=None, docker=None, seeded=None,
                 live_root=LIVE_ROOT, model='hti-text', purge_on_exit=True):
        from .docker import DockerCLI
        self.gate, self.cfg = gate, gate.config
        self.name, self.control, self.extra_env = name, control, dict(extra_env or {})
        self.image = image or gate.pin_image
        self.docker = docker or DockerCLI()
        self.seeded, self.live_root, self.model = seeded, Path(live_root), model
        self.run_id = gate.run_id(name)
        self.api_key = None
        self.container = gw_name(self.run_id)
        self.profiles = []
        self.purge_on_exit = purge_on_exit

    @property
    def data(self) -> Path:
        return Path(self.cfg.root) / self.run_id / 'data'

    @property
    def record(self) -> Path:
        return Path(self.cfg.root) / self.run_id / 'record'

    def _teardown(self, purge=False):
        launcher.stop(self.cfg, self.run_id, docker=self.docker, purge=purge)

    def __enter__(self):
        self.gate.check()
        seeded = self.seeded if self.seeded is not None else profiles.seed(self.live_root)
        self.profiles = profile_names(seeded)
        self.api_key = new_api_key()
        key, model = self.api_key, self.model
        res = launcher.launch(self.cfg, self.run_id, self.image, docker=self.docker, control=self.control,
                              extra_env=self.extra_env, prepare=lambda data: prepare_home(data, seeded, key, model))
        self.container = res.container_id or self.container
        try:
            self.gate.register(teardown=self._teardown)
        except Exception:
            launcher.stop(self.cfg, self.run_id, docker=self.docker, purge=True)
            raise
        try:
            start_sidecars(self)
        except Exception:
            self.__exit__(None, None, None)
            raise
        self.health = Health(self.docker, self.run_id, lambda: self.api_key)
        return self

    def keep_evidence(self):
        if self.record.is_dir():
            dest = Path(self.cfg.root) / 'evidence' / self.run_id
            dest.parent.mkdir(exist_ok=True)
            shutil.copytree(self.record, dest, dirs_exist_ok=True)

    def __exit__(self, *exc):
        try:
            self.gate.unregister(teardown=self._teardown)
            self.keep_evidence()
        finally:
            launcher.stop(self.cfg, self.run_id, docker=self.docker, purge=self.purge_on_exit)
        return False

    # helpers used by host tests and controls
    def start_slow_turn(self, profile='root'):
        """Start a turn on `hti-slow` (the fake model waits 120 s) and leave it running on a thread."""
        body = {'model': 'hti-slow', 'messages': [{'role': 'user', 'content': f'hti slow turn {self.run_id}'}]}
        t = threading.Thread(target=http_call, args=(self.docker, driver_name(self.run_id),
                                                     gateway_url(self.run_id, profile, '/v1/chat/completions')),
                             kwargs={'key': self.api_key, 'body': body, 'timeout': 180}, daemon=True)
        t.start()
        return t

    def owner_pid(self) -> int:
        snap = owner.snapshot_container(self.docker, self.container)
        return owner.find_owner(snap, owner.managed_worker_pids(snap))

    def owner_of_turn_in_flight(self, poll_s=2.0, timeout_s=120.0, sleep=time.sleep) -> int:
        self.start_slow_turn('root')
        deadline = time.monotonic() + timeout_s
        while True:
            snap = owner.snapshot_container(self.docker, self.container)
            workers = owner.managed_worker_pids(snap)
            if workers:
                return owner.find_owner(snap, workers)
            if time.monotonic() >= deadline:
                raise owner.OwnerAmbiguous(f'no managed worker in flight after {timeout_s:.0f} s')
            sleep(poll_s)

    def stack_sampler(self):
        from . import stacks

        def take():
            s = stacks.sample(self.docker, self.container, self.cfg.stacks_image, self.owner_pid(), self.run_id)
            return stacks_text(s), s.start, s.end, s.nonblocking
        return take
