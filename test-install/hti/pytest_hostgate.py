"""Pytest plugin: host tests run only with HTI_HOST_TESTS=1, behind preflight and the live guard.

Without the variable every `host` test is skipped (the report lists them). With it,
a session fixture runs `hti preflight` on HTI_RUN_CONFIG and fails every host test
if preflight does not pass; the live-health guard runs for the whole session and a
pause during a host test fails that test.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import pytest


def _default_preflight(cfg):
    from .preflight import preflight
    ok, reasons, _ = preflight(cfg)
    return ok, reasons


def _default_guard(cfg):
    from .guard import GuardSession
    return GuardSession.for_config(cfg)


PREFLIGHT = _default_preflight
GUARD_FACTORY = _default_guard


@dataclass
class HostGate:
    config: object
    guard: object
    pin_clone: Path = Path(os.environ.get('HTI_PIN_CLONE', str(Path.home() / 'code' / 'hermes-agent-upstream')))
    pin_image: str = os.environ.get('HTI_PIN_IMAGE', 'hti-pin:v0.23.6')
    session_id: str = field(default_factory=lambda: 'host-' + os.urandom(3).hex())

    def run_id(self, name):
        return f'{self.session_id}-{re.sub(r"[^A-Za-z0-9_.-]", "-", name)}'


def pytest_collection_modifyitems(config, items):
    if os.environ.get('HTI_HOST_TESTS') == '1':
        return
    skip = pytest.mark.skip(reason='host test: set HTI_HOST_TESTS=1 and HTI_RUN_CONFIG to run it')
    for item in items:
        if 'host' in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope='session')
def host_gate():
    from . import config as hti_config
    path = os.environ.get('HTI_RUN_CONFIG')
    if not path:
        pytest.fail('host gate: HTI_RUN_CONFIG is not set', pytrace=False)
    try:
        cfg = hti_config.load(path)
    except hti_config.ConfigError as exc:
        pytest.fail(f'host gate: {exc}', pytrace=False)
    ok, reasons = PREFLIGHT(cfg)
    if not ok:
        pytest.fail('host gate: preflight refused: ' + '; '.join(reasons), pytrace=False)
    guard = GUARD_FACTORY(cfg)
    guard.start()
    try:
        yield HostGate(cfg, guard)
    finally:
        guard.stop()


@pytest.fixture(autouse=True)
def _host_gate_for_host_tests(request):
    if 'host' not in request.keywords:
        yield
        return
    gate = request.getfixturevalue('host_gate')
    before = gate.guard.pause_reason()
    if before:
        pytest.fail(f'host gate: guard paused before the test: {before}', pytrace=False)
    request.node._hti_gate = gate
    yield


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    gate = getattr(item, '_hti_gate', None)
    if gate is None or report.when != 'call' or report.failed:
        return
    reason = gate.guard.pause_reason()
    if reason:
        report.outcome = 'failed'
        report.longrepr = f'host gate: live-health guard paused during the test: {reason}'
