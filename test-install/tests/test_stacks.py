from pathlib import Path

import pytest

from hti import stacks
from hti.stacks import StackSample

FIX = Path(__file__).resolve().parent / 'fixtures' / 'stacks'
DIGEST_IMAGE = 'hti-pyspy@sha256:' + 'a' * 64


def test_stack_sample_parsed_and_loop_thread_identified():
    s = stacks.parse_dump((FIX / 'pyspy-dump.txt').read_text(), start=10.0, end=10.4)
    assert s.pid == 70 and len(s.threads) == 3
    loop = s.loop_thread()
    assert loop.name == 'MainThread'
    assert loop.frames[0].function == 'sleep'
    assert any(f.function == '_hti_u1_delayed_profile_read' for f in loop.frames)
    assert s.threads[1].loop is False


def test_stacks_sidecar_is_hardened():
    argv = stacks.sidecar_argv('hti-gw-R', DIGEST_IMAGE, owner_pid=70, run_id='R')
    joined = ' '.join(argv)
    assert argv[argv.index('--network') + 1] == 'none'
    assert '--cap-drop ALL' in joined and argv.count('--cap-add') == 1
    assert argv[argv.index('--cap-add') + 1] == 'SYS_PTRACE'
    assert '--read-only' in argv and '--rm' in argv
    assert argv[argv.index('--pid') + 1] == 'container:hti-gw-R'
    assert DIGEST_IMAGE in argv
    assert argv[-5:] == ['py-spy', 'dump', '--nonblocking', '--pid', '70']
    assert '--privileged' not in argv and '-v' not in argv and '--mount' not in argv
    with pytest.raises(ValueError, match='digest'):
        stacks.sidecar_argv('hti-gw-R', 'hti-pyspy:latest', owner_pid=70, run_id='R')
    dockerfile = (Path(stacks.__file__).resolve().parents[1] / 'observer' / 'Dockerfile').read_text()
    assert '@sha256:' in dockerfile
    assert 'py-spy==' in dockerfile


def test_stack_sample_instants_excluded_from_stall_accounting():
    stalls = [(100.0, 106.0), (200.0, 204.0), (300.0, 301.0)]
    samples = [StackSample(pid=70, start=203.5, end=203.9, threads=[], nonblocking=False),
               StackSample(pid=70, start=104.0, end=104.3, threads=[], nonblocking=True)]
    kept, excluded = stacks.exclude_sample_overlaps(stalls, samples)
    assert kept == [(100.0, 106.0), (300.0, 301.0)]
    assert excluded == [{'stall': (200.0, 204.0), 'sample': (203.5, 203.9), 'why': 'blocking py-spy sample'}]


@pytest.mark.host
def test_stack_sampler_works_on_pin_python(host_gate):
    """Unknown made a test: py-spy reads the pin image's Python."""
    sample = stacks.sample_running(host_gate)
    assert sample.loop_thread() is not None
