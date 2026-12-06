"""Workload drivers and per-site hit counters.

A driver calls one gateway path per profile per tick through an injected client and
counts only acknowledged operations. Recovery sites never count from a driver: they
count only when the observer confirms, from the gateway log or state, that the
recovery ran for a turn the harness expected to recover.

The concrete clients for the pin's hosted-RPC, WebSocket, API-server, cron and Kanban
paths are in `hti.pin`; this module holds the counting rules.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

SITES = ('hosted_rpc', 'websocket', 'cron_submit', 'cron_delivery', 'api_turn', 'kanban_card')
RECOVERY_SITES = ('api_turn_recovery', 'native_session_recovery')
MIN_CARDS_PER_PROFILE_PER_DAY = 144  # one card per profile per 10 minutes (TRD r3)


@dataclass
class Hit:
    site: str
    profile: str
    ok: bool
    detail: str = ''


@dataclass
class HitCounter:
    counts: Counter = field(default_factory=Counter)
    attempts: Counter = field(default_factory=Counter)
    _pending: dict = field(default_factory=dict)
    confirmed: list = field(default_factory=list)

    def record(self, hit: Hit):
        self.attempts[hit.site] += 1
        if hit.ok:
            self.counts[hit.site] += 1

    def expect_recovery(self, site, turn):
        if site not in RECOVERY_SITES:
            raise ValueError(f'{site} is not a recovery site')
        self._pending.setdefault(site, set()).add(turn)

    def confirm(self, site, turn, evidence) -> bool:
        """Count a recovery once, for an expected turn, with observer evidence."""
        pending = self._pending.get(site, set())
        if not evidence or turn not in pending:
            return False
        pending.discard(turn)
        self.counts[site] += 1
        self.confirmed.append({'site': site, 'turn': turn, 'evidence': evidence})
        return True

    def snapshot(self) -> dict:
        return {'counts': dict(self.counts), 'attempts': dict(self.attempts),
                'pending_recoveries': {k: len(v) for k, v in self._pending.items() if v},
                'confirmed': list(self.confirmed)}


class Driver:
    def __init__(self, site, client, profiles, counter: HitCounter):
        if site in RECOVERY_SITES:
            raise ValueError(f'{site} counts only through observer confirmation, not a driver')
        self.site, self.client, self.profiles, self.counter = site, client, list(profiles), counter

    def tick(self) -> list[Hit]:
        hits = []
        for profile in self.profiles:
            try:
                ok = self.client(profile) is True
                detail = '' if ok else 'not acknowledged'
            except Exception as exc:  # a failed call is a recorded miss, not a crash of the run
                ok, detail = False, f'{type(exc).__name__}: {exc}'
            hit = Hit(self.site, profile, ok, detail)
            self.counter.record(hit)
            hits.append(hit)
        return hits


def card_rate_floor(live_median_daily_per_profile) -> int:
    """Cards per profile per day: the live median, but not below one per 10 minutes."""
    return max(int(live_median_daily_per_profile or 0), MIN_CARDS_PER_PROFILE_PER_DAY)


def check_profiles_on_one_gateway(gate, pin_run=None):
    """Host (Task 6): start the pin with the seeded profiles; count the profiles answering
    /health (root) or /p/<name>/health and the gateway processes in the container."""
    from .. import owner, pin
    pin_run = pin_run or pin.PinRun
    with pin_run(gate, 'profiles') as run:
        codes = {p: run.health(p) for p in run.profiles}
        snap = owner.snapshot_container(run.docker, run.container)
        return pin.profiles_on_one_gateway(codes, snap)
