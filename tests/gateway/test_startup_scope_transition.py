"""Direct gateway startup participates in the Linux scope transition lock."""

from contextlib import ExitStack

import pytest

from gateway import run, run_bootstrap, status
from tools.work_scope_placement import lock_scope_transition


@pytest.mark.platforms("linux")
@pytest.mark.asyncio
async def test_direct_start_refuses_during_transition(tmp_path, monkeypatch):
    monkeypatch.setattr(status, "_get_lock_dir", lambda: tmp_path / "locks")
    starts = []

    async def boot(*args):
        starts.append(True)
        return True

    monkeypatch.setattr(run_bootstrap, "_start_gateway_runtime", boot)
    with ExitStack() as transition:
        lock_scope_transition(transition, exclusive=True)
        assert await run.start_gateway(replace=True, force=True) is False
    assert starts == []
    assert await run.start_gateway() is True
    assert starts == [True]


@pytest.mark.platforms("linux")
@pytest.mark.asyncio
async def test_transition_cannot_start_during_direct_startup(tmp_path, monkeypatch):
    monkeypatch.setattr(status, "_get_lock_dir", lambda: tmp_path / "locks")

    async def boot(*args):
        with ExitStack() as transition, pytest.raises(BlockingIOError):
            lock_scope_transition(transition, exclusive=True)
        return False

    monkeypatch.setattr(run_bootstrap, "_start_gateway_runtime", boot)
    assert await run.start_gateway() is False
    with ExitStack() as transition:
        lock_scope_transition(transition, exclusive=True)
