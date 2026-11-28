"""RFC 8628 login invariants through the production CLI and local HTTP."""
from pathlib import Path
import tempfile

import pytest

pytest.importorskip(
    "mcp.client.auth.oauth2",
    reason="MCP SDK 1.26.0+ required for device-flow coverage",
)

from evals import mcp_device_flow
from evals.mcp_device_flow import DEVICE_GRANT, run_cli


@pytest.mark.parametrize("mode", ["success", "preregistered", "multi_issuer"])
def test_device_login_registers_authorizes_and_persists(mode):
    result = run_cli(Path(__file__).resolve().parents[2], mode)
    assert result["token_persisted"], result
    assert "TEST-CODE" in result["output"]
    assert "Authenticated" in result["output"]
    tokens = [row for row in result["wire"] if row["path"] == "/token"]
    polls = [row for row in tokens if row["data"]["grant_type"] != "refresh_token"]
    assert any(row["data"]["grant_type"] == "refresh_token" for row in tokens), result
    assert "Connected" in result["refresh_output"], result
    assert all(row["data"]["grant_type"] == DEVICE_GRANT for row in polls)
    assert all(row["data"]["resource"].endswith("/mcp") for row in polls)
    if mode == "success":
        assert polls[2]["at"] - polls[1]["at"] >= 5
    elif mode == "preregistered":
        assert not any(row["path"] == "/register" for row in result["wire"])


@pytest.mark.parametrize("mode", ["denied", "expiry", "unsupported", "issuer", "resource", "malformed", "persistence"])
def test_device_login_failure_does_not_persist_or_disclose_credentials(mode):
    result = run_cli(Path(__file__).resolve().parents[2], mode)
    assert "unrecognized arguments" not in result["output"], result
    assert result["state_preserved"], result
    assert result["token_persisted"] == (mode == "persistence"), result
    assert "Authentication failed" in result["output"], result
    assert "fixture-device-secret" not in result["output"], result
    assert "Authenticated" not in result["output"], result


def test_device_login_does_not_spawn_the_detached_plugin_installer(monkeypatch):
    """The fixture home must be quiescent when the CLI exits.

    First boot of a fresh home starts a detached default-plugin installer that outlives the CLI and
    keeps writing under the home (``tools/``, ``installs/``), so the harness's temp-dir cleanup races
    it and fails with ENOTEMPTY. Spawning it leaves a ``default-plugins.rerun`` request marker.
    """
    seen = []

    class Recording(tempfile.TemporaryDirectory):
        def cleanup(self):
            root = Path(self.name)
            seen.append({str(path.relative_to(root)) for path in root.rglob("*")})
            super().cleanup()

    monkeypatch.setattr(mcp_device_flow.tempfile, "TemporaryDirectory", Recording)
    run_cli(Path(__file__).resolve().parents[2], "denied")
    assert seen and "cache/default-plugins.rerun" not in seen[0], sorted(seen[0])
