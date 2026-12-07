"""Builds fixture observation records on disk for the evaluator tests."""
from __future__ import annotations

import json
from pathlib import Path


class RecordKit:
    def __init__(self, root: Path, role='pin'):
        self.dir = Path(root) / 'record'
        self.dir.mkdir(parents=True, exist_ok=True)
        self.meta = {'run_id': 'R', 'image_tag': 'hti-pin:v0.23.6', 'image_id': 'sha256:p', 'role': role}
        self.liveness = []
        self.watchdog = []
        self.outages = []
        self.runs = []
        self.stacks = []
        self.hits = {}
        self.window = {'unpaused_hours': 72.0, 'completed_turns': 2000, 'runs_schema': 2}
        self.slowdisk = {'condition_met': True, 'p99_ms': 140.0}

    def healthy(self, start, end, rtt=0.05):
        for t in range(int(start), int(end)):
            self.liveness.append((float(t), rtt, 1))
        return self

    def stall(self, start, end, rtt=6.0):
        for t in range(int(start), int(end)):
            self.liveness.append((float(t), rtt, 1))
        return self

    def down(self, start, end):
        for t in range(int(start), int(end)):
            self.liveness.append((float(t), 10.0, 0))
        return self

    def outage(self, start, duration, kind='quiet_owner'):
        oid = f'o{len(self.outages) + 1}'
        self.outages.append({'id': oid, 'kind': kind, 'start': float(start), 'end': float(start + duration),
                             'duration_s': float(duration), 'counts_for_u2': kind == 'quiet_owner'})
        return oid

    def stack(self, start, end, loop_frames, nonblocking=True):
        name = f'stack-{len(self.stacks)}.txt'
        frames = '\n'.join(f'    {f} (gateway/x.py:1)' for f in loop_frames)
        text = ('Process 70: python -m hermes_cli.main gateway run\n\n'
                'Thread 70 (active): "MainThread"\n' + frames + '\n'
                '    _run_once (asyncio/base_events.py:1987)\n    run_forever (asyncio/base_events.py:641)\n')
        (self.dir / 'stacks').mkdir(exist_ok=True)
        (self.dir / 'stacks' / name).write_text(text)
        self.stacks.append({'file': name, 'start': start, 'end': end, 'nonblocking': nonblocking})

    def run(self, outage_id, **kw):
        row = {'run_id': f'r{len(self.runs) + 1}', 'profile': 'p', 'outage_id': outage_id,
               'outcome': 'completed', 'exit_reason': None, 'log_context': [], 'worker_alive_at_start': True,
               'alive_at_owner_return': True, 'booked_to_failures': False, 'intended_park': False,
               'adoptable': False, 'lost_after_15m': False, 'call_ids': [],
               'observed': {'park': True, 'adopt': True}}
        row.update(kw)
        self.runs.append(row)
        return row

    def floors_met(self):
        self.hits = {'hosted_rpc': 10_000, 'websocket': 1_000, 'cron_submit': 500, 'cron_delivery': 500,
                     'api_turn_recovery': 20}
        return self

    def save(self) -> Path:
        d = self.dir
        (d / 'meta.json').write_text(json.dumps(self.meta))
        (d / 'liveness.csv').write_text('t,rtt_s,ok\n' + ''.join(f'{t},{r},{o}\n' for t, r, o in self.liveness))
        (d / 'watchdog.jsonl').write_text(''.join(json.dumps(w) + '\n' for w in self.watchdog))
        (d / 'outages.jsonl').write_text(''.join(json.dumps(o) + '\n' for o in self.outages))
        (d / 'runs.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in self.runs))
        (d / 'hits.json').write_text(json.dumps({'counts': self.hits}))
        (d / 'window.json').write_text(json.dumps(self.window))
        (d / 'slowdisk.json').write_text(json.dumps(self.slowdisk))
        (d / 'stacks').mkdir(exist_ok=True)
        (d / 'stacks' / 'index.jsonl').write_text(''.join(json.dumps(s) + '\n' for s in self.stacks))
        return d
