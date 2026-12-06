"""Control images for the positive controls (S5a). Built locally, labelled hti.role=control,
never pushed and never on any branch.

- u1: a fixed delay inside the on-loop profile config read of the hosted-RPC create path,
  set at launch through HTI_U1_DELAY_S: twice the U1 stall threshold must fire, half must not.
- u2: OWNER_WAIT_S lowered from 180 s to 30 s, below the 60 s quiet-owner outage.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from .images import PIN_TAG

CONTROLS = Path(__file__).resolve().parent.parent / 'controls'
PATCHES = {'u1': CONTROLS / 'u1-delay.patch', 'u2': CONTROLS / 'u2-owner-wait.patch'}
PATCHED_FILES = {'u1': 'gateway/session_hosted_rpc.py', 'u2': 'hermes_cli/kanban_worker_client.py'}


class PatchFailed(Exception):
    exit_code = 1


def control_tag(which) -> str:
    if which not in PATCHES:
        raise ValueError(f'unknown control {which!r}')
    return f'hti-control-{which}:{PIN_TAG}'


def apply_patch(which, src) -> None:
    """Apply one control patch to an exported pin tree; refuse if it does not apply cleanly."""
    patch = PATCHES[which]
    for extra in (['--dry-run'], []):
        res = subprocess.run(['patch', '-p1', '--forward', '--batch', '--silent', *extra, '-d', str(src),
                              '-i', str(patch)], capture_output=True, text=True)
        if res.returncode != 0:
            raise PatchFailed(f'{patch.name} does not apply: {(res.stdout + res.stderr).strip()[:300]}')


def control_delays(threshold_s) -> tuple[float, float]:
    """(delay that must fire, delay that must not): twice and half the U1 stall threshold."""
    return 2 * threshold_s, threshold_s / 2


def launch_env(which, kind, threshold_s=5.0) -> dict:
    if which == 'u1':
        fire, below = control_delays(threshold_s)
        return {'HTI_U1_DELAY_S': str(fire if kind == 'fire' else below)}
    return {}


KINDS = {('u1', 'fire'), ('u1', 'below'), ('u2', 'fire')}
# Starting values chosen here, not measured: re-check them in the first host run.
U1_WINDOW_S = 30 * 60
U1_DRIVE_EVERY_S = 5.0
U2_WINDOW_S = 60 * 60
U2_OUTAGE_S = 60.0              # above the control's 30 s OWNER_WAIT_S
U2_FIRST_OUTAGE_S = 300.0
U2_OUTAGE_EVERY_S = 600.0
U2_CARD_EVERY_S = 20.0
MAX_WINDOW_S = 2 * 3600         # host acceptance: each control run is at most 2 h (plan Task 11)


def _profiles(run, n=3):
    named = [p for p in run.profiles if p != 'root']
    return (named or list(run.profiles))[:n]


def run_positive_control(gate, which, kind, *, window_s=None, threshold_s=5.0, pin_run=None,
                         window_factory=None, decide_fn=None):
    """Host (Task 11): run one positive control on its control image and decide it in control mode.

    u1: hosted-RPC drives on three profiles every 5 s, liveness once a second and stack samples
    every 30 s; the image delays the profile config read by twice (fire) or half (below) the
    stall threshold. u2: slow Kanban cards on three profiles and 60 s quiet-owner outages,
    once the outage gate sees three turns in flight on three profiles.
    Returns the decision; the record is kept under <root>/evidence/<run-id>/ by PinRun.
    """
    if (which, kind) not in KINDS:
        raise ValueError(f'unknown control kind {which}/{kind}; known: {sorted(KINDS)}')
    from . import evaluate, inject, pin
    from . import window as W
    from .drivers import Driver, HitCounter
    pin_run = pin_run or pin.PinRun
    window_factory = window_factory or W.WindowRun
    decide_fn = decide_fn or evaluate.decide
    duration = window_s or (U1_WINDOW_S if which == 'u1' else U2_WINDOW_S)
    if duration > MAX_WINDOW_S:
        raise ValueError('a control run is bounded at 2 h')
    model = 'hti-card-slow' if which == 'u2' else 'hti-text'
    with pin_run(gate, f'control-{which}-{kind}', image=control_tag(which), control=True,
                 extra_env=launch_env(which, kind, threshold_s), model=model) as run:
        holder = {}
        counter = HitCounter()
        common = dict(
            docker=run.docker, counter=counter, liveness_probe=lambda: run.health('root') == 200,
            guard_factory=lambda on_event: pin.GateGuard(
                gate, on_event, teardown=lambda purge: holder['w'].request_stop('host gate abort', purge=purge)))
        if which == 'u1':
            rpc = pin.WsRpc(run.docker, run.run_id, 'session.create', params=pin.hosted_rpc_params)
            kw = dict(drivers=[(Driver('hosted_rpc', rpc, _profiles(run), counter), U1_DRIVE_EVERY_S)],
                      stack_sampler=run.stack_sampler() if gate.config.stacks_image else None,
                      stack_every_s=30.0)
        else:
            sub = pin.KanbanSubmitter(run.docker, run.run_id, model=model)
            marker = Path(run.cfg.root) / run.run_id / 'owner-stopped.json'
            last = duration - U2_OUTAGE_S - 300.0
            at = [U2_FIRST_OUTAGE_S + i * U2_OUTAGE_EVERY_S
                  for i in range(int((last - U2_FIRST_OUTAGE_S) // U2_OUTAGE_EVERY_S) + 1)]
            kw = dict(drivers=[(Driver('kanban_card', sub, _profiles(run), counter), U2_CARD_EVERY_S)],
                      outages=[W.OutageSpec(t, 'quiet_owner', U2_OUTAGE_S) for t in at],
                      make_outage=lambda spec, record: inject.QuietOwner(
                          run.docker, run.container, run.owner_pid, record, marker,
                          ready=lambda: inject.gate_ready(sub.in_flight())),
                      runs_source=sub.snapshots)
        w = window_factory(run.cfg, run.run_id, **common, **kw)
        holder['w'] = w
        w.run(duration)
        return decide_fn(run.record, 'control', None)
