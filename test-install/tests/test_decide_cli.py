import json
import subprocess
import sys
from pathlib import Path

from recordkit import RecordKit

TI = Path(__file__).resolve().parents[1]


def _decide(record, mode, *extra):
    return subprocess.run([sys.executable, '-m', 'hti', 'decide', '--record', str(record), '--mode', mode, *extra],
                          cwd=TI, capture_output=True, text=True)


def _controls(tmp_path, **kw):
    p = tmp_path / 'controls.json'
    p.write_text(json.dumps({'u1_control_fired': True, 'u2_control_fired': True, **kw}))
    return str(p)


def test_deciding_mode_refuses_control_image_record(tmp_path):
    kit = RecordKit(tmp_path, role='control').floors_met()
    kit.healthy(0, 10)
    rec = kit.save()
    out = _decide(rec, 'deciding', '--controls', _controls(tmp_path))
    assert out.returncode == 2, out.stderr
    assert 'control' in out.stderr
    assert not (rec / 'decision.json').exists()


def test_deciding_mode_accepts_only_allowlisted_roles(tmp_path):
    """Review advisory 3: deciding mode accepts pin or deciding images only."""
    for role, code in (('unlabelled', 2), ('standin', 2), ('pin', 0), ('deciding', 0)):
        kit = RecordKit(tmp_path / role, role=role).floors_met()
        kit.healthy(0, 10)
        out = _decide(kit.save(), 'deciding', '--controls', _controls(tmp_path))
        assert out.returncode == code, (role, out.stderr)


def test_decide_writes_decision_json_with_per_budget_table(tmp_path):
    kit = RecordKit(tmp_path).floors_met()
    kit.healthy(0, 10)
    for i in range(60):
        kit.outage(1000 * i, (10, 60, 150)[i % 3])
    rec = kit.save()
    out = _decide(rec, 'deciding', '--controls', _controls(tmp_path))
    assert out.returncode == 0, out.stderr
    dec = json.loads((rec / 'decision.json').read_text())
    assert dec['mode'] == 'deciding'
    assert dec['u1']['result'] == 'does_not_show'
    assert dec['u2']['result'] == 'does_not_show'
    assert {r['budget'] for r in dec['u2']['per_budget']} == {
        'managed_finish_wait', 'rpc_reply', 'receipt_recovery', 'owner_silence'}
    for row in dec['u2']['per_budget']:
        assert set(row) >= {'budget', 'budget_s', 'eligible_n', 'counted', 'result', 'bound'}


def test_control_mode_runs_on_a_control_record(tmp_path):
    kit = RecordKit(tmp_path, role='control')
    kit.healthy(0, 10)
    out = _decide(kit.save(), 'control')
    assert out.returncode == 0, out.stderr
