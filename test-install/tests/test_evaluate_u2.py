import pytest

from hti import evaluate
from hti.evaluate import EvalConfig, Record

from recordkit import RecordKit

OWNER_SILENT = 'GatewayClientError: Kanban owner silent for 31s: closed'


def _cfg(**kw):
    base = dict(u1_control_fired=True, u2_control_fired=True)
    base.update(kw)
    return EvalConfig(**base)


def _rotated(kit, n=60, durations=(10, 60, 150)):
    ids = []
    for i in range(n):
        ids.append(kit.outage(1000 * i, durations[i % len(durations)]))
    return ids


def _per(d):
    return {row['budget']: row for row in d.per_budget}


def test_u2_control_mode_checks_detection_clauses_only(tmp_path):
    kit = RecordKit(tmp_path, role='control')
    o = kit.outage(100, 60)
    kit.run(o, outcome='failed', exit_reason=OWNER_SILENT)
    d = evaluate.u2(Record.load(kit.save()), _cfg(u2_control_fired=False), mode='control')
    assert d.result == 'fired'                       # only 1 outage, control flag unset: no preconditions
    assert d.evidence['rule2_exits'][0]['reason'] == OWNER_SILENT
    assert d.evidence['rule2_exits'][0]['budget'] == 'owner_silence'
    kit2 = RecordKit(tmp_path / 'b', role='control')
    o2 = kit2.outage(100, 60)
    kit2.run(o2)
    assert evaluate.u2(Record.load(kit2.save()), _cfg(), mode='control').result == 'not_fired'
    # the duration-below-budget clause is not applied in control mode: a 30 s budget that ended a
    # worker during a 60 s outage still counts as a detection
    kit3 = RecordKit(tmp_path / 'c', role='control')
    o3 = kit3.outage(100, 60)
    kit3.run(o3, outcome='failed', exit_reason='ValueError: managed_finish_timeout')
    d3 = evaluate.u2(Record.load(kit3.save()), _cfg(), mode='control')
    assert d3.result == 'fired' and d3.evidence['rule2_exits'][0]['budget'] == 'managed_finish_wait'


def test_u2_deciding_mode_requires_duration_below_budget(tmp_path):
    kit = RecordKit(tmp_path)
    ids = _rotated(kit, 60)
    # a 60 s outage ending a worker through the 30 s finish wait: duration not below budget
    kit.run(ids[1], outcome='failed', exit_reason='ValueError: managed_finish_timeout')
    d = evaluate.u2(Record.load(kit.save()), _cfg())
    assert d.result == 'does_not_show'
    assert _per(d)['managed_finish_wait']['counted'] == 0


def test_u2_per_budget_eligible_n(tmp_path):
    kit = RecordKit(tmp_path)
    _rotated(kit, 20)                               # 7 x 10 s, 7 x 60 s, 6 x 150 s
    d = evaluate.u2(Record.load(kit.save()), _cfg())
    per = _per(d)
    assert per['managed_finish_wait']['eligible_n'] == 7
    assert per['rpc_reply']['eligible_n'] == 14
    assert per['receipt_recovery']['eligible_n'] == 20
    assert per['owner_silence']['eligible_n'] == 20


def test_u2_per_budget_precondition(tmp_path):
    kit = RecordKit(tmp_path)
    _rotated(kit, 20)
    d = evaluate.u2(Record.load(kit.save()), _cfg())
    per = _per(d)
    assert per['managed_finish_wait']['result'] == 'not_decided'
    assert per['rpc_reply']['result'] == 'not_decided'
    assert per['owner_silence']['result'] == 'does_not_show'
    # review advisory 2: any budget's failed precondition makes U2 "not decided", naming it
    assert d.result == 'not_decided'
    assert any('managed_finish_wait' in r for r in d.reasons) and any('rpc_reply' in r for r in d.reasons)
    # 60 outages rotated 10/60/150 give the 30 s budget its 20
    kit2 = RecordKit(tmp_path / 'b')
    _rotated(kit2, 60)
    d2 = evaluate.u2(Record.load(kit2.save()), _cfg())
    assert _per(d2)['managed_finish_wait']['eligible_n'] == 20
    assert d2.result == 'does_not_show'


def test_u2_not_decided_without_control_or_outage_floor(tmp_path):
    kit = RecordKit(tmp_path)
    _rotated(kit, 60)
    rec = Record.load(kit.save())
    d = evaluate.u2(rec, _cfg(u2_control_fired=False))
    assert d.result == 'not_decided' and any('control' in r for r in d.reasons)
    kit2 = RecordKit(tmp_path / 'b')
    _rotated(kit2, 19, durations=(150,))
    for i in range(5):
        kit2.outage(50_000 + i * 1000, 60, kind='stop_restart')   # extra; never counted
    d2 = evaluate.u2(Record.load(kit2.save()), _cfg())
    assert d2.result == 'not_decided' and any('19 quiet-owner' in r for r in d2.reasons)


def test_u2_per_budget_zero_result_bound(tmp_path):
    kit = RecordKit(tmp_path)
    _rotated(kit, 60)
    per = _per(evaluate.u2(Record.load(kit.save()), _cfg()))
    assert per['managed_finish_wait']['bound'] == pytest.approx(3 / 20)
    assert per['rpc_reply']['bound'] == pytest.approx(3 / 40)
    assert per['owner_silence']['bound'] == pytest.approx(3 / 60)


def test_u2_exit_counts_only_for_the_budget_that_ended_it(tmp_path):
    kit = RecordKit(tmp_path)
    ids = _rotated(kit, 60)
    kit.run(ids[1], outcome='failed', exit_reason='ValueError: managed_finish_timeout')        # 60 s outage
    kit.run(ids[4], outcome='failed', exit_reason='GatewayClientError: Kanban owner silent for 181s: x')  # 60 s
    d = evaluate.u2(Record.load(kit.save()), _cfg())
    per = _per(d)
    assert per['managed_finish_wait']['counted'] == 0
    assert per['owner_silence']['counted'] == 1 and per['owner_silence']['result'] == 'shows'
    assert per['rpc_reply']['counted'] == 0 and per['receipt_recovery']['counted'] == 0
    assert d.result == 'shows'


def test_u2_receipt_timeout_after_resend_counts_for_receipt_recovery(tmp_path):
    kit = RecordKit(tmp_path)
    ids = _rotated(kit, 60)
    kit.run(ids[2], outcome='failed', exit_reason='WorkerReceiptTimeout: worker_receipt_timeout',
            log_context=['worker.persist seq 9: x; resending on a new connection (100s left)'])  # 150 s outage
    per = _per(evaluate.u2(Record.load(kit.save()), _cfg()))
    assert per['receipt_recovery']['counted'] == 1 and per['rpc_reply']['counted'] == 0


def test_u2_unattributed_exits_reported_separately(tmp_path):
    kit = RecordKit(tmp_path)
    ids = _rotated(kit, 60)
    kit.run(ids[0], outcome='failed', exit_reason='KeyError: profile')
    d = evaluate.u2(Record.load(kit.save()), _cfg())
    assert d.result == 'does_not_show'
    assert d.evidence['unattributed'] == [{'run_id': 'r1', 'reason_class': 'KeyError'}]


def test_u2_rule1_duplicate_call_id(tmp_path):
    kit = RecordKit(tmp_path)
    ids = _rotated(kit, 60)
    kit.run(ids[0], call_ids=['call_a', 'call_b', 'call_a'])
    d = evaluate.u2(Record.load(kit.save()), _cfg())
    assert d.result == 'shows' and d.evidence['rule1_duplicates'] == [{'run_id': 'r1', 'call_ids': {'call_a': 2}}]


def test_u2_rule3_lost_after_15_minutes_unless_adoptable(tmp_path):
    kit = RecordKit(tmp_path)
    ids = _rotated(kit, 60)
    kit.run(ids[0], outcome='lost', lost_after_15m=True, adoptable=True)
    kit.run(ids[1], outcome='lost', lost_after_15m=False)
    assert evaluate.u2(Record.load(kit.save()), _cfg()).result == 'does_not_show'
    kit.run(ids[2], outcome='lost', lost_after_15m=True)
    d = evaluate.u2(Record.load(kit.save()), _cfg())
    assert d.result == 'shows' and [e['run_id'] for e in d.evidence['rule3_lost']] == ['r3']


def test_u2_excludes_booked_failures_intended_parks_and_pipe_close_exits(tmp_path):
    kit = RecordKit(tmp_path)
    ids = _rotated(kit, 60)
    sr = kit.outage(90_000, 5, kind='stop_restart')
    kit.run(ids[4], outcome='failed', exit_reason='Kanban owner silent for 70s', booked_to_failures=True)
    kit.run(ids[4], outcome='parked', intended_park=True, lost_after_15m=True)
    kit.run(ids[4], outcome='failed', exit_reason="EOFError: managed_worker_pipe_closed")
    kit.run(sr, outcome='failed', exit_reason='Kanban owner silent for 70s', call_ids=['c', 'c'])
    d = evaluate.u2(Record.load(kit.save()), _cfg())
    assert d.result == 'does_not_show'
    assert d.evidence['excluded'] == {'u3_evidence': 1, 'intended_park': 1, 'pipe_close': 1, 'not_quiet_owner': 1}
