"""Pytest plugin: host tests run only with HTI_HOST_TESTS=1, behind preflight and the live guard.

Without the variable every `host` test is skipped (the report lists them). With it,
a session fixture runs `hti preflight` on HTI_RUN_CONFIG and fails every host test
if preflight does not pass. The live-health guard runs for the whole session. Its events
go to a GateControl: a pause or abort stops every LoadGen and ends every quiet-owner
outage that host tests registered, and any pause or abort during a test fails that
test, even when the guard resumed before the test ended.
"""
from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path

import pytest


def _default_preflight(cfg):
    from .preflight import preflight
    ok, reasons, _ = preflight(cfg)
    return ok, reasons


def _default_guard(cfg, on_event):
    from .guard import GuardSession
    return GuardSession.for_config(cfg, on_event=on_event)


PREFLIGHT = _default_preflight
GUARD_FACTORY = _default_guard


class _Fanout:
    """Calls `method` on every registered object; keeps going past errors and raises the first."""

    def __init__(self, method):
        self.method, self.items = method, []

    def __call__(self):
        errors = []
        for obj in list(self.items):
            try:
                getattr(obj, self.method)()
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise errors[0]


class _NoScheduler:
    def stop_scheduling(self):
        pass

    def resume_scheduling(self):
        pass


class GateClosed(Exception):
    """Raised by GateControl.register while the guard is paused or after it aborted."""


class _Teardowns:
    """Calls every registered teardown with `purge`; keeps going past errors and raises the first."""

    def __init__(self):
        self.items = []

    def __call__(self, purge):
        errors = []
        for fn in list(self.items):
            try:
                fn(purge=purge)
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise errors[0]


class GateControl:
    """Drives a RunControl from the session guard: pause and abort stop registered load and outages.

    On any abort it also runs every registered teardown (each host test registers the
    `hti stop` of the runs it launched), so an abort stops every run a host test registered.
    A teardown is called as `teardown(purge=...)`: an abort that asks for a purge (a disk
    abort) passes `purge=True`, and the run's teardown then runs `hti stop --purge`.
    Registration is refused while the guard is paused or after it aborted. One lock covers
    `register`, `check` and `on_event`, so an event and a registration never interleave.
    """

    def __init__(self):
        from .runcontrol import RunControl
        self.events: list[dict] = []
        self._loads, self._owners = _Fanout('stop'), _Fanout('end_now')
        self._teardowns = _Teardowns()
        self._listeners: list = []
        self._lock = threading.RLock()
        record = type('Record', (), {'write': lambda _self, entry: self.events.append(entry)})()
        self.run = RunControl(_NoScheduler(), type('L', (), {'stop': lambda _s: self._loads()})(),
                              type('O', (), {'end_now': lambda _s: self._owners()})(), record,
                              purge=lambda reason: self._teardowns(purge=True),
                              teardown=lambda reason: self._teardowns(purge=False))

    def check(self):
        """Raise GateClosed while the guard is paused or after it aborted."""
        with self._lock:
            if self.run.aborted:
                raise GateClosed('the live-health guard aborted; nothing new may start')
            if self.run.paused:
                raise GateClosed('the live-health guard is paused; nothing new may start')

    def register(self, loadgen=None, quiet_owner=None, teardown=None, listener=None):
        with self._lock:
            self.check()
            if loadgen is not None:
                self._loads.items.append(loadgen)
            if quiet_owner is not None:
                self._owners.items.append(quiet_owner)
            if teardown is not None:
                self._teardowns.items.append(teardown)
            if listener is not None:
                self._listeners.append(listener)
            try:
                self.check()        # an event that landed during the append undoes it
            except GateClosed:
                self.unregister(loadgen, quiet_owner, teardown, listener)
                raise

    def unregister(self, loadgen=None, quiet_owner=None, teardown=None, listener=None):
        with self._lock:
            if loadgen in self._loads.items:
                self._loads.items.remove(loadgen)
            if quiet_owner in self._owners.items:
                self._owners.items.remove(quiet_owner)
            if teardown is not None:
                self._teardowns.items = [fn for fn in self._teardowns.items if fn is not teardown]
            if listener in self._listeners:
                self._listeners.remove(listener)

    def on_event(self, ev):
        """Apply the event, then pass it to every registered listener (a window run under the gate)."""
        with self._lock:
            self._on_event(ev)

    def _on_event(self, ev):
        try:
            if ev.kind == 'resume' and self.run.aborted:
                self.events.append({'event': 'resume', 'reason': ev.reason, 't': ev.t})
                return
            self.run.apply([ev])
        finally:
            errors = []
            for listener in list(self._listeners):
                try:
                    listener(ev)
                except Exception as exc:  # every listener hears the event; the first failure is raised
                    errors.append(exc)
            if errors:
                raise errors[0]

    def bad_events_since(self, index):
        return [e for e in self.events[index:] if e['event'] in ('pause', 'abort')]


@dataclass
class HostGate:
    config: object
    guard: object
    control: GateControl = field(default_factory=GateControl)
    pin_clone: Path = Path(os.environ.get('HTI_PIN_CLONE', str(Path.home() / 'code' / 'hermes-agent-upstream')))
    pin_image: str = os.environ.get('HTI_PIN_IMAGE', 'hti-pin:v0.23.6')
    session_id: str = field(default_factory=lambda: 'host-' + os.urandom(3).hex())

    def check(self):
        self.control.check()

    def register(self, **kw):
        self.control.register(**kw)

    def unregister(self, **kw):
        self.control.unregister(**kw)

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
    control = GateControl()
    guard = GUARD_FACTORY(cfg, control.on_event)
    guard.start()
    try:
        yield HostGate(cfg, guard, control)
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
    request.node._hti_events_from = len(gate.control.events)
    yield


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    gate = getattr(item, '_hti_gate', None)
    if gate is None or report.when != 'call' or report.failed:
        return
    seen = gate.control.bad_events_since(getattr(item, '_hti_events_from', 0))
    reason = '; '.join(f"{e['event']}: {e['reason']}" for e in seen) or gate.guard.pause_reason()
    if reason:
        report.outcome = 'failed'
        report.longrepr = f'host gate: live-health guard paused during the test: {reason}'
