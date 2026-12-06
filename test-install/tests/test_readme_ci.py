import os
import re
import subprocess
import sys
from pathlib import Path

TI = Path(__file__).resolve().parents[1]


def test_readme_commands_exist():
    text = (TI / 'README.md').read_text()
    subs = sorted(set(re.findall(r'python -m hti ([a-z][a-z-]+)(?: ([a-z][a-z-]+))?', text)))
    assert subs, 'README names no hti commands'
    names = {s[0] for s in subs}
    assert names >= {'preflight', 'baseline', 'launch', 'stop', 'status', 'decide', 'image'}
    for sub, second in subs:
        argv = [sys.executable, '-m', 'hti', sub] + ([second] if sub == 'image' and second else []) + ['--help']
        out = subprocess.run(argv, cwd=TI, capture_output=True, text=True)
        assert out.returncode == 0, (argv, out.stderr)


def test_ci_sh_fails_on_zero_collected(tmp_path):
    empty = tmp_path / 'empty-tests'
    empty.mkdir()
    out = subprocess.run(['bash', str(TI / 'ci.sh')], capture_output=True, text=True,
                         env={**os.environ, 'HTI_TEST_PATH': str(empty), 'HTI_PYTHON': sys.executable,
                              'HTI_PYTEST_TMP': str(tmp_path / 'pt')})
    assert out.returncode != 0
    assert 'no tests ran' in (out.stdout + out.stderr)
