"""Budget table and exit-reason map at the pin (source reads, re-checked by tests).

`attribute` names the one budget that ended a worker, from its exit reason and the
log lines around it. Unknown reasons are "unattributed": reported, never counted.
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / 'budgets'
TABLE = HERE / 'v0.23.6.toml'
REASONS = HERE / 'v0.23.6-reasons.toml'
UNATTRIBUTED = 'unattributed'
PIPE_CLOSE = 'pipe_close'


@dataclass(frozen=True)
class Budget:
    name: str
    seconds: float
    mark: str
    sources: tuple = ()
    note: str = ''


@dataclass(frozen=True)
class Reason:
    match: str
    budget: str
    source: dict = field(default_factory=dict, hash=False, compare=False)
    budget_after_resend: str | None = None
    resend_marker: str | None = None
    resend_source: dict | None = field(default=None, hash=False, compare=False)


def load_budgets(path=TABLE) -> list[Budget]:
    data = tomllib.loads(Path(path).read_text(encoding='utf-8'))
    return [Budget(b['name'], float(b['seconds']), b['mark'], tuple(b.get('sources', ())), b.get('note', ''))
            for b in data['budget']]


def load_reason_map(path=REASONS) -> list[Reason]:
    data = tomllib.loads(Path(path).read_text(encoding='utf-8'))
    return [Reason(r['match'], r['budget'], r.get('source', {}), r.get('budget_after_resend'),
                   r.get('resend_marker'), r.get('resend_source')) for r in data['reason']]


def worker_ending(table=None) -> list[Budget]:
    return [b for b in (table or load_budgets()) if b.mark == 'worker-ending']


def by_name(table=None) -> dict:
    return {b.name: b for b in (table or load_budgets())}


def verify(table, reasons, read_source) -> list[str]:
    """Problems where a recorded file:line no longer holds the recorded text at the pin."""
    problems, cache = [], {}

    def check(src, what):
        f, line, text = src['file'], int(src['line']), src['text']
        if f not in cache:
            cache[f] = read_source(f).splitlines()
        lines = cache[f]
        got = lines[line - 1] if 0 < line <= len(lines) else ''
        if text not in got:
            problems.append(f'{what}: {f}:{line} does not contain {text!r} (has {got.strip()[:120]!r})')

    for b in table:
        for src in b.sources:
            check(src, f'budget {b.name}')
    for r in reasons:
        check(r.source, f'reason {r.match}')
        if r.resend_source:
            check(r.resend_source, f'reason {r.match} resend marker')
    return problems


def attribute(exit_reason, log_context, reasons=None, table=None):
    """The Budget that ended the worker, 'pipe_close', or 'unattributed'."""
    if not exit_reason:
        return UNATTRIBUTED
    reasons = reasons or load_reason_map()
    names = by_name(table)
    for r in reasons:
        if r.match in exit_reason:
            name = r.budget
            if r.resend_marker and any(r.resend_marker in line for line in (log_context or [])):
                name = r.budget_after_resend
            if name == PIPE_CLOSE:
                return PIPE_CLOSE
            return names[name]
    return UNATTRIBUTED


def durations_report(durations, table=None) -> list[dict]:
    """For each worker-ending budget and each planned outage duration: does the outage exceed it?"""
    return [{'budget': b.name, 'budget_s': b.seconds, 'duration': d, 'exceeds': d >= b.seconds}
            for b in worker_ending(table) for d in durations]
