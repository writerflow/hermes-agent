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


def run_positive_control(gate, which, kind):
    raise NotImplementedError('needs the control images and a running test install (Task 11 host tests)')
