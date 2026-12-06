import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / 'tests'))
sys.path.insert(0, str(HERE))

pytest_plugins = ['pytester', 'hti.pytest_hostgate']
