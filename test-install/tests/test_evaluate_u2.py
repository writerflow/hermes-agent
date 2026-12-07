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


def test_u2_excludes_booked_failures_and_pipe_close_exits_and_judges_later_restart_parks(tmp_path):
    """WRI-2753 review advisory A1: every park comes from a stop_restart, and a run whose own outage is a
    stop_restart is dropped as not_quiet_owner first, so U2 never excludes a run as an intended park in a
    real record. A quiet-owner run parked by a later restart is judged with its park unobserved."""
    kit = RecordKit(tmp_path)
    ids = _rotated(kit, 60)
    sr = kit.outage(90_000, 5, kind='stop_restart')
    kit.run(ids[4], outcome='failed', exit_reason='Kanban owner silent for 70s', booked_to_failures=True)
    kit.run(ids[4], outcome='parked', intended_park=True, park_kind='boot', park_outage_id=sr, lost_after_15m=True)
    kit.run(ids[4], outcome='failed', exit_reason="EOFError: managed_worker_pipe_closed")
    kit.run(sr, outcome='failed', exit_reason='Kanban owner silent for 70s', call_ids=['c', 'c'])
    d = evaluate.u2(Record.load(kit.save()), _cfg())
    assert d.result == 'not_decided', 'the parked run would count under rule 3, so its unobserved park blocks'
    assert [u['run_id'] for u in d.evidence['unobserved']] == ['r2']
    assert d.evidence['excluded'] == {'u3_evidence': 1, 'intended_park': 0, 'pipe_close': 1, 'not_quiet_owner': 1}
    assert [p['run_id'] for p in d.evidence['parks']] == ['r2']


# ---------- WRI-2753: observed parks and adoptability ----------

def test_u2_not_decided_on_a_record_without_park_and_adopt_observation(tmp_path):
    kit = RecordKit(tmp_path)
    _rotated(kit, 60)
    del kit.window['runs_schema']                     # every record written before WRI-2753
    d = evaluate.u2(Record.load(kit.save()), _cfg())
    assert d.result == 'not_decided'
    assert 'runs.jsonl predates intended-park and adoptability observation (WRI-2753)' in d.reasons
    # control mode keeps its detection-only rule
    kit2 = RecordKit(tmp_path / 'b', role='control')
    o = kit2.outage(100, 60)
    kit2.run(o, outcome='failed', exit_reason=OWNER_SILENT)
    del kit2.window['runs_schema']
    assert evaluate.u2(Record.load(kit2.save()), _cfg(), mode='control').result == 'fired'


def test_u2_not_decided_when_a_counted_run_has_unobserved_park_status(tmp_path):
    kit = RecordKit(tmp_path)
    ids = _rotated(kit, 60)
    kit.run(ids[4], outcome='failed', exit_reason='GatewayClientError: Kanban owner silent for 181s: x',
            observed={'park': False, 'adopt': True})                  # rule 2 would count it
    d = evaluate.u2(Record.load(kit.save()), _cfg())
    assert d.result == 'not_decided' and [u['run_id'] for u in d.evidence['unobserved']] == ['r1']
    assert any('unobserved' in r for r in d.reasons)
    assert _per(d)['owner_silence']['counted'] == 0
    # rule 3 with adoptability unobserved
    kit2 = RecordKit(tmp_path / 'b')
    ids2 = _rotated(kit2, 60)
    kit2.run(ids2[0], outcome='lost', lost_after_15m=True, observed={'park': True, 'adopt': False})
    d2 = evaluate.u2(Record.load(kit2.save()), _cfg())
    assert d2.result == 'not_decided' and [u['run_id'] for u in d2.evidence['unobserved']] == ['r1']
    assert d2.evidence['rule3_lost'] == []
    # a run that would not count anyway does not block
    kit3 = RecordKit(tmp_path / 'c')
    ids3 = _rotated(kit3, 60)
    kit3.run(ids3[0], observed={'park': False, 'adopt': False})       # completed
    kit3.run(ids3[1], outcome='lost', lost_after_15m=False, observed={'park': False, 'adopt': False})
    d3 = evaluate.u2(Record.load(kit3.save()), _cfg())
    assert d3.result == 'does_not_show' and d3.evidence['unobserved'] == []


def test_u2_quiet_owner_run_parked_by_a_later_restart_is_unobserved_not_excluded(tmp_path):
    kit = RecordKit(tmp_path)
    ids = _rotated(kit, 60)
    sr = kit.outage(90_000, 0, kind='stop_restart')
    kit.run(ids[4], outcome='failed', exit_reason='GatewayClientError: Kanban owner silent for 181s: x',
            intended_park=True, park_kind='shutdown_settle', park_outage_id=sr)
    d = evaluate.u2(Record.load(kit.save()), _cfg())
    assert d.result == 'not_decided' and [u['run_id'] for u in d.evidence['unobserved']] == ['r1']
    assert d.evidence['excluded']['intended_park'] == 0
    # review advisory A2: a run whose own outage is the stop_restart is counted under not_quiet_owner
    kit2 = RecordKit(tmp_path / 'b')
    _rotated(kit2, 60)
    sr2 = kit2.outage(90_000, 0, kind='stop_restart')
    kit2.run(sr2, outcome='failed', exit_reason='GatewayClientError: Kanban owner silent for 181s: x',
             intended_park=True, park_kind='boot', park_outage_id=sr2)
    d2 = evaluate.u2(Record.load(kit2.save()), _cfg())
    assert d2.result == 'does_not_show' and d2.evidence['unobserved'] == []
    assert d2.evidence['excluded']['not_quiet_owner'] == 1 and d2.evidence['excluded']['intended_park'] == 0
    # a later-restart park on a run that would not count does not block
    kit3 = RecordKit(tmp_path / 'c')
    ids3 = _rotated(kit3, 60)
    sr3 = kit3.outage(90_000, 0, kind='stop_restart')
    kit3.run(ids3[4], outcome='completed', intended_park=True, park_kind='boot', park_outage_id=sr3)
    d3 = evaluate.u2(Record.load(kit3.save()), _cfg())
    assert d3.result == 'does_not_show' and d3.evidence['unobserved'] == []


def test_u2_reports_intended_parks_with_their_effect_on_cards(tmp_path):
    kit = RecordKit(tmp_path)
    ids = _rotated(kit, 60)
    sr = kit.outage(90_000, 0, kind='stop_restart')
    kit.run(ids[0], task_id='t1', card='c1', outcome='completed', intended_park=True, park_kind='boot',
            park_outage_id=sr, started_at=10, ended_at=20)
    kit.run(ids[0], task_id='t1', card='c1', outcome='completed', started_at=30, ended_at=40)
    kit.run(sr, task_id='t2', card='c2', outcome='crashed', intended_park=True, park_kind='shutdown_settle',
            park_outage_id=sr, started_at=50, ended_at=60)
    kit.run(sr, task_id='t2', card='c2', outcome='blocked', booked_to_failures=True, started_at=70, ended_at=80)
    kit.run(sr, task_id='t3', card='c3', outcome='crashed', intended_park=True, park_kind='boot',
            park_outage_id=sr, started_at=90, ended_at=95)
    d = evaluate.u2(Record.load(kit.save()), _cfg())
    parks = {p['run_id']: p for p in d.evidence['parks']}
    assert parks['r1'] == {'run_id': 'r1', 'card': 'c1', 'outage_id': ids[0], 'outage_kind': 'quiet_owner',
                           'park_kind': 'boot', 'park_outage_id': sr, 'card_later': 'completed'}
    assert parks['r3']['outage_kind'] == 'stop_restart' and parks['r3']['card_later'] == 'blocked'
    assert parks['r5']['card_later'] == 'none'
    assert d.evidence['excluded']['intended_park'] == 0
