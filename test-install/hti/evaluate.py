"""U1 and U2 evaluators (TRD r3 "Test install: observation window and pass criteria").

Both are pure functions of a record folder and an EvalConfig. Modes:
- `control`: positive-control runs. Only the detection clauses are checked (D3-A1); the
  window preconditions and the U2 duration-below-budget clause are not.
- `deciding`: every precondition applies. U2 is computed per worker-ending budget (D-2):
  eligible outages are the quiet-owner outages shorter than that budget, each needs the
  20-outage floor, an exit counts only for the budget that ended it, and the zero-result
  bound is about 3/n for that budget. If any budget's precondition fails, U2 is
  "not decided" and the reasons name that budget (review advisory 2).
"""
from __future__ import annotations

import csv
import json
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import budgets as B
from .stacks import exclude_sample_overlaps, parse_dump

TRD_FLOORS = {'hosted_rpc': 10_000, 'websocket': 1_000, 'cron_submit': 500, 'cron_delivery': 500,
              'api_turn_recovery': 20}
PROFILE_READ_MARKERS = ('_hti_u1_delayed_profile_read', '_load_gateway_config', 'load_config', 'read_text',
                        'safe_load', 'load_profile')
DECIDING_ROLES = ('pin', 'deciding')
# A watchdog kill comes after 3 missed probes 30 s apart (pin defaults), so the wedge it reports
# spans about the 90 s before the line; stack samples in that span count as its evidence.
WATCHDOG_SPAN_S = 90.0


@dataclass
class EvalConfig:
    u1_control_fired: bool = False
    u2_control_fired: bool = False
    diagnostic_failed: bool | None = None
    stall_s: float = 5.0                 # TRD r3 starting value, re-measure against the run's baseline
    max_grace_s: float = 60.0            # starting value: a longer post-outage recovery is a stall
    floors: dict = field(default_factory=lambda: dict(TRD_FLOORS))
    min_turns: int = 2000
    min_hours: float = 72.0
    min_quiet_outages: int = 20
    profile_read_markers: tuple = PROFILE_READ_MARKERS


@dataclass
class Decision:
    result: str
    per_budget: list = field(default_factory=list)
    reasons: list = field(default_factory=list)
    evidence: dict = field(default_factory=dict)

    def to_dict(self):
        return asdict(self)


def _jsonl(path):
    p = Path(path)
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding='utf-8').splitlines() if line.strip()]


def _json(path, default):
    p = Path(path)
    return json.loads(p.read_text(encoding='utf-8')) if p.exists() else default


@dataclass
class Record:
    path: Path
    meta: dict
    liveness: list            # (t, rtt_s, ok)
    watchdog: list
    outages: list
    runs: list
    hits: dict
    window: dict
    slowdisk: dict
    stacks: list

    @classmethod
    def load(cls, path) -> 'Record':
        d = Path(path)
        live = []
        lp = d / 'liveness.csv'
        if lp.exists():
            with open(lp, encoding='utf-8') as fh:
                for row in csv.DictReader(fh):
                    live.append((float(row['t']), float(row['rtt_s']), row['ok'] == '1'))
        samples = []
        for s in _jsonl(d / 'stacks' / 'index.jsonl'):
            text = (d / 'stacks' / s['file']).read_text(encoding='utf-8')
            samples.append(parse_dump(text, s['start'], s['end'], s.get('nonblocking', True)))
        return cls(d, _json(d / 'meta.json', {}), sorted(live), _jsonl(d / 'watchdog.jsonl'),
                   _jsonl(d / 'outages.jsonl'), _jsonl(d / 'runs.jsonl'),
                   _json(d / 'hits.json', {}).get('counts', {}), _json(d / 'window.json', {}),
                   _json(d / 'slowdisk.json', {}), samples)

    @property
    def quiet_outages(self):
        return [o for o in self.outages if o.get('kind') == 'quiet_owner']


# ---------------- U1 ----------------

def _bad(sample, stall_s):
    _t, rtt, ok = sample
    return (not ok) or rtt >= stall_s


def _events(samples, stall_s):
    """Group consecutive bad samples into (start, end) stall events."""
    events, cur = [], None
    for s in samples:
        if _bad(s, stall_s):
            end = s[0] + s[1]
            cur = [s[0], end] if cur is None else [cur[0], max(cur[1], end)]
        elif cur is not None:
            events.append(tuple(cur))
            cur = None
    if cur is not None:
        events.append(tuple(cur))
    return events


def _windows(rec, cfg):
    """Exclusion window per outage (any kind): the outage plus its own measured recovery grace."""
    windows, graces = [], []
    for o in rec.outages:
        start, end = o['start'], o['end']
        after = [s for s in rec.liveness if s[0] >= end]
        recovered = next((s[0] for s in after if not _bad(s, cfg.stall_s)), None)
        grace = None if recovered is None else recovered - end
        if grace is not None and grace <= cfg.max_grace_s:
            windows.append((start, recovered))
            graces.append(grace)
        else:
            windows.append((start, end))      # never recovered in time: what follows is a stall
            graces.append(None)
    return windows, graces


def _inside(t, windows):
    return any(a <= t < b for a, b in windows)


def _overlaps(ev, windows):
    return any(ev[0] < b and a <= ev[1] for a, b in windows)


def _profile_read_on_loop(sample, markers):
    loop = sample.loop_thread()
    if loop is None:
        return None
    hit = [f.function for f in loop.frames if f.function in markers]
    return [f.function for f in loop.frames] if hit else None


def _u1_preconditions(rec, cfg):
    reasons = []
    if not cfg.u1_control_fired:
        reasons.append('U1 positive control did not fire (or was not run)')
    short = [f'{site} {rec.hits.get(site, 0)} < {floor}' for site, floor in cfg.floors.items()
             if rec.hits.get(site, 0) < floor]
    if short:
        reasons.append('floors not met: ' + ', '.join(short))
    if rec.window.get('completed_turns', 0) < cfg.min_turns:
        reasons.append(f'floors not met: completed turns {rec.window.get("completed_turns", 0)} < {cfg.min_turns}')
    if rec.window.get('unpaused_hours', 0) < cfg.min_hours:
        reasons.append(f'unpaused hours {rec.window.get("unpaused_hours", 0)} < {cfg.min_hours}')
    if not rec.slowdisk.get('condition_met'):
        reasons.append('slow-disk condition not met')
    return reasons


def u1(rec: Record, cfg: EvalConfig, mode='deciding') -> Decision:
    windows, graces = _windows(rec, cfg)
    raw = _events(rec.liveness, cfg.stall_s)
    kept_samples = [s for s in rec.liveness if not _inside(s[0], windows)]
    events = _events(kept_samples, cfg.stall_s)
    wd = [w for w in rec.watchdog]
    wd_kept = [(w['t'] - WATCHDOG_SPAN_S, w['t']) for w in wd if not _inside(w['t'], windows)]
    excluded = sum(1 for e in raw if _overlaps(e, windows)) + (len(wd) - len(wd_kept))
    events, sample_excl = exclude_sample_overlaps(sorted(events + wd_kept), rec.stacks)
    with_stack, frames = 0, []
    for ev in events:
        for s in rec.stacks:
            if s.start <= ev[1] and ev[0] <= s.end:
                named = _profile_read_on_loop(s, cfg.profile_read_markers)
                if named:
                    with_stack += 1
                    frames.append(' > '.join(named))
                    break
    rule = 1 if with_stack >= 1 else (2 if len(events) >= 3 and cfg.diagnostic_failed is True else None)
    evidence = {'stall_events': len(events), 'stalls_with_stack_evidence': with_stack, 'rule': rule,
                'excluded_stalls': excluded, 'graces_s': graces, 'excluded_by_blocking_samples': sample_excl,
                'stack_frames': frames, 'diagnostic_failed': cfg.diagnostic_failed}
    if mode == 'control':
        return Decision('fired' if rule else 'not_fired', evidence=evidence)
    reasons = _u1_preconditions(rec, cfg)
    if reasons:
        return Decision('not_decided', reasons=reasons, evidence=evidence)
    return Decision('shows' if rule else 'does_not_show', evidence=evidence)


# ---------------- U2 ----------------

def _reason_class(reason):
    head = reason.split(':', 1)[0].strip()
    return head.rsplit('.', 1)[-1] or 'unknown'


RUNS_SCHEMA = 2
OLD_RUNS_REASON = 'runs.jsonl predates intended-park and adoptability observation (WRI-2753)'


def _card_later(run, i, runs) -> str:
    """What happened to a parked run's card afterwards: a later run completed, the card ended blocked, or none."""
    key = run.get('task_id') or run.get('card')
    if key is None:
        return 'none'

    def later(j, other):
        if (other.get('task_id') or other.get('card')) != key or j == i:
            return False
        a, b = run.get('started_at'), other.get('started_at')
        return b > a if a is not None and b is not None else j > i
    after = [other for j, other in enumerate(runs) if later(j, other)]
    if any(o.get('outcome') == 'completed' for o in after):
        return 'completed'
    if after and (after[-1].get('outcome') == 'blocked' or after[-1].get('booked_to_failures')):
        return 'blocked'
    return 'none'


def _parks(rec, outages):
    out = []
    for i, run in enumerate(rec.runs):
        if not run.get('intended_park'):
            continue
        o = outages.get(run.get('outage_id')) or {}
        out.append({'run_id': run['run_id'], 'card': run.get('card'), 'outage_id': run.get('outage_id'),
                    'outage_kind': o.get('kind'), 'park_kind': run.get('park_kind'),
                    'park_outage_id': run.get('park_outage_id'), 'card_later': _card_later(run, i, rec.runs)})
    return out


def u2(rec: Record, cfg: EvalConfig, mode='deciding') -> Decision:
    """U2 over the runs of quiet-owner outages.

    An intended park is excluded only when its park comes from the run's own outage
    (`park_outage_id == outage_id`). `RunTracker` attributes parks to stop-and-restart outages,
    and a run whose own outage is one is already dropped as `not_quiet_owner`, so in a record
    it writes no run is excluded as an intended park: a quiet-owner run parked by a later restart is judged by
    the rules with its park treated as unobserved. In deciding mode a run that would count
    (rule 1, 2 or 3) while its park, or for rule 3 its adoptability, is unobserved goes to
    `unobserved` instead and makes U2 "not decided". Every park is listed in `parks`.
    """
    table = B.load_budgets()
    ending = B.worker_ending(table)
    outages = {o['id']: o for o in rec.outages}
    excluded = {'u3_evidence': 0, 'intended_park': 0, 'pipe_close': 0, 'not_quiet_owner': 0}
    dup, lost, rule2, unattributed, unobserved = [], [], [], [], []
    counted = Counter()
    for run in rec.runs:
        o = outages.get(run.get('outage_id'))
        if o is None or o.get('kind') != 'quiet_owner':
            excluded['not_quiet_owner'] += 1
            continue
        if run.get('booked_to_failures'):
            excluded['u3_evidence'] += 1
            continue
        if run.get('intended_park') and run.get('park_outage_id') == run.get('outage_id'):
            excluded['intended_park'] += 1
            continue
        observed = run.get('observed') or {}
        park_unseen = not observed.get('park') or bool(run.get('intended_park'))
        adopt_unseen = not observed.get('adopt')
        reason = run.get('exit_reason')
        att = B.attribute(reason, run.get('log_context') or [], table=table) if reason else None
        if att == B.PIPE_CLOSE:
            excluded['pipe_close'] += 1
            continue
        dups = {k: v for k, v in Counter(run.get('call_ids') or []).items() if v > 1}
        lost_if_not_adoptable = bool(run.get('alive_at_owner_return') and run.get('outcome') != 'completed'
                                     and run.get('lost_after_15m'))
        is_lost = lost_if_not_adoptable and not run.get('adoptable')
        budget_hit = None
        if not (reason and att == B.UNATTRIBUTED and run.get('outcome') != 'completed') \
                and isinstance(att, B.Budget) and att.mark == 'worker-ending' and run.get('worker_alive_at_start'):
            if mode == 'control' or o['duration_s'] < att.seconds:
                budget_hit = att
        why = []
        if park_unseen and (dups or is_lost or budget_hit or (adopt_unseen and lost_if_not_adoptable)):
            why.append('park')
        if adopt_unseen and lost_if_not_adoptable:
            why.append('adopt')
        if why and mode != 'control':
            unobserved.append({'run_id': run['run_id'], 'unobserved': why,
                               'park_outage_id': run.get('park_outage_id')})
            continue
        if dups:
            dup.append({'run_id': run['run_id'], 'call_ids': dups})
        if is_lost:
            lost.append({'run_id': run['run_id'], 'outcome': run.get('outcome')})
        if reason and att == B.UNATTRIBUTED and run.get('outcome') != 'completed':
            unattributed.append({'run_id': run['run_id'], 'reason_class': _reason_class(reason)})
        elif budget_hit is not None:
            counted[budget_hit.name] += 1
            rule2.append({'run_id': run['run_id'], 'budget': budget_hit.name, 'budget_s': budget_hit.seconds,
                          'outage_s': o['duration_s'], 'reason': reason})

    quiet = rec.quiet_outages
    per_budget, reasons = [], []
    for b in ending:
        n = sum(1 for o in quiet if o['duration_s'] < b.seconds)
        row = {'budget': b.name, 'budget_s': b.seconds, 'eligible_n': n, 'counted': counted[b.name],
               'bound': (3 / n) if n else None}
        if mode == 'control':
            row['result'] = 'control'
        elif n < cfg.min_quiet_outages:
            row['result'] = 'not_decided'
            reasons.append(f'budget {b.name} ({b.seconds:.0f} s): {n} eligible quiet-owner outages, '
                           f'floor {cfg.min_quiet_outages}')
        else:
            row['result'] = 'shows' if counted[b.name] else 'does_not_show'
        per_budget.append(row)

    evidence = {'rule1_duplicates': dup, 'rule2_exits': rule2, 'rule3_lost': lost, 'unattributed': unattributed,
                'excluded': excluded, 'unobserved': unobserved, 'parks': _parks(rec, outages),
                'quiet_outages': len(quiet),
                'stop_restart_outages': sum(1 for o in rec.outages if o.get('kind') == 'stop_restart')}
    if mode == 'control':
        return Decision('fired' if rule2 else 'not_fired', per_budget, [], evidence)
    if unobserved:
        names = ', '.join(u['run_id'] for u in unobserved[:10]) + (' …' if len(unobserved) > 10 else '')
        reasons.insert(0, f'{len(unobserved)} run(s) that would count have an unobserved park or adoptability: '
                          f'{names}')
    if (rec.window.get('runs_schema') or 0) < RUNS_SCHEMA:
        reasons.insert(0, OLD_RUNS_REASON)
    if not cfg.u2_control_fired:
        reasons.insert(0, 'U2 positive control did not fire (or was not run)')
    if len(quiet) < cfg.min_quiet_outages:
        reasons.insert(0, f'{len(quiet)} quiet-owner outages, floor {cfg.min_quiet_outages}')
    if reasons:
        return Decision('not_decided', per_budget, reasons, evidence)
    shows = dup or lost or any(counted.values())
    return Decision('shows' if shows else 'does_not_show', per_budget, [], evidence)


# ---------------- decide ----------------

class DecideRefused(Exception):
    exit_code = 2


def decide(record_dir, mode, controls=None) -> dict:
    rec = Record.load(record_dir)
    role = rec.meta.get('role', 'unlabelled')
    if mode == 'deciding' and role not in DECIDING_ROLES:
        raise DecideRefused(f'record image role is {role!r}; deciding mode accepts only {DECIDING_ROLES} '
                            '(control images never score a deciding run)')
    cfg = EvalConfig(**(controls or {}))
    out = {'mode': mode, 'role': role, 'image_id': rec.meta.get('image_id'),
           'u1': u1(rec, cfg, mode).to_dict(), 'u2': u2(rec, cfg, mode).to_dict()}
    tmp = Path(record_dir) / 'decision.json.tmp'
    tmp.write_text(json.dumps(out, indent=2, sort_keys=True, default=str) + '\n', encoding='utf-8')
    tmp.replace(Path(record_dir) / 'decision.json')
    return out
