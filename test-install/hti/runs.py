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
  evidence, excluded from U2). Intended parks and adoptability are not observable from
  these inputs yet; both stay false and the README lists that limit.
A run still running when the window ends is written by `flush` with outcome `running`;
it is lost after 15 minutes when the owner returned more than 15 minutes earlier.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .observer import append_jsonl

LOST_AFTER_S = 15 * 60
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
    """The run was alive at time t: started at or before it and not ended before it."""
    start, end = snap.get('started_at'), snap.get('ended_at')
    return start is not None and start <= t and (end is None or end >= t)


class RunTracker:
    def __init__(self, path, outages_path, side_effects=None, clock=time.time, lost_after_s=LOST_AFTER_S,
                 state=None, events_path=None):
        self.path = Path(path)
        self.outages_path = Path(outages_path)
        self.state = state
        self.events_path = Path(events_path) if events_path else None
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

    def _park(self, snap, outages):
        owner = snap.get('owner_admitted')
        out = {'admission_id': None, 'intended_park': False, 'park_kind': None, 'park_outage_id': None,
               'park_evidence': None}
        if not owner or self.state is None:
            return out
        got = self.state(owner.get('db'), request_id=owner.get('request_id'),
                         session_ids=[owner.get('session_id')] if owner.get('session_id') else [])
        adm = next(iter(got.get('admissions') or []), None)
        if adm is None:
            return out
        aid = out['admission_id'] = adm['admission_id']
        line = next((e for e in _read_jsonl(self.events_path) if e.get('kind') == 'boot_park'
                     and e.get('admission_id') == aid), None) if self.events_path else None
        if line is not None:
            restarts = [o for o in outages if o.get('kind') == 'stop_restart' and _alive_at(snap, o['start'])]
            out.update(intended_park=True, park_kind='boot', park_evidence=line['line'],
                       park_outage_id=restarts[-1]['id'] if restarts else None)
        return out

    def _row(self, snap, outages, final):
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
        park = self._park(snap, outages)
        return {
            'run_id': snap['run_key'], 'task_id': snap.get('task_id'), 'card': snap.get('card'),
            'profile': snap.get('profile'), 'outage_id': outage['id'] if outage else None,
            'outcome': outcome, 'exit_reason': reason, 'log_context': log[-LOG_CONTEXT_LINES:],
            'worker_alive_at_start': bool(outage), 'alive_at_owner_return': alive_back,
            'booked_to_failures': outcome == 'blocked', **park, 'adoptable': False,
            'observed': {'park': True, 'adopt': False},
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
        """Write every finished run not written yet; remember the running ones for `flush`."""
        outages = _read_jsonl(self.outages_path)
        new = []
        for snap in snapshots:
            key = snap['run_key']
            if key in self.written:
                continue
            if snap.get('ended_at') is None:
                self._open[key] = snap
                continue
            row = self._row(snap, outages, final=False)
            self._write(row)
            new.append(row)
        return new

    def flush(self):
        """At the end of a window: write the runs still running, with outcome `running`."""
        outages = _read_jsonl(self.outages_path)
        rows = [self._row(snap, outages, final=True) for snap in list(self._open.values())]
        for row in rows:
            self._write(row)
        return rows
