"""Board-copy check: an SQLite online-backup copy, inspected in a throwaway container, then deleted.

The source is opened read only (`mode=ro` URI). An online backup takes read locks and, in
WAL mode, can touch the database's shared-memory file. Live sources are refused unless
`live_source_ok == "WRI-2748"`: running this on live databases is WRI-2748's step, not
this issue's. Copies live under the run root only.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import uuid
from pathlib import Path

from .paths import is_within

LIVE_FLAG = 'WRI-2748'


class CopyRefused(Exception):
    exit_code = 2


def backup(src, dst_root, cfg, live_source_ok=None) -> Path:
    src, dst_root = Path(src), Path(dst_root)
    if not is_within(dst_root, cfg.root):
        raise CopyRefused(f'copy destination {dst_root} is not under the run root {cfg.root}')
    for live in cfg.live_roots:
        if is_within(dst_root, live):
            raise CopyRefused(f'copy destination {dst_root} is inside live root {live}')
    if any(is_within(src, live) for live in cfg.live_roots) and live_source_ok != LIVE_FLAG:
        raise CopyRefused(f'{src} is a live database; only WRI-2748 copies live boards '
                          f'(--live-source-ok {LIVE_FLAG})')
    dst_dir = dst_root / uuid.uuid4().hex[:12]
    dst_dir.mkdir(parents=True)
    dst = dst_dir / f'{src.stem}.copy.db'
    source = sqlite3.connect(f'file:{src}?mode=ro', uri=True)
    try:
        target = sqlite3.connect(dst)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()
    return dst


INSPECT_SCRIPT = r'''
import json, sqlite3, sys
path, known = sys.argv[1], set(json.loads(sys.argv[2]))
con = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
tables = [r[0] for r in con.execute("select name from sqlite_master where type='table' order by name")]
out = {
    "tables": tables,
    "unknown_tables": [t for t in tables if t not in known and not t.startswith("sqlite_")],
    "user_version": con.execute("pragma user_version").fetchone()[0],
    "integrity_check": con.execute("pragma integrity_check").fetchone()[0],
    "row_counts": {t: con.execute(f'select count(*) from "{t}"').fetchone()[0] for t in tables},
}
print(json.dumps(out))
'''


def inspect_copy(copy, image, docker, known_tables=()) -> dict:
    copy = Path(copy)
    argv = ['run', '--rm', '--network', 'none', '--read-only', '--label', 'hti.container=boardcopy',
            '--mount', f'type=bind,src={copy.parent},dst=/copy,readonly', '--entrypoint', 'python3',
            image, '-c', INSPECT_SCRIPT, f'/copy/{copy.name}', json.dumps(sorted(known_tables))]
    return json.loads(docker.call(argv, timeout=300).stdout)


def check(src, cfg, inspector, live_source_ok=None) -> dict:
    """Backup, inspect, and always delete the copy afterwards."""
    copy = backup(src, Path(cfg.root) / 'copies', cfg, live_source_ok=live_source_ok)
    try:
        return inspector(copy)
    finally:
        shutil.rmtree(copy.parent)
