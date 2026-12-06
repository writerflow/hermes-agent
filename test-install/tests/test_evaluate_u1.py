from hti import evaluate
from hti.evaluate import EvalConfig, Record

from recordkit import RecordKit

READ = ['read_text', '_load_gateway_config', '_create']


def _cfg(**kw):
    base = dict(u1_control_fired=True, u2_control_fired=True, diagnostic_failed=None)
    base.update(kw)
    return EvalConfig(**base)


def _kit(tmp_path):
    return RecordKit(tmp_path).floors_met()


def test_u1_not_decided_when_any_precondition_fails(tmp_path):
    for name, change in (('control', lambda k, c: c.__setattr__('u1_control_fired', False)),
                         ('floors', lambda k, c: k.hits.__setitem__('websocket', 999)),
                         ('slow disk', lambda k, c: k.slowdisk.__setitem__('condition_met', False)),
                         ('hours', lambda k, c: k.window.__setitem__('unpaused_hours', 71.0))):
        kit = RecordKit(tmp_path / name.replace(' ', '_')).floors_met()
        kit.healthy(0, 100)
        cfg = _cfg()
        change(kit, cfg)
        d = evaluate.u1(Record.load(kit.save()), cfg)
        assert d.result == 'not_decided', name
        assert any(name.split()[0] in r for r in d.reasons), (name, d.reasons)


def test_u1_does_not_show_without_stalls(tmp_path):
    kit = _kit(tmp_path)
    kit.healthy(0, 300)
    d = evaluate.u1(Record.load(kit.save()), _cfg())
    assert d.result == 'does_not_show'


def test_u1_shows_with_one_stall_plus_loop_thread_profile_read(tmp_path):
    kit = _kit(tmp_path)
    kit.healthy(0, 100).stall(100, 104).healthy(104, 200)
    kit.stack(101.0, 101.2, ['sleep', '_hti_u1_delayed_profile_read', '_create'])
    d = evaluate.u1(Record.load(kit.save()), _cfg())
    assert d.result == 'shows' and d.evidence['rule'] == 1
    assert d.evidence['stalls_with_stack_evidence'] == 1
    # the same stall with a stack that shows no profile read: not enough
    kit2 = _kit(tmp_path / 'b')
    kit2.healthy(0, 100).stall(100, 104).healthy(104, 200)
    kit2.stack(101.0, 101.2, ['select', 'poll'])
    assert evaluate.u1(Record.load(kit2.save()), _cfg()).result == 'does_not_show'


def test_u1_watchdog_line_counts_as_a_stall(tmp_path):
    kit = _kit(tmp_path)
    kit.healthy(0, 200)
    kit.watchdog.append({'t': 150.0, 'line': 'CRITICAL gateway.shutdown_watchdog: Gateway event loop missed 3 consecutive liveness probes; x'})
    kit.stack(149.0, 149.5, ['read_text', '_load_gateway_config'])
    assert evaluate.u1(Record.load(kit.save()), _cfg()).result == 'shows'


def test_u1_shows_with_three_stalls_plus_failing_diagnostic_flag(tmp_path):
    kit = _kit(tmp_path)
    kit.healthy(0, 10).stall(10, 12).healthy(12, 20).stall(20, 22).healthy(22, 30).stall(30, 32).healthy(32, 40)
    rec = Record.load(kit.save())
    assert evaluate.u1(rec, _cfg(diagnostic_failed=True)).result == 'shows'
    assert evaluate.u1(rec, _cfg(diagnostic_failed=True)).evidence['rule'] == 2
    assert evaluate.u1(rec, _cfg(diagnostic_failed=False)).result == 'does_not_show'
    assert evaluate.u1(rec, _cfg(diagnostic_failed=None)).result == 'does_not_show'
    # a failing diagnostic with no stalls does not count
    kit2 = _kit(tmp_path / 'b')
    kit2.healthy(0, 40)
    assert evaluate.u1(Record.load(kit2.save()), _cfg(diagnostic_failed=True)).result == 'does_not_show'


def test_u1_stalls_overlapping_an_outage_are_excluded(tmp_path):
    kit = _kit(tmp_path)
    kit.healthy(0, 100).down(100, 160).healthy(160, 300)
    kit.outage(100, 60)
    kit.watchdog.append({'t': 130.0, 'line': 'watchdog during outage'})
    kit.stack(120.0, 120.2, ['read_text', '_load_gateway_config'])
    d = evaluate.u1(Record.load(kit.save()), _cfg())
    assert d.result == 'does_not_show'
    assert d.evidence['excluded_stalls'] >= 1


def test_u1_post_outage_grace_is_remeasured_per_outage(tmp_path):
    kit = _kit(tmp_path)
    # outage 1: 100-160, recovers 3 s after; outage 2: 300-360, recovers 20 s after
    kit.healthy(0, 100).down(100, 163).healthy(163, 300).down(300, 380).healthy(380, 500)
    kit.outage(100, 60)
    kit.outage(300, 60)
    d = evaluate.u1(Record.load(kit.save()), _cfg(diagnostic_failed=True))
    assert d.evidence['graces_s'] == [3.0, 20.0]
    assert d.result == 'does_not_show'
    # a stall 10 s after outage 1 ended is outside its 3 s grace: it counts
    kit2 = _kit(tmp_path / 'b')
    kit2.healthy(0, 100).down(100, 163).healthy(163, 170).stall(170, 172).healthy(172, 300)
    kit2.outage(100, 60)
    kit2.stack(170.5, 170.7, ['read_text', '_load_gateway_config'])
    d2 = evaluate.u1(Record.load(kit2.save()), _cfg())
    assert d2.result == 'shows'


def test_u1_grace_never_recovering_is_a_stall_not_an_exclusion(tmp_path):
    kit = _kit(tmp_path)
    # outage 100-160 and liveness stays bad for 90 s after it (beyond the 60 s grace limit)
    kit.healthy(0, 100).down(100, 250).healthy(250, 400)
    kit.outage(100, 60)
    kit.stack(200.0, 200.2, ['read_text', '_load_gateway_config'])
    d = evaluate.u1(Record.load(kit.save()), _cfg())
    assert d.evidence['graces_s'] == [None]
    assert d.result == 'shows'


def test_u1_control_mode_reports_fired_with_the_named_read(tmp_path):
    kit = RecordKit(tmp_path, role='control')
    kit.healthy(0, 100).stall(100, 111).healthy(111, 200)
    kit.stack(105.0, 105.3, ['sleep', '_hti_u1_delayed_profile_read', '_create'])
    d = evaluate.u1(Record.load(kit.save()), _cfg(u1_control_fired=False), mode='control')
    assert d.result == 'fired'
    assert '_hti_u1_delayed_profile_read' in d.evidence['stack_frames'][0]
    kit2 = RecordKit(tmp_path / 'b', role='control')
    kit2.healthy(0, 200)
    assert evaluate.u1(Record.load(kit2.save()), _cfg(), mode='control').result == 'not_fired'
