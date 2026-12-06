import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from hti import config as hti_config
from hti.config import ConfigError

from helpers import config_text, write_config


def _data(tmp_path, **kw):
    import tomllib
    return tomllib.loads(config_text(tmp_path / 'root', **kw))


def test_default_live_roots_are_always_kept(tmp_path):
    """Review m4: a config adds live roots; it never replaces the two defaults."""
    cfg = hti_config.parse(_data(tmp_path, live_roots=[str(tmp_path / 'extra')]))
    assert Path('/home/macpro/.hermes') in cfg.live_roots
    assert Path('/mnt/ssd/hermes') in cfg.live_roots
    assert tmp_path / 'extra' in cfg.live_roots
    assert len(cfg.live_roots) == len(set(cfg.live_roots))
    assert hti_config.parse(_data(tmp_path, live_roots=[])).live_roots[:2] == [
        Path('/home/macpro/.hermes'), Path('/mnt/ssd/hermes')]


def test_gateway_log_is_an_explicit_setting(tmp_path):
    cfg = hti_config.parse(_data(tmp_path))
    assert cfg.gateway_log == Path('/home/macpro/.hermes/logs/gateway.log')
    cfg2 = hti_config.parse(_data(tmp_path, extra=f'gateway_log = "{tmp_path}/gw.log"'))
    assert cfg2.gateway_log == tmp_path / 'gw.log'
    with pytest.raises(ConfigError, match='gateway_log'):
        hti_config.parse(_data(tmp_path, extra='gateway_log = "relative/gw.log"'))


def test_docker_root_limits_capped_at_83_84_when_docker_root_shares_the_live_disk(tmp_path):
    """Review m3: on the live SSD the Docker-root limits cannot be raised above 83/84."""
    live = tmp_path / 'live'
    live.mkdir()
    same = lambda p: SimpleNamespace(st_dev=7)

    def differ(p):  # the Docker root on its own disk; no live root exists there
        if str(p) == '/var/lib/docker':
            return SimpleNamespace(st_dev=9)
        if str(p) == str(live):
            return SimpleNamespace(st_dev=7)
        raise FileNotFoundError(p)
    for lim in ((90, 95), (83, 85), (84, 85)):
        path = write_config(tmp_path, tmp_path / 'root', live_roots=[str(live)], docker_root_limits=lim)
        with pytest.raises(ConfigError, match='docker_root'):
            hti_config.load(path, stat=same)
        assert hti_config.load(path, stat=differ).limit('docker_root', 'start') == lim[0]
    ok = write_config(tmp_path, tmp_path / 'root', live_roots=[str(live)], docker_root_limits=(80, 82))
    assert hti_config.load(ok, stat=same).limit('docker_root', 'abort') == 82


def test_permission_error_on_a_live_root_is_a_config_error(tmp_path):
    """PR 53 advisory A3: an unreadable live root is reported as a config problem, not a traceback."""
    live = tmp_path / 'live'

    def stat(p):
        if str(p) == '/var/lib/docker':
            return SimpleNamespace(st_dev=9)
        raise PermissionError(13, 'Permission denied', str(p))
    path = write_config(tmp_path, tmp_path / 'root', live_roots=[str(live)], docker_root_limits=(90, 95))
    with pytest.raises(ConfigError, match='cannot check live root .*Permission denied'):
        hti_config.load(path, stat=stat)


def test_stacks_image_may_be_a_digest_reference_or_a_local_image_id(tmp_path):
    for ok in ('hti-pyspy@sha256:' + 'a' * 64, 'sha256:' + 'b' * 64):
        path = write_config(tmp_path, tmp_path / 'root', live_roots=[str(tmp_path / 'x')],
                            extra=f'stacks_image = "{ok}"')
        assert hti_config.load(path).stacks_image == ok
    for bad in ('hti-pyspy:latest', 'sha256:abc'):
        path = write_config(tmp_path, tmp_path / 'root', live_roots=[str(tmp_path / 'x')],
                            extra=f'stacks_image = "{bad}"')
        with pytest.raises(ConfigError, match='stacks_image'):
            hti_config.load(path)
