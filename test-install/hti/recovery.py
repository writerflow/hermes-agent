"""API-turn recovery: seed queued API turns before an owner restart and confirm the ones the
restarted owner runs (WRI-2753; TRD r3 TR-31, floor of 20 confirmed `api_turn_recovery` hits).

From reading the pin (v0.23.6), not yet observed on the host (Task H1 measures it): when an
owner starts, its API recovery pass schedules sessions that have a `queued` admission of the
`api` principal and no `unknown` row; started work is never replayed (it is fenced `unknown`).
So before each stop-and-restart outage the seeder creates dedicated sessions
(`hti-rec-<run>-<n>`), posts one head turn on the slow fake model and then follower turns on
each, and records the followers still `queued` together with the profile's epoch. After the
restart the observer confirms a follower only when the profile's epoch is above the seed
epoch and the follower is `started` or `terminal` with its `owner_epoch` above the seed
epoch. Every other outcome is recorded unconfirmed with a reason. A failed state read
changes nothing: the expectation stays pending. `recoveries.jsonl` gets one `seeded` row per
seeded session (followers seen, how many were queued), a `seed_failed` row when seeding raised
(the restart still runs), and one row per expectation once it is confirmed or unconfirmed;
an expectation still pending when the window ends has no row there and shows in `hits.json`
`pending_recoveries`.

Threads: `seed` runs on the outage thread and hands its expectations to the observer through
`expect` (under a lock); `poll` runs on the window loop and is the only caller in `hti` of
the counter's `expect_recovery` and `confirm`.
"""
from __future__ import annotations

import threading
import time

from . import observer as obs_files
from . import pin
from .state import state_db

SITE = 'api_turn_recovery'
RECOVERY_SESSIONS_PER_RESTART = 2     # starting value, re-measured in H1
RECOVERY_FOLLOWERS = 2                # starting value, re-measured in H1
RECOVERY_CONFIRM_WITHIN_S = 600.0     # starting value, re-measured in H1
QUEUED_WAIT_S = 60.0                  # starting value: how long the seeder waits for the rows it posted
SEED_POLL_S = 2.0
HEAD_MODEL = 'hti-slow'
FOLLOWER_MODEL = 'hti-text'
FENCED = 'fenced unknown (pin never replays started work)'
PAUSED = 'session paused behind an unknown head'
STILL_QUEUED = 'still queued'
SEED_EPOCH = 'ran under the seed epoch or cancelled'
MISSING = 'row missing'


def session_id(run_id, n) -> str:
    return f'hti-rec-{run_id}-{n}'


def marker(run_id, n) -> str:
    return f'hti-rec {run_id}-{n}'


class ApiRecoverySeeder:
    def __init__(self, docker, run_id, key, profiles, state, counter, sessions=RECOVERY_SESSIONS_PER_RESTART,
                 followers=RECOVERY_FOLLOWERS, *, observer=None, http=None, clock=time.monotonic, sleep=None,
                 queued_wait_s=QUEUED_WAIT_S, poll_s=SEED_POLL_S):
        self.docker, self.run_id, self.key = docker, run_id, key
        self.profiles, self.state, self.counter = list(profiles), state, counter
        self.sessions, self.followers = sessions, followers
        self.observer = observer
        self.http = http or pin.http_call
        self.clock, self.sleep = clock, sleep
        self.queued_wait_s, self.poll_s = queued_wait_s, poll_s
        self.n = 0
        self.threads = []

    def _post(self, profile, path, body, timeout):
        return self.http(self.docker, pin.driver_name(self.run_id), pin.gateway_url(self.run_id, profile, path),
                         key=self.key(), body=body, timeout=timeout)

    def _post_async(self, profile, path, body, timeout=180):
        t = threading.Thread(target=self._post, args=(profile, path, body, timeout), daemon=True,
                             name='hti-rec-post')
        t.start()
        self.threads.append(t)

    def _wait(self, cancelled):
        if self.sleep is not None:
            self.sleep(self.poll_s)
        elif cancelled is not None:
            cancelled.wait(self.poll_s)
        else:
            time.sleep(self.poll_s)

    def _read_until(self, db, sid, like, want, cancelled):
        """Read the session's API rows matching `like` until `want` of them exist or the wait ends."""
        deadline = self.clock() + self.queued_wait_s
        got = None
        while True:
            got = self.state(db, session_ids=[sid], payload_like=like, principal_id='api')
            if not got.get('error') and len(got.get('admissions') or []) >= want:
                return got
            if self.clock() >= deadline or (cancelled is not None and cancelled.is_set()):
                return got
            self._wait(cancelled)

    def seed(self, cancelled=None) -> list[dict]:
        """Post the turns and return one expectation per follower still `queued` at the last read."""
        out = []
        for profile in self.profiles:
            db = state_db(profile)
            for _ in range(self.sessions):
                if cancelled is not None and cancelled.is_set():
                    return out
                self.n += 1
                sid, mark = session_id(self.run_id, self.n), marker(self.run_id, self.n)
                create_status, _ = self._post(profile, '/api/sessions', {'id': sid}, 60)
                self._post_async(profile, f'/api/sessions/{sid}/chat', {'message': f'{mark} head', 'model': HEAD_MODEL})
                self._read_until(db, sid, f'%{mark} head%', 1, cancelled)
                for j in range(1, self.followers + 1):
                    self._post_async(profile, f'/api/sessions/{sid}/chat',
                                     {'message': f'{mark} follower {j}', 'model': FOLLOWER_MODEL})
                got = self._read_until(db, sid, f'%{mark} follower%', self.followers, cancelled)
                queued = []
                if not got.get('error') and got.get('epoch') is not None:
                    queued = [{'profile': profile, 'db': db, 'admission_id': adm['admission_id'],
                               'session': sid, 'seed_epoch': got['epoch']}
                              for adm in got.get('admissions') or [] if adm.get('status') == 'queued']
                out += queued
                self._note({'result': 'seeded', 'profile': profile, 'db': db, 'session': sid,
                            'create_status': create_status, 'followers_seen': len(got.get('admissions') or []),
                            'queued': len(queued), 'epoch': got.get('epoch'), 'error': got.get('error')})
        return out

    def _note(self, row):
        if self.observer is not None:
            self.observer.note(row)

    def commit(self, expectations):
        """Hand the expectations to the observer (it registers them with the counter on its next poll)."""
        if self.observer is not None:
            self.observer.expect(expectations)


class ApiRecoveryObserver:
    def __init__(self, state, counter, record_path, clock=time.time, confirm_within_s=RECOVERY_CONFIRM_WITHIN_S):
        self.state, self.counter, self.record_path = state, counter, record_path
        self.clock, self.confirm_within_s = clock, confirm_within_s
        self._lock = threading.Lock()
        self._incoming: list[dict] = []
        self._notes: list[dict] = []
        self.pending: dict[str, dict] = {}

    def expect(self, expectations):
        with self._lock:
            self._incoming.extend(dict(e) for e in expectations)

    def note(self, row):
        """A seed row (`seeded` or `seed_failed`) from the outage thread; `poll` writes it."""
        with self._lock:
            self._notes.append(dict(row))

    def _record(self, exp, result, reason, got, row):
        obs_files.append_jsonl(self.record_path, {
            't': self.clock(), 'result': result, 'reason': reason, 'profile': exp['profile'], 'db': exp['db'],
            'admission_id': exp['admission_id'], 'session': exp['session'], 'seed_epoch': exp['seed_epoch'],
            'epoch': got.get('epoch'), 'status': (row or {}).get('status'),
            'owner_epoch': (row or {}).get('owner_epoch')})

    def poll(self):
        with self._lock:
            incoming, self._incoming = self._incoming, []
            notes, self._notes = self._notes, []
        for row in notes:
            obs_files.append_jsonl(self.record_path, {'t': self.clock(), **row})
        for exp in incoming:
            exp['t_expected'] = self.clock()
            self.counter.expect_recovery(SITE, exp['admission_id'])
            self.pending[exp['admission_id']] = exp
        by_db: dict[str, list[dict]] = {}
        for exp in self.pending.values():
            by_db.setdefault(exp['db'], []).append(exp)
        for db, exps in by_db.items():
            got = self.state(db, session_ids=sorted({e['session'] for e in exps}), principal_id='api')
            if got.get('error') or got.get('epoch') is None:
                continue                      # an unobserved read changes nothing
            rows = {a['admission_id']: a for a in got.get('admissions') or []}
            for exp in exps:
                self._judge(exp, got, rows)

    def _judge(self, exp, got, rows):
        aid, seed, epoch = exp['admission_id'], exp['seed_epoch'], got['epoch']
        row = rows.get(aid)
        status = (row or {}).get('status')
        owner_epoch = (row or {}).get('owner_epoch')
        if row is not None and epoch > seed and status in ('started', 'terminal') \
                and owner_epoch is not None and owner_epoch > seed:
            evidence = (f'profile {exp["profile"]}: admission {aid} queued under epoch {seed} was {status} under '
                        f'epoch {owner_epoch} after the owner restarted (epoch {seed} -> epoch {epoch})')
            self.counter.confirm(SITE, aid, evidence)
            self._record(exp, 'confirmed', evidence, got, row)
            del self.pending[aid]
            return
        final = None
        if status == 'unknown':
            final = FENCED
        elif status == 'terminal' or (status == 'started' and owner_epoch is not None and owner_epoch <= seed
                                      and epoch > seed):
            final = SEED_EPOCH
        if final is None and self.clock() - exp['t_expected'] < self.confirm_within_s:
            return
        if final is None:
            if row is None:
                final = MISSING
            elif status == 'queued':
                paused = any(r.get('status') == 'unknown' and r.get('target_session_id') == exp['session']
                             for r in rows.values())
                final = PAUSED if paused else STILL_QUEUED
            else:
                final = SEED_EPOCH
        self._record(exp, 'unconfirmed', final, got, row)
        del self.pending[aid]


class RecoveryRestart:
    """Wraps a stop-and-restart outage: seed, re-check the cancel flag, then signal.

    `end_now` (a guard pause or abort, or the window's end) cancels it for good, the way
    `inject.QuietOwner` does; a cancelled restart sends no signal and hands over no
    expectation. The outage row is the inner outage's, unchanged.
    """

    def __init__(self, inner, seeder, cancelled_by=None):
        self.inner, self.seeder, self.cancelled_by = inner, seeder, cancelled_by
        self._cancelled = threading.Event()
        self._lock = threading.Lock()

    def _is_cancelled(self):
        return self._cancelled.is_set() or bool(self.cancelled_by and self.cancelled_by())

    def end_now(self):
        self._cancelled.set()

    def run(self, *_args):
        if self._is_cancelled():
            return None
        try:
            expectations = self.seeder.seed(cancelled=self._cancelled)
        except Exception as exc:  # a failed seed must not drop the restart outage (review round 1, minor 1)
            expectations = []
            note = getattr(self.seeder, '_note', None)
            if note is not None:
                note({'result': 'seed_failed', 'reason': f'{type(exc).__name__}: {exc}'[:300]})
        with self._lock:
            if self._is_cancelled():
                return None
            self.seeder.commit(expectations)
            return self.inner.run()
