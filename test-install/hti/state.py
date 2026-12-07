"""Read-only reader of a profile's owner state inside the test gateway container (WRI-2753).

`StateReader.read` runs `STATE_SCRIPT` with the image's Python, as the image's user, inside
the test gateway container (`docker exec -i -u hermes hti-gw-<run> <venv python> -`). The
script and its JSON request go on stdin; nothing from the request is put in the argv.

The script opens the SQLite file with `mode=ro`, runs three fixed parameterised SELECTs
(epoch, admissions, worker executions) and prints one JSON object. It holds no write
statement. `mode=ro` does not stop SQLite from reading the WAL index of a database the
gateway is writing. It refuses a path whose real path is not under `/opt/data/` (the test
install's data mount), and it does not select `payload_json`, so no prompt text reaches the
record: `payload_like` is matched inside SQLite.

Where a profile's database lives at the pin (v0.23.6): `persistence_assembly._state_db`
returns `<profile home>/state.db`, so `/opt/data/state.db` for root and
`/opt/data/profiles/<name>/state.db` for a named profile (`state_db`). A Kanban run's
`owner_admitted` event names its database itself.
"""
from __future__ import annotations

import json

GW_USER = 'hermes'
VENV_PY = '/opt/hermes/.venv/bin/python'
READ_TIMEOUT_S = 30

STATE_SCRIPT = r'''
import json, os, sqlite3
from pathlib import Path
DATA_ROOT = '/opt/data/'
ADM_COLS = ('admission_id', 'request_id', 'principal_id', 'target_session_id', 'status', 'outcome',
            'owner_epoch', 'generation')
WORKER_COLS = ('execution_id', 'session_id', 'kind', 'owner_epoch', 'status')


def _marks(n):
    return ','.join('?' * n)


def read(req):
    out = {'epoch': None, 'admissions': [], 'workers': [], 'error': None}
    db = req.get('db') or ''
    real = os.path.realpath(db)
    if not db or not real.startswith(DATA_ROOT):
        out['error'] = 'path_refused'
        return out
    if not os.path.isfile(real):
        out['error'] = 'no_database'
        return out
    conn = sqlite3.connect(Path(real).as_uri() + '?mode=ro', uri=True, timeout=10)
    try:
        row = conn.execute('SELECT epoch FROM runtime_epoch WHERE singleton = 1').fetchone()
        out['epoch'] = row[0] if row else None
        sessions = [s for s in (req.get('session_ids') or []) if s]
        where, args = [], []
        if req.get('request_id') is not None:
            where.append('request_id = ?')
            args.append(req['request_id'])
        if sessions:
            where.append('target_session_id IN (' + _marks(len(sessions)) + ')')
            args += sessions
        if where:
            sql = 'SELECT ' + ', '.join(ADM_COLS) + ' FROM session_admissions WHERE (' + ' OR '.join(where) + ')'
            if req.get('payload_like') is not None:
                sql += ' AND payload_json LIKE ?'
                args.append(req['payload_like'])
            if req.get('principal_id') is not None:
                sql += ' AND principal_id = ?'
                args.append(req['principal_id'])
            sql += ' ORDER BY seq'
            out['admissions'] = [dict(zip(ADM_COLS, r)) for r in conn.execute(sql, args)]
        execs = ['admission-worker:' + a['admission_id'] for a in out['admissions']]
        if sessions or execs:
            where, args = [], []
            if sessions:
                where.append('session_id IN (' + _marks(len(sessions)) + ')')
                args += sessions
            if execs:
                where.append('execution_id IN (' + _marks(len(execs)) + ')')
                args += execs
            sql = ('SELECT ' + ', '.join(WORKER_COLS) + ' FROM worker_executions WHERE ' + ' OR '.join(where)
                   + ' ORDER BY execution_id')
            out['workers'] = [dict(zip(WORKER_COLS, r)) for r in conn.execute(sql, args)]
    finally:
        conn.close()
    return out


def main(raw):
    try:
        out = read(json.loads(raw))
    except Exception as e:
        out = {'epoch': None, 'admissions': [], 'workers': [], 'error': (type(e).__name__ + ': ' + str(e))[:300]}
    print(json.dumps(out))
'''


def script_text(request: dict, script: str = STATE_SCRIPT) -> str:
    """The script plus its call with `request`, as one program for `python -` on stdin."""
    return script + f'\nmain({json.dumps(json.dumps(request))})\n'


def state_db(profile) -> str:
    """The pin's state database of a profile inside the container (see the module docstring)."""
    return '/opt/data/state.db' if profile == 'root' else f'/opt/data/profiles/{profile}/state.db'


def _error(msg) -> dict:
    return {'epoch': None, 'admissions': [], 'workers': [], 'error': msg}


class StateReader:
    def __init__(self, docker, run_id, timeout_s=READ_TIMEOUT_S):
        self.docker, self.run_id, self.timeout_s = docker, run_id, timeout_s

    def read(self, db, *, request_id=None, session_ids=(), payload_like=None, principal_id=None) -> dict:
        """{epoch, admissions, workers, error}. A failed or timed-out read returns `error` set and no rows."""
        req = {'db': db, 'request_id': request_id, 'session_ids': list(session_ids), 'payload_like': payload_like,
               'principal_id': principal_id}
        try:
            res = self.docker.exec(f'hti-gw-{self.run_id}', [VENV_PY, '-'], user=GW_USER, input=script_text(req),
                                   check=False, timeout=self.timeout_s)
        except Exception as exc:  # a timeout or a docker failure is an unobserved read, never a guess
            return _error(f'{type(exc).__name__}: {exc}'[:300])
        try:
            out = json.loads(res.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError, AttributeError):
            return _error(f'state exec exited {getattr(res, "returncode", "?")}: '
                          f'{(getattr(res, "stderr", "") or "").strip()[:200]}')
        if not isinstance(out, dict):
            return _error('state exec printed no object')
        return {'epoch': out.get('epoch'), 'admissions': list(out.get('admissions') or []),
                'workers': list(out.get('workers') or []), 'error': out.get('error')}

    __call__ = read
