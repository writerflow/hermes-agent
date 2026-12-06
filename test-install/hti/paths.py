"""Path guards: keep the run root away from the live install.

Checks compare resolved path components, not string prefixes, so
`/mnt/ssd/hermes-test-install` is not mistaken for `/mnt/ssd/hermes`.
"""
from __future__ import annotations

import os
from pathlib import Path


class PathRefused(Exception):
    exit_code = 2


def _resolved(path) -> Path:
    return Path(os.path.realpath(os.fspath(path)))


def is_within(path, parent) -> bool:
    """True when `path` equals `parent` or lies under it, after resolving symlinks."""
    p, q = _resolved(path), _resolved(parent)
    return p == q or q in p.parents


def assert_outside_live_roots(path, live_roots) -> None:
    for live in live_roots:
        if is_within(path, live):
            raise PathRefused(f'{path} resolves to {_resolved(path)}, which is inside live root {live}')


def assert_not_on_live_device(path, live_root, stat=os.stat) -> None:
    """Refuse a path on the same file system as an existing live root.

    A live root that does not exist on this host has no device to compare; the
    path-component check still applies to it.
    """
    if not os.path.exists(live_root):
        return
    if stat(os.path.realpath(path)).st_dev == stat(os.path.realpath(live_root)).st_dev:
        raise PathRefused(f'{path} is on the same device as live root {live_root}')


def assert_exists_and_owned(path, uid=None) -> None:
    uid = os.getuid() if uid is None else uid
    if not os.path.isdir(path):
        raise PathRefused(f'run root {path} does not exist (the harness never creates it)')
    owner = os.stat(path).st_uid
    if owner != uid:
        raise PathRefused(f'run root {path} is owned by uid {owner}, not {uid}')


def assert_run_root(path, live_roots, stat=os.stat) -> None:
    assert_exists_and_owned(path)
    assert_outside_live_roots(path, live_roots)
    for live in live_roots:
        assert_not_on_live_device(path, live, stat=stat)
