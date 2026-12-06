import os
from pathlib import Path

import pytest
import yaml

from hti import profiles


def _live(tmp_path):
    live = tmp_path / 'live'
    (live / 'profiles').mkdir(parents=True)
    root_cfg = {'gateway': {'multiplex_profiles': True, 'port': 8642},
                'agent': {'max_turns': 40, 'api_key': 'sk-live-should-never-move'},
                'model': {'default': 'claude-x', 'api_key': 'sk-abc'},
                'toolsets': ['terminal', 'file']}
    (live / 'config.yaml').write_text(yaml.safe_dump(root_cfg))
    for name in ('adrian', 'maya'):
        d = live / 'profiles' / name
        d.mkdir()
        (d / 'config.yaml').write_text(yaml.safe_dump({'agent': {'max_turns': 20, 'reasoning_effort': 'high'},
                                                       'platforms': {'slack': {'token': 'xoxb-1'}}}))
        (d / '.env').write_text('ANTHROPIC_API_KEY=sk-ant-secret\n')
        (d / 'auth.json').write_text('{"token": "secret"}')
    (live / 'profiles' / 'backup-2026-11-01').mkdir()
    (live / '.env').write_text('X=1\n')
    return live


def test_seed_keeps_only_allowlisted_keys(tmp_path):
    seeded = profiles.seed(_live(tmp_path))
    assert set(seeded.configs) == {'root', 'adrian', 'maya'}
    assert seeded.configs['root'] == {'gateway': {'multiplex_profiles': True}, 'agent': {'max_turns': 40},
                                      'toolsets': ['terminal', 'file']}
    assert seeded.configs['adrian'] == {'agent': {'max_turns': 20, 'reasoning_effort': 'high'}}
    assert 'model.default' in seeded.left_out['root'] and 'platforms.slack.token' in seeded.left_out['adrian']
    assert seeded.skipped == ['backup-2026-11-01']


def test_seed_rejects_secret_looking_values_even_if_allowlisted(tmp_path):
    # fake key strings are built by concatenation so secret scanners do not flag the test file
    live = _live(tmp_path)
    (live / 'profiles' / 'maya' / 'config.yaml').write_text(yaml.safe_dump(
        {'agent': {'max_turns': 20, 'reasoning_effort': 'sk-' + 'ant-api03-' + 'abcdefghijklmnopqrstuvwxyz0123456789'},
         'toolsets': ['ghp' + '_abcdefghijklmnopqrstuvwxyz0123456789AB']}))
    seeded = profiles.seed(live)
    assert seeded.configs['maya'] == {'agent': {'max_turns': 20}}
    assert {'agent.reasoning_effort', 'toolsets'} <= set(seeded.rejected['maya'])
    for value in ('sk-abc', 'xoxb-123', 'Bearer abc', 'AKIAABCDEFGHIJKLMNOP', 'a' * 40, 'github_pat_x'):
        assert profiles.looks_secret(value), value
    for value in ('high', 'terminal', 40, True, 'claude-opus'):
        assert not profiles.looks_secret(value), value


def test_seed_never_opens_env_or_auth_files(tmp_path, monkeypatch):
    live = _live(tmp_path)
    opened = []
    real_open = open

    def spy(path, *a, **k):
        opened.append(str(path))
        return real_open(path, *a, **k)

    monkeypatch.setattr('builtins.open', spy)
    profiles.seed(live)
    names = {Path(p).name for p in opened}
    assert names == {'config.yaml'}
    assert not any('.env' in p or 'auth.json' in p for p in opened)


def test_write_seeded_profiles_under_run_root(tmp_path):
    seeded = profiles.seed(_live(tmp_path))
    out = tmp_path / 'run' / 'data'
    out.mkdir(parents=True)
    profiles.write(seeded, out, overlay={'model': {'default': 'hti-card'}})
    root = yaml.safe_load((out / 'config.yaml').read_text())
    assert root['model'] == {'default': 'hti-card'} and root['gateway'] == {'multiplex_profiles': True}
    assert yaml.safe_load((out / 'profiles' / 'adrian' / 'config.yaml').read_text())['agent']['max_turns'] == 20


@pytest.mark.host
def test_fifteen_profiles_on_one_gateway(host_gate):
    """Fifteen profiles (root plus 14 named) answer through one multiplexed gateway process."""
    from hti import drivers
    res = drivers.check_profiles_on_one_gateway(host_gate)
    assert res['profiles'] == 15 and res['gateway_processes'] == 1, res
