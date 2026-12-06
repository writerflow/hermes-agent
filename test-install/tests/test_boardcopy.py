import sqlite3
import subprocess
from pathlib import Path

import pytest

from hti import boardcopy
from hti import config as hti_config
from hti.boardcopy import CopyRefused
from hti.docker import DockerCLI

from helpers import tree_hash, write_config

TI = Path(__file__).resolve().parents[1]


def _db(path, extra_table=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute('create table tasks (id integer primary key, title text)')
    con.execute('create table runs (id integer primary key, task_id integer)')
    if extra_table:
        con.execute(f'create table {extra_table} (x)')
    con.execute('insert into tasks (title) values ("a"), ("b")')
    con.execute('pragma user_version = 7')
    con.commit()
    con.close()
    return path


def _cfg(tmp_path):
    root = tmp_path / 'root'
    root.mkdir(exist_ok=True)
    return hti_config.load(write_config(tmp_path, root, live_roots=[str(tmp_path / 'live')]))


def test_backup_opens_source_read_only_and_leaves_it_unchanged(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    src = _db(tmp_path / 'synthetic' / 'kanban.db')
    before = tree_hash(src.parent)
    uris = []
    real = sqlite3.connect

    def spy(target, *a, **k):
        uris.append((str(target), k.get('uri')))
        return real(target, *a, **k)

    monkeypatch.setattr(boardcopy.sqlite3, 'connect', spy)
    copy = boardcopy.backup(src, cfg.root / 'copies', cfg)
    assert tree_hash(src.parent) == before
    src_opens = [u for u in uris if str(src) in u[0]]
    assert src_opens and all(u[0].startswith('file:') and 'mode=ro' in u[0] and u[1] for u in src_opens)
    con = real(copy)
    assert con.execute('select count(*) from tasks').fetchone()[0] == 2
    con.close()


def test_backup_destination_must_be_under_run_root_and_outside_live_roots(tmp_path):
    cfg = _cfg(tmp_path)
    src = _db(tmp_path / 'synthetic' / 'kanban.db')
    with pytest.raises(CopyRefused, match='run root'):
        boardcopy.backup(src, tmp_path / 'elsewhere', cfg)
    cfg.live_roots.append(cfg.root / 'copies')       # a live root inside the run root
    with pytest.raises(CopyRefused, match='live'):
        boardcopy.backup(src, cfg.root / 'copies', cfg)


def test_live_source_needs_the_wri_2748_flag(tmp_path):
    cfg = _cfg(tmp_path)
    live_src = _db(tmp_path / 'live' / 'kanban.db')
    with pytest.raises(CopyRefused, match='WRI-2748'):
        boardcopy.backup(live_src, cfg.root / 'copies', cfg)
    with pytest.raises(CopyRefused, match='WRI-2748'):
        boardcopy.backup(live_src, cfg.root / 'copies', cfg, live_source_ok='yes')


def test_copies_deleted_after_check(tmp_path):
    cfg = _cfg(tmp_path)
    src = _db(tmp_path / 'synthetic' / 'kanban.db')
    seen = []

    def inspector(copy):
        seen.append(copy)
        assert copy.exists()
        return {'tables': ['tasks']}

    out = boardcopy.check(src, cfg, inspector=inspector)
    assert out['tables'] == ['tasks'] and seen
    assert not seen[0].exists() and not seen[0].parent.exists()

    def broken(copy):
        seen.append(copy)
        raise RuntimeError('inspect failed')

    with pytest.raises(RuntimeError):
        boardcopy.check(src, cfg, inspector=broken)
    assert not seen[-1].exists()


@pytest.mark.docker
def test_inspect_copy_records_unknown_tables_migrations_and_ops(tmp_path):
    tag = 'hti-standin:test'
    subprocess.run(['docker', 'build', '-q', '-t', tag, str(TI / 'tests' / 'standin')], check=True,
                   capture_output=True)
    cfg = _cfg(tmp_path)
    src = _db(tmp_path / 'synthetic' / 'kanban.db', extra_table='future_feature')
    copy = boardcopy.backup(src, cfg.root / 'copies', cfg)
    rep = boardcopy.inspect_copy(copy, tag, DockerCLI(), known_tables=('tasks', 'runs'))
    assert rep['unknown_tables'] == ['future_feature']
    assert rep['user_version'] == 7
    assert rep['integrity_check'] == 'ok'
    assert rep['row_counts']['tasks'] == 2
