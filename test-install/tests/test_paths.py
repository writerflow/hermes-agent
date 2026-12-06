import os
from types import SimpleNamespace

import pytest

from hti import paths
from hti.paths import PathRefused


def test_root_guard_refuses_live_roots_by_path_component(tmp_path):
    live = ['/home/macpro/.hermes', '/mnt/ssd/hermes']
    for bad in ('/home/macpro/.hermes/x', '/mnt/ssd/hermes/x', '/mnt/ssd/hermes', '/home/macpro/.hermes'):
        with pytest.raises(PathRefused):
            paths.assert_outside_live_roots(bad, live)
    # A sibling whose name only shares a string prefix is a different path.
    paths.assert_outside_live_roots('/mnt/ssd/hermes-test-install/R', live)
    # A symlink into a (fake) live root is refused after resolving it.
    fake_live = tmp_path / 'live'
    (fake_live / 'inner').mkdir(parents=True)
    link = tmp_path / 'innocent'
    link.symlink_to(fake_live / 'inner')
    with pytest.raises(PathRefused):
        paths.assert_outside_live_roots(str(link / 'R'), [str(fake_live)])
    # A live root given through a symlink is resolved too.
    live_link = tmp_path / 'live-link'
    live_link.symlink_to(fake_live)
    with pytest.raises(PathRefused):
        paths.assert_outside_live_roots(str(fake_live / 'inner'), [str(live_link)])


def test_root_refused_on_live_root_device(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    live = tmp_path / 'live'
    live.mkdir()

    def fake_stat(dev_of):
        return lambda p: SimpleNamespace(st_dev=dev_of[os.path.realpath(p)])

    same = {os.path.realpath(root): 2049, os.path.realpath(live): 2049}
    with pytest.raises(PathRefused, match='device'):
        paths.assert_not_on_live_device(str(root), str(live), stat=fake_stat(same))
    other = {os.path.realpath(root): 2097, os.path.realpath(live): 2049}
    paths.assert_not_on_live_device(str(root), str(live), stat=fake_stat(other))


def test_assert_exists_and_owned(tmp_path):
    with pytest.raises(PathRefused, match='does not exist'):
        paths.assert_exists_and_owned(str(tmp_path / 'missing'))
    paths.assert_exists_and_owned(str(tmp_path))
    with pytest.raises(PathRefused, match='owned'):
        paths.assert_exists_and_owned(str(tmp_path), uid=os.getuid() + 1)
