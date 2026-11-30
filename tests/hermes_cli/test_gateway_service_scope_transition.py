"""Explicit gateway service requests participate in the scope transition lock."""

from contextlib import ExitStack

import pytest

from gateway import status
from hermes_cli import gateway
from tools.work_scope_placement import lock_scope_transition


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("verb", ["start", "restart"])
def test_user_service_request_refuses_during_scope_transition(tmp_path, monkeypatch, capsys, verb):
    monkeypatch.setattr(status, "_get_lock_dir", lambda: tmp_path / "locks")
    monkeypatch.setattr(status, "get_running_pid", lambda: None)
    monkeypatch.setattr(gateway, "_systemd_scope_preamble", lambda *a, **kw: False)
    monkeypatch.setattr(gateway.gateway_service_owner, "refuse_foreign_systemd_unit", lambda *a: None)
    monkeypatch.setattr(gateway, "_systemd_main_pid", lambda **kw: None)
    monkeypatch.setattr(gateway, "_recover_pending_systemd_restart", lambda **kw: False)
    monkeypatch.setattr(gateway, "_wait_for_systemd_service_restart", lambda **kw: True)
    effects = []
    monkeypatch.setattr(gateway, "refresh_systemd_unit_if_needed", lambda **kw: effects.append("refresh"))
    monkeypatch.setattr(gateway, "_run_systemctl", lambda args, **kw: effects.append(args[0]))
    action = getattr(gateway, f"systemd_{verb}")

    with ExitStack() as transition:
        lock_scope_transition(transition, exclusive=True)
        with pytest.raises(SystemExit) as refused:
            action()
        assert refused.value.code == 1
        assert effects == []
    assert "scope transition" in capsys.readouterr().err

    def request(args, **kwargs):
        with ExitStack() as transition, pytest.raises(BlockingIOError):
            lock_scope_transition(transition, exclusive=True)
        effects.append(args[0])

    monkeypatch.setattr(gateway, "_run_systemctl", request)
    action()
    assert effects[0] == "refresh"
    assert effects[-1] == verb
    with ExitStack() as transition:
        lock_scope_transition(transition, exclusive=True)
