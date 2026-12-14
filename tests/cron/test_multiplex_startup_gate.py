"""OPS-616: the multiplex ticker's startup pass shares one gate helper with the per-cycle loop.

T3: the startup log counts come from the helper's own result (one gate call per home per pass, no
second probe for the log). Gateway test: the gateway passes ``_cron_profile_gate`` too, so its
startup pass is unchanged for homes it owns and now skips a home whose OWN gateway is alive.
"""

import logging
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

_NAMES = ("a", "b", "c")


def _homes(tmp_path):
    out = []
    for name in _NAMES:
        home = tmp_path / name
        (home / "cron").mkdir(parents=True)
        out.append((name, home))
    return out


def _run_one_cycle(provider, homes, gate):
    stop = threading.Event()
    stop.wait = lambda _timeout: stop.set() or True  # exactly one cycle, no wall-clock wait
    provider.start(stop, interval=0, profile_homes=homes, profile_gate=gate)


@pytest.fixture()
def quiet_world(monkeypatch):
    """Real loop with ``tick`` replaced by a recorder; recovery/heartbeat/registration recorded."""
    import cron.executions as ex
    import cron.jobs as jobs
    import cron.scheduler as cs
    import cron.scheduler_ownership as ownership
    import hermes_constants

    rec = SimpleNamespace(ticks=[], recovered=[], beats=[], registered=[])

    def current():
        return Path(str(hermes_constants.get_hermes_home())).name

    monkeypatch.setattr(cs, "tick", lambda **_kw: rec.ticks.append(current()))
    monkeypatch.setattr(ex, "recover_interrupted_executions", lambda: rec.recovered.append(current()) or 0)
    real_beat = jobs.record_ticker_heartbeat
    monkeypatch.setattr(
        jobs, "record_ticker_heartbeat", lambda *a, **k: (rec.beats.append(current()), real_beat(*a, **k))[1])
    monkeypatch.setattr(ownership, "register_ticked_homes", lambda homes: rec.registered.append(
        [Path(h).name for h in homes]))
    return rec


def _gate_counts(caplog):
    msgs = [r.getMessage() for r in caplog.records if "Multiplex cron scheduler started" in r.getMessage()]
    assert len(msgs) == 1, msgs
    return msgs[0]


def test_startup_log_counts_come_from_the_one_gate_pass(tmp_path, quiet_world, caplog):
    """T3: three gated-out homes log '3 served, 3 gated out, 0 ticking'; after freeing one on a
    fresh start '3 served, 2 gated out, 1 ticking'. The gate is called once per home for the
    startup pass and once per home for the single cycle, never a third time for the log."""
    from cron.scheduler_provider import InProcessCronScheduler

    homes = _homes(tmp_path)
    calls = []
    free = set()

    def gate(name, _home):
        calls.append(name)
        return name in free

    with caplog.at_level(logging.INFO, logger="cron.scheduler_provider"):
        _run_one_cycle(InProcessCronScheduler(), homes, gate)
    line = _gate_counts(caplog)
    assert "3 served, 3 gated out" in line and "0 ticking" in line, line
    assert len(calls) == 2 * len(_NAMES), calls  # startup pass + one cycle, one call per home each

    caplog.clear()
    calls.clear()
    free.add("b")
    with caplog.at_level(logging.INFO, logger="cron.scheduler_provider"):
        _run_one_cycle(InProcessCronScheduler(), homes, gate)
    line = _gate_counts(caplog)
    assert "3 served, 2 gated out" in line and "1 ticking" in line and "['b']" in line, line
    assert len(calls) == 2 * len(_NAMES), calls
    assert quiet_world.ticks == ["b"]


def test_gateway_gate_startup_unchanged_for_owned_and_skips_foreign_owned(
        tmp_path, quiet_world, monkeypatch):
    """The gateway's real ``_cron_profile_gate`` (liveness patched; ``owner_is_sessions_only``
    patched to False): A is owned by this process, B has no live owner, C has a foreign live
    gateway. Startup recovery, heartbeat and the ticks cover A and B only; C is untouched.

    RED on base: the ungated startup pass recovers and heartbeats C before any cycle runs.
    (A mid-restart overlap, where the old gateway is still alive while the new one starts, is
    the same case as C: that profile's recovery waits for its first ticking cycle.)"""
    import gateway.run as gateway_run
    import gateway.run_sessions_only as rso
    import gateway.status as status
    from cron.scheduler_provider import InProcessCronScheduler

    homes = _homes(tmp_path)
    liveness = {
        "a": SimpleNamespace(running=True, pid=os.getpid()),
        "b": SimpleNamespace(running=False, pid=None),
        "c": SimpleNamespace(running=True, pid=os.getpid() + 100000),
    }
    monkeypatch.setattr(
        status, "resolve_gateway_liveness", lambda profile_dir, **_kw: liveness[Path(profile_dir).name])
    monkeypatch.setattr(rso, "owner_is_sessions_only", lambda *_a, **_k: False)

    _run_one_cycle(InProcessCronScheduler(), homes, gateway_run._cron_profile_gate)

    assert sorted(quiet_world.recovered) == ["a", "b"]  # startup recovery; the tick is a recorder here
    assert sorted(set(quiet_world.beats)) == ["a", "b"]
    assert sorted(quiet_world.ticks) == ["a", "b"]
    assert quiet_world.registered[0] == ["a", "b"]
    assert not (tmp_path / "c" / "cron" / "ticker_heartbeat").exists()
    assert (tmp_path / "a" / "cron" / "ticker_heartbeat").exists()
