import pytest

from hti.drivers import Driver, HitCounter, card_rate_floor


def test_each_driver_counts_only_acknowledged_operations():
    answers = iter([True, False, True, RuntimeError('closed'), True])

    def client(profile):
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return a

    counter = HitCounter()
    d = Driver('hosted_rpc', client, profiles=['a', 'b', 'c', 'd', 'e'], counter=counter)
    hits = d.tick()
    assert [h.ok for h in hits] == [True, False, True, False, True]
    assert counter.counts['hosted_rpc'] == 3
    assert counter.attempts['hosted_rpc'] == 5
    assert 'closed' in hits[3].detail


def test_recovery_sites_count_only_when_observer_confirms():
    counter = HitCounter()
    counter.expect_recovery('api_turn_recovery', 'turn-1')
    counter.expect_recovery('api_turn_recovery', 'turn-2')
    assert counter.counts.get('api_turn_recovery', 0) == 0
    assert counter.confirm('api_turn_recovery', 'turn-1', evidence='recovered turn turn-1 (gateway log)')
    assert not counter.confirm('api_turn_recovery', 'turn-1', evidence='again')   # once per turn
    assert not counter.confirm('api_turn_recovery', 'turn-3', evidence='x')       # never expected
    assert not counter.confirm('api_turn_recovery', 'turn-2', evidence='')        # no evidence
    assert counter.counts['api_turn_recovery'] == 1
    with pytest.raises(ValueError):
        Driver('api_turn_recovery', lambda p: True, profiles=['a'], counter=counter)
    snap = counter.snapshot()
    assert snap['pending_recoveries'] == {'api_turn_recovery': 1}


def test_card_rate_floor():
    # not below one card per profile per 10 minutes = 144 a day
    assert card_rate_floor(20) == 144
    assert card_rate_floor(300) == 300
    assert card_rate_floor(None) == 144


def test_check_profiles_on_one_gateway_reads_health_and_processes_of_a_pin_run(monkeypatch):
    from types import SimpleNamespace
    from hti import drivers, owner

    class Run:
        docker, container = None, 'hti-gw-x'
        profiles = ['root'] + [f'p{i}' for i in range(14)]
        health = staticmethod(lambda p: 200)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    snap = {3: {'cmdline': ['python', '-m', 'hermes_cli.main', 'gateway', 'run'], 'fds': {}}}
    monkeypatch.setattr(owner, 'snapshot_container', lambda docker, cid: snap)
    res = drivers.check_profiles_on_one_gateway(SimpleNamespace(), pin_run=lambda gate, name: Run())
    assert res['profiles'] == 15 and res['gateway_processes'] == 1 and res['ok']
