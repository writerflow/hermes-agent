import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / 'tests'))
sys.path.insert(0, str(HERE))

pytest_plugins = ['pytester', 'hti.pytest_hostgate']


STANDIN_TAG = 'hti-standin:test'


@pytest.fixture(scope='session')
def standin_image():
    """T-L2 stand-in image, built once per session and removed afterwards."""
    subprocess.run(['docker', 'build', '-q', '-t', STANDIN_TAG, str(HERE / 'tests' / 'standin')], check=True,
                   capture_output=True, text=True)
    try:
        yield STANDIN_TAG
    finally:
        subprocess.run(['docker', 'image', 'rm', '-f', STANDIN_TAG], capture_output=True)
