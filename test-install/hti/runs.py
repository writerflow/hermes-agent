"""runs.jsonl: one row per finished Kanban worker run, in the shape `hti.evaluate.Record` reads.

Inputs are run snapshots (from `hermes kanban show --json` plus the task's worker log,
see `hti.pin.KanbanSubmitter.snapshots`), the window's `outages.jsonl` and the side-effect
file the fake model's card script appends `<card> <call_id>` lines to.

Attribution rules (starting rules, checked on the host by the U2 positive control):
- a run belongs to the first outage it was alive at the start of: it started at or before
  the outage start and had not ended by then;
- it was alive at the owner's return when it had not ended before the outage end;
- the exit reason is the run's `error`, else the last worker-log line that names a reason
  string of the pin's reason map, else the last log line;
- outcome `blocked` counts as booked to failures (the worker booked its own failure; U3
  evidence, excluded from U2).

Intended parks and adoptability (WRI-2753) come from the owner's state, read through the
`state` callable (`hti.state.StateReader.read`) for the run's `owner_admitted` database and
request id, and from boot-recovery park lines in `gateway_events.jsonl`:
- boot park: a line names the run's admission; `park_outage_id` is the `stop_restart` the
  run was alive at (`started_at <= t` and `ended_at` is None or `>= t`), else unobserved;
- shutdown_settle park: the admission is `terminal`/`interrupted` under an older epoch and
  the run was alive at the start of a recorded `stop_restart`;
- same-epoch `interrupted` is not a park; an older-epoch one with no line and no recorded
  restart, an `unknown` admission, a missing row or a failed read is unobserved;
- adoptable: the `admission-worker:<admission>` execution is not terminal and has the
  current epoch (the pin refuses an older one, `stale_epoch`), or another live
  non-admission-worker execution is on the run's session. A quiet-owner run read after a
  later `stop_restart` has adoptability unobserved.
An ended run is written once its admission is terminal or `park_settle_s` after it ended.
A run still running when the window ends is written by `flush` with outcome `running`;
it is lost after 15 minutes when the owner returned more than 15 minutes earlier.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .observer import append_jsonl

LOST_AFTER_S = 15 * 60
PARK_SETTLE_S = 300        # starting value, re-measured in H1 (WRI-2753)
LOG_CONTEXT_LINES = 50
REASON_MARKERS = ('managed_finish_timeout', 'worker_receipt_timeout', 'Kanban owner silent for',
                  'managed_worker_pipe_closed')


def _read_jsonl(path):
    p = Path(path)
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding='utf-8').splitlines() if x.strip()]


def _reason_from_log(lines):
    for line in reversed(lines):
        if any(m in line for m in REASON_MARKERS):
            return line.strip()
    return lines[-1].strip() if lines else None


def _alive_at(snap, t) -> bool:
    """The run was alive at time t: `started_at <= t` and (`ended_at` is None or `ended_at >= t`)."""
    start, end = snap.get('started_at'), snap.get('ended_at')
    return start is not None and start <= t and (end is None or end >= t)


def _admission(owner, got):
    if not got or got.get('error'):
        return None
    return next((a for a in got.get('admissions') or [] if a.get('request_id') == owner.get('request_id')), None)


class RunTracker:
    def __init__(self, path, outages_path, side_effects=None, clock=time.time, lost_after_s=LOST_AFTER_S,
                 state=None, events_path=None, park_settle_s=PARK_SETTLE_S):
        self.path = Path(path)
        self.outages_path = Path(outages_path)
        self.state = state                       # hti.state.StateReader.read, or a fake in tests
        self.events_path = Path(events_path) if events_path else None
        self.park_settle_s = park_settle_s
        self.side_effects = Path(side_effects) if side_effects else None
        self.clock = clock
        self.lost_after_s = lost_after_s
        self.written: set[str] = set()
        self.completed = 0
        self._open: dict[str, dict] = {}

    def _call_ids(self, card):
        if not self.side_effects or not self.side_effects.exists() or not card:
            return []
        out = []
        for line in self.side_effects.read_text(encoding='utf-8').splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == card:
                out.append(parts[1])
        return out

    def _read_state(self, snap):
        owner = snap.get('owner_admitted')
        if not owner or self.state is None:
            return None
        try:
            return self.state(owner.get('db'), request_id=owner.get('request_id'),
                              session_ids=[owner['session_id']] if owner.get('session_id') else [])
        except Exception as exc:  # a failed read lowers `observed`; the row is still written
            return {'epoch': None, 'admissions': [], 'workers': [], 'error': f'{type(exc).__name__}: {exc}'}

    def _park(self, snap, outages, got):
        out = {'admission_id': None, 'intended_park': False, 'park_kind': None, 'park_outage_id': None,
               'park_evidence': None}
        owner = snap.get('owner_admitted')
        if not owner:
            # the pin's run_task appends owner_admitted before it submits the admission
            out['park_evidence'] = 'no owner admission'
            return out, True
        if got is None:
            out['park_evidence'] = 'no state reader'
            return out, False
        if got.get('error'):
            out['park_evidence'] = f'state read failed: {got["error"]}'
            return out, False
        adm = _admission(owner, got)
        if adm is None:
            out['park_evidence'] = 'admission row missing'
            return out, False
        aid = out['admission_id'] = adm['admission_id']
        epoch, adm_epoch = got.get('epoch'), adm.get('owner_epoch')
        restarts = [o for o in outages if o.get('kind') == 'stop_restart' and _alive_at(snap, o['start'])]
        line = None
        if self.events_path is not None:
            line = next((e for e in _read_jsonl(self.events_path)
                         if e.get('kind') == 'boot_park' and e.get('admission_id') == aid), None)
        if line is not None:
            before = [o for o in restarts if line.get('t') is None or o['start'] <= line['t']] or restarts
            out.update(intended_park=True, park_kind='boot', park_evidence=line.get('line'),
                       park_outage_id=before[-1]['id'] if before else None)
            return out, bool(before)
        status, outcome = adm.get('status'), adm.get('outcome')
        older = adm_epoch is not None and epoch is not None and adm_epoch < epoch
        if status == 'terminal' and outcome == 'interrupted' and older:
            if restarts:
                out.update(intended_park=True, park_kind='shutdown_settle', park_outage_id=restarts[0]['id'],
                           park_evidence=f'admission {aid} settled interrupted under epoch {adm_epoch}, current '
                                         f'epoch {epoch}; run alive at the start of {restarts[0]["id"]}')
                return out, True
            out['park_evidence'] = (f'admission {aid} settled interrupted under epoch {adm_epoch}, current epoch '
                                    f'{epoch}, with no park line and no recorded stop_restart the run was alive at')
            return out, False
        out['park_evidence'] = f'admission {aid} {status}/{outcome} under epoch {adm_epoch}, current epoch {epoch}'
        if status == 'terminal' or (status in ('queued', 'started') and snap.get('ended_at') is None):
            return out, True
        return out, False

    def _adopt(self, snap, outage, outages, got):
        """Adoptable through upstream's adoption path at the time of this read (pin _executions.py)."""
        owner = snap.get('owner_admitted')
        if not owner:
            return False, 'no owner admission: no session to read', False
        if got is None or got.get('error'):
            return False, 'state not read' if got is None else f'state read failed: {got["error"]}', False
        adm = _admission(owner, got)
        if adm is None:
            return False, 'admission row missing', False
        if outage is not None and outage.get('kind') == 'quiet_owner':
            now = self.clock()
            later = [o for o in outages if o.get('kind') == 'stop_restart' and outage['end'] < o['start'] <= now]
            if later:
                return False, (f'{later[0]["id"]} (stop_restart) started after the run\'s quiet-owner outage '
                               f'{outage["id"]} ended and before this read: the epoch may have moved'), False
        epoch, workers = got.get('epoch'), got.get('workers') or []
        aw = next((w for w in workers if w.get('execution_id') == 'admission-worker:' + adm['admission_id']), None)
        if aw is not None and aw.get('status') != 'terminal' and aw.get('owner_epoch') == epoch:
            return True, f'{aw["execution_id"]} {aw.get("status")} under the current epoch {epoch}', True
        others = [w for w in workers if w.get('session_id') == owner.get('session_id')
                  and not str(w.get('execution_id', '')).startswith('admission-worker:')
                  and w.get('status') != 'terminal']
        if others:
            return True, f'{others[0]["execution_id"]} {others[0].get("status")} on the run session', True
        if aw is None:
            return False, 'no live execution for the admission or on the run session', True
        if aw.get('status') == 'terminal':
            return False, 'admission-worker execution terminal', True
        return False, 'admission-worker execution of an older epoch (pin _executions.py, stale_epoch)', True

    def _ready(self, snap, got) -> bool:
        """An ended run waits for its admission to settle terminal, or for `park_settle_s` after it ended."""
        owner = snap.get('owner_admitted')
        if not owner or self.state is None:
            return True
        adm = _admission(owner, got)
        if adm is not None and adm.get('status') == 'terminal':
            return True
        return self.clock() - snap['ended_at'] >= self.park_settle_s

    def _row(self, snap, outages, final, got=None):
        start, end = snap.get('started_at'), snap.get('ended_at')
        outage = None
        if start is not None:
            outage = next((o for o in outages if start <= o['start'] and (end is None or end > o['start'])), None)
        log = list(snap.get('log') or [])
        outcome = snap.get('outcome') or ('running' if end is None else snap.get('status') or 'unknown')
        reason = snap.get('error') or (None if outcome == 'completed' else _reason_from_log(log))
        alive_back = bool(outage) and (end is None or end >= outage['end'])
        lost = bool(final and outage and end is None and outcome != 'completed'
                    and self.clock() - outage['end'] > self.lost_after_s)
        park, park_seen = self._park(snap, outages, got)
        adoptable, adopt_evidence, adopt_seen = self._adopt(snap, outage, outages, got)
        return {
            'run_id': snap['run_key'], 'task_id': snap.get('task_id'), 'card': snap.get('card'),
            'profile': snap.get('profile'), 'outage_id': outage['id'] if outage else None,
            'outcome': outcome, 'exit_reason': reason, 'log_context': log[-LOG_CONTEXT_LINES:],
            'worker_alive_at_start': bool(outage), 'alive_at_owner_return': alive_back,
            'booked_to_failures': outcome == 'blocked', **park,
            'adoptable': adoptable, 'adopt_evidence': adopt_evidence,
            'observed': {'park': park_seen, 'adopt': adopt_seen},
            'lost_after_15m': lost, 'call_ids': self._call_ids(snap.get('card')),
            'started_at': start, 'ended_at': end,
        }

    def _write(self, row):
        append_jsonl(self.path, row)
        self.written.add(row['run_id'])
        self._open.pop(row['run_id'], None)
        if row['outcome'] == 'completed':
            self.completed += 1

    def update(self, snapshots):
        """Write every finished run whose admission has settled (or whose settle time has passed).

        Running runs and ended runs still settling are kept, so a run whose card closed is still
        written later; `flush` writes what is left.
        """
        outages = _read_jsonl(self.outages_path)
        for snap in snapshots:
            if snap['run_key'] not in self.written:
                self._open[snap['run_key']] = snap
        new = []
        for key, snap in list(self._open.items()):
            if snap.get('ended_at') is None:
                continue
            got = self._read_state(snap)
            if not self._ready(snap, got):
                continue
            row = self._row(snap, outages, final=False, got=got)
            self._write(row)
            new.append(row)
        return new

    def flush(self):
        """At the end of a window: write every run not written yet; a running one gets outcome `running`."""
        outages = _read_jsonl(self.outages_path)
        rows = [self._row(snap, outages, final=True, got=self._read_state(snap)) for snap in list(self._open.values())]
        for row in rows:
            self._write(row)
        return rows
