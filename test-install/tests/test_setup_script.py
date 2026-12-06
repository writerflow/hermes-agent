import os
import subprocess
from pathlib import Path

from helpers import tree_hash

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
GIT_ENV = {
    'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1',
    'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.invalid',
    'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid',
}


def _git(*args, cwd):
    subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, env={**os.environ, **GIT_ENV})


def _repo(path):
    path.mkdir(parents=True)
    _git('init', '-q', '-b', 'main', cwd=path)
    (path / 'f').write_text('x')
    _git('add', 'f', cwd=path)
    _git('commit', '-q', '-m', 'init', cwd=path)
    return path


def _run_setup(env):
    return subprocess.run(['bash', str(SCRIPTS / 'hti-setup.sh')], capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV, **env})


def test_setup_snippet_stops_on_foreign_common_dir(tmp_path):
    a = _repo(tmp_path / 'A')
    b = tmp_path / 'B'
    _git('worktree', 'add', '-q', '-b', 'side', str(b), cwd=a)
    before = (tree_hash(a / '.git'), (b / '.git').read_bytes())
    out = _run_setup({'HTI_CLONE': str(b), 'HTI_WORKTREE': str(tmp_path / 'W'),
                      'HTI_LIVE_GIT_PREFIX': str(tmp_path / 'live') + '/'})
    assert out.returncode != 0
    assert 'REFUSED' in out.stderr
    assert (tree_hash(a / '.git'), (b / '.git').read_bytes()) == before
    assert not (tmp_path / 'W').exists()


def test_setup_snippet_refuses_live_git_path(tmp_path):
    live = tmp_path / 'live'
    clone = _repo(live / 'clone')
    before = tree_hash(clone / '.git')
    out = _run_setup({'HTI_CLONE': str(clone), 'HTI_WORKTREE': str(tmp_path / 'W'),
                      'HTI_LIVE_GIT_PREFIX': str(live) + '/'})
    assert out.returncode != 0
    assert 'REFUSED: live git' in out.stderr
    assert tree_hash(clone / '.git') == before
    assert not (tmp_path / 'W').exists()


def test_git_guard_accepts_own_clone(tmp_path):
    clone = _repo(tmp_path / 'C')
    out = subprocess.run(['bash', '-c', f'source "{SCRIPTS}/hti-git-guard.sh"; hti_git_guard "{clone}" "{clone}"; echo ok'],
                         capture_output=True, text=True,
                         env={**os.environ, **GIT_ENV, 'HTI_LIVE_GIT_PREFIX': str(tmp_path / 'live') + '/'})
    assert out.returncode == 0 and out.stdout.strip() == 'ok', out.stderr
