"""hti.recovery: seed queued API turns before an owner restart and confirm the ones the restarted
owner runs (WRI-2753, TR-31 api_turn_recovery floor).

All L1: fake HTTP and a fake state reader with pin-shaped rows. Whether the pin queues and recovers
such turns is the host check (Task H1).
"""
import json
import threading

from hti import recovery
from hti.drivers import HitCounter


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeState:
    def __init__(self, epoch=3, rows=(), error=None):
        self.epoch, self.rows, self.error = epoch, list(rows), error
        self.calls = []

    def __call__(self, db, *, request_id=None, session_ids=(), payload_like=None, principal_id=None):
        self.calls.append({'db': db, 'session_ids': list(session_ids), 'payload_like': payload_like,
                           'principal_id': principal_id})
        if self.error:
            return {'epoch': None, 'admissions': [], 'workers': [], 'error': self.error}
        rows = [r for r in self.rows if not session_ids or r['target_session_id'] in session_ids]
        if payload_like is not None:
            needle = payload_like.strip('%')
            rows = [r for r in rows if needle in r['_text']]
        return {'epoch': self.epoch, 'admissions': [{k: v for k, v in r.items() if k != '_text'} for r in rows],
                'workers': [], 'error': None}


def _row(aid, status, owner_epoch=None, session='hti-rec-R-1', text='hti-rec R-1 follower 1'):
    return {'admission_id': aid, 'request_id': f'req-{aid}', 'principal_id': 'api', 'target_session_id': session,
            'status': status, 'outcome': None, 'owner_epoch': owner_epoch, 'generation': 1, '_text': text}


def _expect(aid='q1', seed_epoch=3, profile='root'):
    return {'profile': profile, 'db': '/opt/data/state.db', 'admission_id': aid, 'session': 'hti-rec-R-1',
            'seed_epoch': seed_epoch}


def _observer(tmp_path, state, counter, clock, within=600.0):
    obs = recovery.ApiRecoveryObserver(state, counter, tmp_path / 'recoveries.jsonl', clock=clock,
                                       confirm_within_s=within)
    return obs


def _rows(tmp_path):
    p = tmp_path / 'recoveries.jsonl'
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_observer_confirms_a_queued_api_turn_run_under_the_new_epoch(tmp_path):
    state, counter, clock = FakeState(epoch=4, rows=[_row('q1', 'terminal', owner_epoch=4)]), HitCounter(), Clock()
    obs = _observer(tmp_path, state, counter, clock)
    obs.expect([_expect('q1', 3)])
    obs.poll()
    assert counter.counts['api_turn_recovery'] == 1
    (row,) = _rows(tmp_path)
    assert row['result'] == 'confirmed' and row['admission_id'] == 'q1'
    ev = counter.confirmed[0]['evidence']
    assert 'root' in ev and 'q1' in ev and 'epoch 3' in ev and 'epoch 4' in ev
    assert state.calls[0]['principal_id'] == 'api' and state.calls[0]['session_ids'] == ['hti-rec-R-1']
    obs.poll()
    assert counter.counts['api_turn_recovery'] == 1 and len(_rows(tmp_path)) == 1, 'counted once'


def test_no_confirmation_without_an_epoch_change(tmp_path):
    state, counter, clock = FakeState(epoch=3, rows=[_row('q1', 'terminal', owner_epoch=3)]), HitCounter(), Clock()
    obs = _observer(tmp_path, state, counter, clock)
    obs.expect([_expect('q1', 3)])
    obs.poll()
    assert counter.counts['api_turn_recovery'] == 0
    assert all(r['result'] != 'confirmed' for r in _rows(tmp_path))


def test_fenced_unknown_turn_is_not_confirmed_and_is_recorded(tmp_path):
    state, counter, clock = FakeState(epoch=4, rows=[_row('q1', 'unknown', owner_epoch=3)]), HitCounter(), Clock()
    obs = _observer(tmp_path, state, counter, clock)
    obs.expect([_expect('q1', 3)])
    obs.poll()
    assert counter.counts['api_turn_recovery'] == 0
    (row,) = _rows(tmp_path)
    assert row['result'] == 'unconfirmed' and row['reason'] == 'fenced unknown (pin never replays started work)'


def test_unrecovered_turn_times_out_unconfirmed(tmp_path):
    clock = Clock()
    state, counter = FakeState(epoch=4, rows=[_row('q1', 'queued')]), HitCounter()
    obs = _observer(tmp_path, state, counter, clock, within=600.0)
    obs.expect([_expect('q1', 3)])
    obs.poll()
    assert _rows(tmp_path) == [], 'still inside the confirm window'
    clock.t += 600.0
    obs.poll()
    (row,) = _rows(tmp_path)
    assert row['result'] == 'unconfirmed' and row['reason'] == 'still queued'
    assert counter.snapshot()['pending_recoveries'] == {'api_turn_recovery': 1}
    # a queued turn on a session with an unknown head is paused, not merely late
    (tmp_path / 'recoveries.jsonl').unlink()
    state2 = FakeState(epoch=4, rows=[_row('q1', 'queued'), _row('h1', 'unknown', 3, text='hti-rec R-1 head')])
    obs2 = _observer(tmp_path, state2, HitCounter(), clock, within=0.0)
    obs2.expect([_expect('q1', 3)])
    obs2.poll()
    assert _rows(tmp_path)[0]['reason'] == 'session paused behind an unknown head'
    # it ran under the seed epoch (or was cancelled before the restart)
    (tmp_path / 'recoveries.jsonl').unlink()
    obs3 = _observer(tmp_path, FakeState(epoch=4, rows=[_row('q1', 'terminal', owner_epoch=3)]), HitCounter(), clock)
    obs3.expect([_expect('q1', 3)])
    obs3.poll()
    assert _rows(tmp_path)[0]['reason'] == 'ran under the seed epoch or cancelled'
    # the row is gone
    (tmp_path / 'recoveries.jsonl').unlink()
    obs4 = _observer(tmp_path, FakeState(epoch=4, rows=[]), HitCounter(), clock, within=0.0)
    obs4.expect([_expect('q1', 3)])
    obs4.poll()
    assert _rows(tmp_path)[0]['reason'] == 'row missing'


def test_state_read_error_leaves_the_expectation_pending(tmp_path):
    clock = Clock()
    state, counter = FakeState(error='TimeoutExpired: docker'), HitCounter()
    obs = _observer(tmp_path, state, counter, clock, within=0.0)
    obs.expect([_expect('q1', 3)])
    obs.poll()
    assert _rows(tmp_path) == [] and counter.counts['api_turn_recovery'] == 0
    state.error, state.epoch, state.rows = None, 4, [_row('q1', 'started', owner_epoch=4)]
    obs.poll()
    assert counter.counts['api_turn_recovery'] == 1


class FakeHttp:
    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()

    def __call__(self, docker, driver, url, key=None, body=None, timeout=60):
        with self.lock:
            self.calls.append({'driver': driver, 'url': url, 'key': key, 'body': body})
        return 200, {}


def _seeder(state, counter, http, profiles=('root',), sessions=1, followers=2, observer=None):
    ticks = iter(range(10_000))
    return recovery.ApiRecoverySeeder(None, 'R', lambda: 'KEY', list(profiles), state, counter,
                                      sessions=sessions, followers=followers, http=http, observer=observer,
                                      clock=lambda: float(next(ticks)), sleep=lambda s: None, queued_wait_s=5.0,
                                      poll_s=1.0)


def test_seeder_queues_followers_behind_a_head_on_one_dedicated_session(tmp_path):
    http, counter = FakeHttp(), HitCounter()
    rows = [_row('h1', 'started', 3, text='hti-rec R-1 head'),
            _row('q1', 'queued', text='hti-rec R-1 follower 1'),
            _row('q2', 'terminal', 3, text='hti-rec R-1 follower 2')]   # already ran: not expected
    state = FakeState(epoch=3, rows=rows)
    obs = _observer(tmp_path, state, counter, Clock())
    seeder = _seeder(state, counter, http, observer=obs)
    exps = seeder.seed()
    assert [e['admission_id'] for e in exps] == ['q1'] and exps[0]['seed_epoch'] == 3
    assert exps[0]['session'] == 'hti-rec-R-1' and exps[0]['db'] == '/opt/data/state.db'
    urls = [c['url'] for c in http.calls]
    assert urls[0] == 'http://hti-gw-R:8642/api/sessions' and http.calls[0]['body'] == {'id': 'hti-rec-R-1'}
    chats = [c for c in http.calls if c['url'] == 'http://hti-gw-R:8642/api/sessions/hti-rec-R-1/chat']
    assert len(chats) == 3
    assert chats[0]['body']['model'] == 'hti-slow' and 'head' in chats[0]['body']['message']
    assert all('follower' in c['body']['message'] for c in chats[1:])
    assert all(c['driver'] == 'hti-driver-R' and c['key'] == 'KEY' for c in http.calls)
    assert any(c['payload_like'] and 'follower' in c['payload_like'] and c['principal_id'] == 'api'
               for c in state.calls)
    seeder.commit(exps)
    obs.poll()
    assert counter.snapshot()['pending_recoveries'] == {'api_turn_recovery': 1}, 'the head is never expected'
    # a named profile uses its /p/<name> prefix and its own state database
    http2 = FakeHttp()
    state2 = FakeState(epoch=3, rows=[_row('q9', 'queued', session='hti-rec-R-1', text='hti-rec R-1 follower 1')])
    exps2 = _seeder(state2, HitCounter(), http2, profiles=('adrian',), followers=1).seed()
    assert http2.calls[0]['url'] == 'http://hti-gw-R:8642/p/adrian/api/sessions'
    assert exps2[0]['db'] == '/opt/data/profiles/adrian/state.db' and exps2[0]['profile'] == 'adrian'


class FakeRestart:
    def __init__(self):
        self.ran = 0

    def run(self):
        self.ran += 1
        return {'kind': 'stop_restart', 'start': 1.0, 'end': 1.0}


def test_recovery_restart_cancelled_by_a_pause_sends_no_signal(tmp_path):
    counter, clock = HitCounter(), Clock()
    state = FakeState(epoch=3, rows=[_row('q1', 'queued')])
    obs = _observer(tmp_path, state, counter, clock)
    inner = FakeRestart()
    rr = None

    class Seeder:
        def seed(self, cancelled=None):
            rr.end_now()                         # the guard pauses while seeding
            return [_expect('q1', 3)]

        def commit(self, exps):
            obs.expect(exps)
    rr = recovery.RecoveryRestart(inner, Seeder())
    assert rr.run() is None and inner.ran == 0
    obs.poll()
    assert counter.snapshot()['pending_recoveries'] == {} and _rows(tmp_path) == []
    # not cancelled: seed, hand the expectations over, then signal; the outage row is the inner one
    inner2 = FakeRestart()

    class Seeder2(Seeder):
        def seed(self, cancelled=None):
            return [_expect('q1', 3)]
    rr2 = recovery.RecoveryRestart(inner2, Seeder2())
    assert rr2.run() == {'kind': 'stop_restart', 'start': 1.0, 'end': 1.0} and inner2.ran == 1
    obs.poll()
    assert counter.snapshot()['pending_recoveries'] == {'api_turn_recovery': 1}
    # cancelled_by (the window is paused or aborted) also stops it
    inner3 = FakeRestart()
    assert recovery.RecoveryRestart(inner3, Seeder2(), cancelled_by=lambda: True).run() is None and inner3.ran == 0


def test_a_seeding_error_still_runs_the_restart_and_is_recorded(tmp_path):
    """Review round 1, minor 1: a failed seed (a POST that times out) must not drop the restart outage."""
    import subprocess
    counter = HitCounter()
    obs = _observer(tmp_path, FakeState(epoch=3), counter, Clock())

    def boom(*a, **k):
        raise subprocess.TimeoutExpired('docker', 90)
    seeder = _seeder(FakeState(epoch=3), counter, boom, observer=obs)
    inner = FakeRestart()
    row = recovery.RecoveryRestart(inner, seeder).run()
    assert inner.ran == 1 and row['kind'] == 'stop_restart'
    obs.poll()
    rows = _rows(tmp_path)
    assert [r['result'] for r in rows] == ['seed_failed'] and 'TimeoutExpired' in rows[0]['reason']
    assert counter.snapshot()['pending_recoveries'] == {}


def test_each_seeded_session_leaves_a_row(tmp_path):
    """Review round 1, minor 2: a seed that queued nothing is visible in recoveries.jsonl."""
    counter = HitCounter()
    state = FakeState(epoch=3, rows=[_row('h1', 'started', 3, text='hti-rec R-1 head'),
                                     _row('q2', 'terminal', 3, text='hti-rec R-1 follower 2')])
    obs = _observer(tmp_path, state, counter, Clock())
    seeder = _seeder(state, counter, FakeHttp(), observer=obs)
    seeder.commit(seeder.seed())
    obs.poll()
    (row,) = [r for r in _rows(tmp_path) if r['result'] == 'seeded']
    assert row['session'] == 'hti-rec-R-1' and row['queued'] == 0 and row['followers_seen'] == 1
    assert row['epoch'] == 3 and row['create_status'] == 200 and row['error'] is None
