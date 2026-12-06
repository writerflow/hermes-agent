import json
from pathlib import Path

import pytest

from hti import owner
from hti.owner import OwnerAmbiguous, OwnerIsWrapper

FIX = Path(__file__).resolve().parent / 'fixtures' / 'proc'


def _tree(tmp_path, name):
    """Build a fake /proc tree (cmdline files, fd symlinks) from a JSON spec."""
    spec = json.loads((FIX / name).read_text())
    root = tmp_path / 'proc'
    for pid, info in spec.items():
        d = root / pid
        (d / 'fd').mkdir(parents=True)
        (d / 'cmdline').write_bytes(b'\0'.join(a.encode() for a in info['cmdline']) + b'\0')
        for fd, target in info['fds'].items():
            (d / 'fd' / fd).symlink_to(target)
    return root


def test_owner_is_pipe_holder_not_s6_wrapper(tmp_path):
    proc = _tree(tmp_path, 's6-tree.json')
    snap = owner.load_proc_tree(proc)
    assert owner.managed_worker_pids(snap) == [80, 81]
    assert owner.find_owner(proc, [80, 81]) == 70
    assert owner.find_owner(snap, [80]) == 70


def test_owner_refused_when_pipe_holder_is_a_wrapper(tmp_path):
    with pytest.raises(OwnerIsWrapper):
        owner.find_owner(_tree(tmp_path, 'wrapper-holds-pipe.json'), [80])


def test_owner_refused_when_holders_differ(tmp_path):
    with pytest.raises(OwnerAmbiguous):
        owner.find_owner(_tree(tmp_path, 'holders-differ.json'), [80, 81])


def test_owner_refused_without_workers_or_holder(tmp_path):
    proc = _tree(tmp_path, 's6-tree.json')
    with pytest.raises(OwnerAmbiguous, match='no in-flight'):
        owner.find_owner(proc, [])
    snap = owner.load_proc_tree(proc)
    snap[80]['fds'] = {'0': 'pipe:[9999]'}
    with pytest.raises(OwnerAmbiguous, match='no process holds'):
        owner.find_owner(snap, [80])


def test_snapshot_script_output_parses():
    sample = json.dumps({'70': {'cmdline': ['python', '-m', 'hermes_cli.main', 'gateway', 'run'],
                                'fds': {'9': 'pipe:[1]'}},
                         '80': {'cmdline': ['python', '-m', 'agent.managed_worker'], 'fds': {'0': 'pipe:[1]'}}})
    snap = owner.parse_snapshot(sample)
    assert owner.find_owner(snap, owner.managed_worker_pids(snap)) == 70
    assert 'os.readlink' in owner.SNAPSHOT_SCRIPT
