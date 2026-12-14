"""OPS-616: the Desktop cron ticker's startup pass honors the same ``profile_gate`` as every cycle.

Through the real ``_start_desktop_cron_ticker`` -> ``InProcessCronScheduler`` loop and the real
``cron.scheduler.tick``. Only gateway ownership, profile enumeration and log routing are stubbed.
A gateway-owned store must see no startup recovery, no heartbeat and no "ticked here" registration.
"""

from pathlib import Path
import threading

import pytest

import hermes_cli.web_server as ws

_PROFILE_NAMES = ("default", "a", "b")


class _OwnedWorld:
    """Three profile homes under tmp, a mutable ``owned`` map standing in for live gateways, and
    recorders for every write the startup pass could make into a gateway-owned store."""

    def __init__(self, monkeypatch, tmp_path):
        import cron.executions as ex
        import cron.jobs as jobs
        import cron.scheduler as cs
        import cron.scheduler_ownership as ownership
        import cron.scheduler_provider as sp
        import gateway.run_sessions_only as rso
        import hermes_cli.profiles as profiles_mod
        import hermes_cli.profiles_run_elsewhere as elsewhere
        import hermes_constants
        import hermes_logging

        self.root = tmp_path / "world"
        self.homes = []
        for name in _PROFILE_NAMES:
            home = self.root / name
            (home / "cron").mkdir(parents=True)
            self.homes.append((name, home))
        self.owned = {name: True for name in _PROFILE_NAMES}
        self.phase = "startup"
        self.recovered = []  # (phase, profile) for every recover_interrupted_executions call
        self.ticks = []
        self.beats = []  # profile of every record_ticker_heartbeat call
        self.registered = []  # every register_ticked_homes argument, as a list of profile names
        self.sp, self.ex, self.hermes_constants = sp, ex, hermes_constants

        monkeypatch.setattr(profiles_mod, "profiles_to_serve", lambda multiplex=False: list(self.homes))
        monkeypatch.setattr(profiles_mod, "_check_gateway_running", lambda home: self.owned[Path(home).name])
        monkeypatch.setattr(profiles_mod, "_served_by_running_multiplexer", lambda name: False)
        monkeypatch.setattr(rso, "owner_is_sessions_only", lambda *_a, **_k: False)
        monkeypatch.setattr(elsewhere, "run_elsewhere_for_home", lambda home: None)
        monkeypatch.setattr(sp, "resolve_cron_scheduler", sp.InProcessCronScheduler)
        monkeypatch.setattr(hermes_logging, "enable_profile_log_routing", lambda _homes: None)

        real_recover = ex.recover_interrupted_executions

        def _recover():
            self.recovered.append((self.phase, self._current()))
            return real_recover()

        monkeypatch.setattr(ex, "recover_interrupted_executions", _recover)

        real_beat = jobs.record_ticker_heartbeat

        def _beat(*args, **kwargs):
            self.beats.append(self._current())
            return real_beat(*args, **kwargs)

        monkeypatch.setattr(jobs, "record_ticker_heartbeat", _beat)

        real_tick = cs.tick  # call THROUGH to the real tick: it owns the dead-owner reap

        def _tick(**kwargs):
            self.phase = "tick"
            self.ticks.append(self._current())
            return real_tick(**kwargs)

        monkeypatch.setattr(cs, "tick", _tick)

        def _register(homes):
            self.registered.append([Path(h).name for h in homes])

        monkeypatch.setattr(ownership, "register_ticked_homes", _register)

    def _current(self):
        return Path(str(self.hermes_constants.get_hermes_home())).name

    def seed_dead_owner_rows(self):
        """One ``claimed`` execution per home, owned by a process that is not running."""
        self.row_ids = {}
        for name, home in self.homes:
            with self.sp._profile_cron_scope(home):
                rec = self.ex.create_execution("job-" + name, source="ops616")
                with self.ex._transaction() as conn:
                    conn.execute(
                        "UPDATE executions SET process_id='deadbeef', pid=999999, "
                        "process_started_at=1 WHERE id=?", (rec["id"],))
                self.row_ids[name] = rec["id"]

    def row_status(self, name):
        home = dict(self.homes)[name]
        with self.sp._profile_cron_scope(home):
            with self.ex._transaction() as conn:
                return conn.execute(
                    "SELECT status FROM executions WHERE id=?", (self.row_ids[name],)).fetchone()[0]

    def heartbeat_files(self):
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*ticker_heartbeat*"))

    def run(self, cycles, before_cycle=None):
        """Drive ``cycles`` real scheduler cycles; ``before_cycle(n)`` runs after cycle n."""
        stop = threading.Event()
        waits = {"n": 0}

        def _wait(_timeout):
            waits["n"] += 1
            if waits["n"] >= cycles:
                stop.set()
            elif before_cycle is not None:
                before_cycle(waits["n"])
            return stop.is_set()

        stop.wait = _wait
        ws._start_desktop_cron_ticker(stop, interval=0)


@pytest.fixture()
def world(monkeypatch, tmp_path):
    return _OwnedWorld(monkeypatch, tmp_path)


def test_gateway_owned_profiles_get_no_startup_recovery_heartbeat_or_registration(world):
    """T1: three profiles, all owned by a gateway. Neither the startup pass nor the cycle may tick,
    recover, heartbeat or register any of them. RED on base: the startup pass recovers and
    heartbeats all three (the tick count part is green on base)."""
    world.seed_dead_owner_rows()

    world.run(cycles=2)

    assert world.ticks == []
    assert world.recovered == []
    assert world.beats == []
    assert world.heartbeat_files() == []
    # Every register_ticked_homes call, startup and per cycle, got the empty set (kills a mutant
    # that still registers the initial homes).
    assert world.registered, "register_ticked_homes was never called"
    assert all(call == [] for call in world.registered), world.registered
    assert {n: world.row_status(n) for n in _PROFILE_NAMES} == {n: "claimed" for n in _PROFILE_NAMES}


def test_freed_profile_is_ticked_and_reaped_on_its_first_cycle_only(world):
    """T2: the gateway releases ``a`` between cycles. Only ``a`` ticks and heartbeats; its
    dead-owner claim is recovered once, from the REAL tick's reap, not from a startup pass; the
    still-owned profiles keep their ``claimed`` rows."""
    world.seed_dead_owner_rows()

    def _release_a(_after_cycle):
        world.owned["a"] = False

    world.run(cycles=2, before_cycle=_release_a)

    assert world.ticks == ["a"]
    assert world.recovered == [("tick", "a")]
    assert world.beats == ["a"]
    assert world.row_status("a") == "unknown"
    assert world.row_status("default") == "claimed"
    assert world.row_status("b") == "claimed"
    assert world.registered[0] == [] and world.registered[-1] == ["a"]
