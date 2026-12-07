"""hti.state: the read-only reader of a profile's owner state (WRI-2753).

L1 runs the state script with this test's Python against a real SQLite file that has the pin's
column names (pin persistence/sqlite/_schema_ddl.py, v0.23.6). Whether the container path and the
gateway's WAL files allow the read on the pin is a host check (WRI-2753 Task H1).
"""
import json
import os
import sqlite3
import subprocess
import sys

from hti import state as hti_state
from hti.docker import DockerCLI

from helpers import FakeRunner, Result

DDL = """
CREATE TABLE sessions (id TEXT PRIMARY KEY);
CREATE TABLE runtime_epoch (singleton INTEGER PRIMARY KEY CHECK (singleton = 1), epoch INTEGER NOT NULL,
    instance_id TEXT NOT NULL);
CREATE TABLE session_admissions (seq INTEGER PRIMARY KEY AUTOINCREMENT, admission_id TEXT NOT NULL UNIQUE,
    request_id TEXT NOT NULL, principal_id TEXT NOT NULL, target_session_id TEXT NOT NULL, lineage_json TEXT NOT NULL,
    payload_json TEXT NOT NULL, payload_digest TEXT NOT NULL, intent TEXT NOT NULL, status TEXT NOT NULL,
    outcome TEXT, owner_epoch INTEGER, generation INTEGER);
CREATE TABLE worker_executions (execution_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, kind TEXT NOT NULL,
    owner_epoch INTEGER NOT NULL, generation INTEGER NOT NULL, status TEXT NOT NULL, adoption_digest TEXT NOT NULL,
    last_sequence INTEGER NOT NULL DEFAULT 0);
"""


def _db(tmp_path):
    db = tmp_path / 'data' / 'state.db'
    db.parent.mkdir()
    conn = sqlite3.connect(db)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.executescript(DDL)
    conn.execute("INSERT INTO runtime_epoch VALUES (1, 7, 'i')")
    rows = [('a1', 'kanban:["b","t",1]', 'kanban', 's1', '{"text": "card"}', 'terminal', 'interrupted', 6, 1),
            ('q1', 'api-1', 'api', 'hti-rec-R-1', '{"text": "hti-rec R-1 follower 1"}', 'queued', None, None, None),
            ('h1', 'api-0', 'api', 'hti-rec-R-1', '{"text": "hti-rec R-1 head"}', 'started', None, 7, 1),
            ('x1', 'other', 'api', 's9', '{"text": "x"}', 'queued', None, None, None)]
    for r in rows:
        conn.execute('INSERT INTO session_admissions (admission_id, request_id, principal_id, target_session_id, '
                     "lineage_json, payload_json, payload_digest, intent, status, outcome, owner_epoch, generation) "
                     "VALUES (?, ?, ?, ?, '[]', ?, 'd', 'queue', ?, ?, ?, ?)", r)
    for w in [('admission-worker:a1', 's1-lineage', 'kanban', 6, 1, 'unknown'),
              ('compute-1', 's1', 'compute', 7, 1, 'running'),
              ('compute-9', 's9', 'compute', 7, 1, 'running')]:
        conn.execute("INSERT INTO worker_executions VALUES (?, ?, ?, ?, ?, ?, 'd', 0)", w)
    conn.commit()
    return db, conn          # the writer stays open, as the running gateway's would


def _run(script, request):
    out = subprocess.run([sys.executable, '-'], input=hti_state.script_text(request, script=script),
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def _script_for(root):
    line = "DATA_ROOT = '/opt/data/'"
    assert line in hti_state.STATE_SCRIPT
    return hti_state.STATE_SCRIPT.replace(line, f'DATA_ROOT = {str(root) + os.sep!r}')


def _files(db):
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in db.parent.iterdir() if p.name == 'state.db'}


def test_state_script_reads_admissions_workers_and_epoch_read_only(tmp_path):
    db, writer = _db(tmp_path)
    before = _files(db)
    got = _run(_script_for(db.parent), {'db': str(db), 'request_id': 'kanban:["b","t",1]', 'session_ids': ['s1']})
    assert got['error'] is None and got['epoch'] == 7
    assert [a['admission_id'] for a in got['admissions']] == ['a1']
    assert got['admissions'][0] == {'admission_id': 'a1', 'request_id': 'kanban:["b","t",1]', 'principal_id': 'kanban',
                                    'target_session_id': 's1', 'status': 'terminal', 'outcome': 'interrupted',
                                    'owner_epoch': 6, 'generation': 1}
    assert 'payload_json' not in got['admissions'][0], 'prompt text never leaves the database'
    # the run's session workers, plus its admission worker found by execution id on another session
    assert sorted(w['execution_id'] for w in got['workers']) == ['admission-worker:a1', 'compute-1']
    # the seeder's query: one dedicated session, followers by marker text, API principal only
    got2 = _run(_script_for(db.parent), {'db': str(db), 'session_ids': ['hti-rec-R-1'],
                                         'payload_like': '%hti-rec R-1 follower%', 'principal_id': 'api'})
    assert [a['admission_id'] for a in got2['admissions']] == ['q1']
    assert _files(db) == before, 'the read changed the database file'
    writer.close()
    src = hti_state.STATE_SCRIPT.upper()
    for word in ('INSERT', 'UPDATE', 'DELETE', 'CREATE', 'JOURNAL_MODE', 'DROP', 'ALTER', 'REPLACE INTO'):
        assert word not in src, word
    assert 'mode=ro' in hti_state.STATE_SCRIPT


def test_state_script_refuses_paths_outside_the_data_root(tmp_path):
    db, writer = _db(tmp_path)
    script = _script_for(db.parent)
    for bad in ('/etc/passwd', str(db.parent / '..' / 'x.db'), str(tmp_path / 'data-other' / 'state.db')):
        got = _run(script, {'db': bad})
        assert got['error'] == 'path_refused' and got['admissions'] == [] and got['epoch'] is None, bad
    writer.close()


def test_shipped_state_script_guards_opt_data():
    assert "DATA_ROOT = '/opt/data/'" in hti_state.STATE_SCRIPT
    got = _run(hti_state.STATE_SCRIPT, {'db': '/etc/passwd'})
    assert got['error'] == 'path_refused'


def test_state_reader_execs_in_the_gateway_container_as_the_image_user():
    answer = json.dumps({'epoch': 3, 'admissions': [], 'workers': [], 'error': None})
    seen = []

    def runner(argv, input=None, timeout=None):
        seen.append((list(argv), input, timeout))
        return Result(0, answer)
    reader = hti_state.StateReader(DockerCLI(runner), 'R')
    got = reader.read('/opt/data/state.db', request_id='kanban:["req-xyz"]', session_ids=['s1'],
                      payload_like='%marker-abc%')
    assert got == {'epoch': 3, 'admissions': [], 'workers': [], 'error': None}
    argv, stdin, timeout = seen[0]
    assert argv == ['docker', 'exec', '-i', '-u', 'hermes', 'hti-gw-R', '/opt/hermes/.venv/bin/python', '-']
    assert 'req-xyz' in stdin and 'marker-abc' in stdin and '/opt/data/state.db' in stdin
    assert not any('req-xyz' in a or 'marker-abc' in a for a in argv)
    assert timeout == hti_state.READ_TIMEOUT_S


def test_state_reader_turns_a_failed_exec_into_an_error():
    reader = hti_state.StateReader(DockerCLI(FakeRunner([(['docker', 'exec'], Result(1, '', 'no such container'))])),
                                   'R')
    got = reader.read('/opt/data/state.db', request_id='r')
    assert got['error'] and got['epoch'] is None and got['admissions'] == []

    class Boom:
        def exec(self, *a, **k):
            raise subprocess.TimeoutExpired('docker', 30)
    got = hti_state.StateReader(Boom(), 'R').read('/opt/data/state.db')
    assert 'TimeoutExpired' in got['error']
