"""Observation record under <root>/<run-id>/record/."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path


def record_dir(root, run_id) -> Path:
    return Path(root) / run_id / 'record'


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(obj, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    os.replace(tmp, path)


def append_jsonl(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'a', encoding='utf-8') as fh:
        fh.write(json.dumps(obj, sort_keys=True) + '\n')


def image_role(image_inspect: dict | None) -> str:
    labels = ((image_inspect or {}).get('Config') or {}).get('Labels') or {}
    return labels.get('hti.role') or 'unlabelled'


def write_meta(root, run_id, *, image_tag, image_inspect, extra=None) -> dict:
    meta = {
        'run_id': run_id,
        'image_tag': image_tag,
        'image_id': (image_inspect or {}).get('Id'),
        'role': image_role(image_inspect),
        **(extra or {}),
    }
    write_json(record_dir(root, run_id) / 'meta.json', meta)
    return meta


def read_meta(record: Path) -> dict:
    return json.loads((Path(record) / 'meta.json').read_text(encoding='utf-8'))


class JsonlRecord:
    """Append-only record file, for outages.jsonl, guard.jsonl and runs.jsonl."""

    def __init__(self, path):
        self.path = Path(path)

    def write(self, row):
        append_jsonl(self.path, row)


class LivenessProbe:
    """Calls a cheap gateway endpoint once a second and records the round trip (liveness.csv)."""

    def __init__(self, path, probe, clock=None, sleep=None):
        import time
        self.path = Path(path)
        self.probe = probe
        self.clock = clock or time.monotonic
        self.sleep = sleep or time.sleep

    def run(self, count=None, stop=None):
        new = not self.path.exists()
        with open(self.path, 'a', encoding='utf-8') as fh:
            if new:
                fh.write('t,rtt_s,ok\n')
            i = 0
            while (count is None or i < count) and not (stop and stop.is_set()):
                t0 = self.clock()
                try:
                    ok = bool(self.probe())
                except Exception:  # no answer is a failed sample, not a crash of the observer
                    ok = False
                rtt = self.clock() - t0
                fh.write(f'{_num(t0)},{_num(rtt)},{1 if ok else 0}\n')
                fh.flush()
                i += 1
                self.sleep(max(0.0, 1.0 - rtt))


def _num(x: float) -> str:
    return repr(round(x, 3))


_EXC_LINE = re.compile(r'^[\w.]*(Error|Exception|Timeout|Interrupt|Exit)\b(: .*)?$')


def _last_exception_line(text):
    for line in reversed((text or '').splitlines()):
        line = line.strip()
        if _EXC_LINE.match(line):
            return line
    return ''


def failure_source(worker_log=None, submitter_stderr=None):
    """(where, exit reason line) for a run that did not complete; the worker log wins."""
    reason = _last_exception_line(worker_log)
    if reason:
        return 'managed-worker.log', reason
    reason = _last_exception_line(submitter_stderr)
    if reason:
        return 'submitter stderr', reason
    return 'none', ''


def duplicate_call_ids(path) -> dict:
    """Call IDs that appear more than once in the side-effect counter file (work that ran twice)."""
    from collections import Counter
    p = Path(path)
    if not p.exists():
        return {}
    counts = Counter(line.strip() for line in p.read_text(encoding='utf-8').splitlines() if line.strip())
    return {k: v for k, v in counts.items() if v > 1}
