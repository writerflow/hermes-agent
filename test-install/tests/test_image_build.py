import json

import pytest

from hti import config as hti_config
from hti import images
from hti.docker import DockerCLI
from hti.images import DiskAbort
from hti.launcher import Refused

from helpers import FakeRunner, FakeStatvfs, GiB, Result, write_config


class FakeProc:
    def __init__(self, finish_after=None, rc=0):
        self.polls = 0
        self.finish_after = finish_after
        self.rc = rc
        self.killed = False

    def poll(self):
        self.polls += 1
        assert self.polls < 1000, 'poll ceiling: the build loop never ended'
        if self.killed:
            return -9
        if self.finish_after is not None and self.polls > self.finish_after:
            return self.rc
        return None

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return -9 if self.killed else self.rc


def _cfg(tmp_path, **kw):
    root = tmp_path / 'root'
    root.mkdir(exist_ok=True)
    return hti_config.load(write_config(tmp_path, root, live_roots=[str(tmp_path / 'x')], **kw))


class SeqStatvfs:
    """Docker-root readings in sequence; the run root stays nearly empty."""
    def __init__(self, docker_root, seq):
        self.docker_root = docker_root
        self.seq = list(seq)

    def __call__(self, path):
        if path == self.docker_root:
            return self.seq.pop(0) if len(self.seq) > 1 else self.seq[0]
        return FakeStatvfs(used=1 * GiB, avail=900 * GiB)


def _inspect_answer(size, role='pin', iid='sha256:aaa'):
    return Result(0, json.dumps([{'Id': iid, 'Size': size, 'Config': {'Labels': {'hti.role': role}}}]), '')


def test_build_aborts_at_84_percent(tmp_path):
    cfg = _cfg(tmp_path, images=1 * GiB)
    statvfs = SeqStatvfs('/var/lib/docker', [FakeStatvfs(used=80 * GiB, avail=20 * GiB),
                                             FakeStatvfs(used=82 * GiB, avail=18 * GiB),
                                             FakeStatvfs(used=84 * GiB, avail=16 * GiB)])
    runner = FakeRunner()
    proc = FakeProc()
    with pytest.raises(DiskAbort) as exc:
        images.build_image(cfg, 'pin', tmp_path, 'hti-pin:v0.23.6', docker=DockerCLI(runner),
                           statvfs=statvfs, popen=lambda argv: proc, sleep=lambda s: None)
    assert exc.value.exit_code == 5
    assert proc.killed
    assert ['docker', 'buildx', 'prune', '--builder', 'hti-builder', '-af'] in runner.calls
    assert ['docker', 'image', 'rm', '-f', 'hti-pin:v0.23.6'] in runner.calls
    log = [json.loads(l) for l in (cfg.root / 'image-builds.jsonl').read_text().splitlines()]
    assert log[-1]['result'] == 'aborted' and '84 %' in log[-1]['reason']


def test_build_refuses_to_start_over_83_percent_with_estimate(tmp_path):
    # 82 % now; the 10 GiB estimate would lift the Docker root past 83 %.
    sda1 = FakeStatvfs(used=378_414_333_952, avail=87_829_331_968)
    statvfs = SeqStatvfs('/var/lib/docker', [sda1])
    cfg = _cfg(tmp_path, images=10 * GiB)
    runner = FakeRunner()
    with pytest.raises(Refused, match='docker_root'):
        images.build_image(cfg, 'pin', tmp_path, 'hti-pin:v0.23.6', docker=DockerCLI(runner),
                           statvfs=statvfs, popen=lambda argv: FakeProc(0), sleep=lambda s: None)
    assert runner.calls == []
    # After a measured build, the measured size replaces the estimate.
    images.record_size(cfg, 'pin', 'hti-pin:v0.23.6', {'Id': 'sha256:p', 'Size': 2 * GiB})
    assert images.planned_bytes(cfg, 'pin') == 2 * GiB
    assert images.planned_bytes(cfg, 'control') == 10 * GiB  # no control measured yet
    proc = FakeProc(finish_after=1)
    runner2 = FakeRunner(answers=[(['docker', 'image', 'inspect'], _inspect_answer(2 * GiB))])
    images.build_image(cfg, 'pin', tmp_path, 'hti-pin:v0.23.6', docker=DockerCLI(runner2),
                       statvfs=statvfs, popen=lambda argv: proc, sleep=lambda s: None)


def test_measured_image_sizes_recorded(tmp_path):
    cfg = _cfg(tmp_path)
    statvfs = SeqStatvfs('/var/lib/docker', [FakeStatvfs(used=10 * GiB, avail=900 * GiB)])
    seen = []
    runner = FakeRunner(answers=[(['docker', 'image', 'inspect', 'hti-pin:v0.23.6'], _inspect_answer(3 * GiB)),
                                 (['docker', 'image', 'inspect', 'hti-control-u2:v0.23.6'],
                                  _inspect_answer(3 * GiB + 5_000_000, 'control', 'sha256:ccc'))])

    def popen(argv):
        seen.append(argv)
        return FakeProc(finish_after=1)

    images.build_image(cfg, 'pin', tmp_path, 'hti-pin:v0.23.6', docker=DockerCLI(runner), statvfs=statvfs,
                       popen=popen, sleep=lambda s: None)
    images.build_image(cfg, 'control', tmp_path, 'hti-control-u2:v0.23.6', docker=DockerCLI(runner),
                       statvfs=statvfs, popen=popen, sleep=lambda s: None)
    sizes = json.loads((cfg.root / 'image-sizes.json').read_text())
    assert sizes['hti-pin:v0.23.6'] == {'id': 'sha256:aaa', 'role': 'pin', 'size': 3 * GiB}
    assert sizes['hti-control-u2:v0.23.6']['added_over_pin'] == 5_000_000
    # builds run through the dedicated builder and carry the role label
    assert all('--builder' in a and a[a.index('--builder') + 1] == 'hti-builder' for a in seen)
    assert 'hti.role=pin' in seen[0] and 'hti.role=control' in seen[1]


def test_build_failure_is_reported_and_partial_tag_removed(tmp_path):
    cfg = _cfg(tmp_path)
    statvfs = SeqStatvfs('/var/lib/docker', [FakeStatvfs(used=10 * GiB, avail=900 * GiB)])
    runner = FakeRunner()
    with pytest.raises(images.BuildFailed):
        images.build_image(cfg, 'pin', tmp_path, 'hti-pin:v0.23.6', docker=DockerCLI(runner), statvfs=statvfs,
                           popen=lambda argv: FakeProc(finish_after=1, rc=1), sleep=lambda s: None)
    assert ['docker', 'image', 'rm', '-f', 'hti-pin:v0.23.6'] in runner.calls


@pytest.mark.host
def test_build_pin_on_host_under_watcher(host_gate):
    tag = images.build_pin(host_gate.config, pin_clone=host_gate.pin_clone)
    sizes = json.loads((host_gate.config.root / 'image-sizes.json').read_text())
    assert sizes[tag]['size'] > 0


def _refusing_cli(tmp_path, root, live):
    from hti.__main__ import main
    cfg = write_config(tmp_path, root, live_roots=[str(live)])
    return main(['image', 'build-pin', '--config', str(cfg), '--pin-clone', str(tmp_path / 'clone')])


def test_image_build_refuses_missing_root_and_creates_nothing(tmp_path, monkeypatch, capsys):
    """Review M1: hti image goes through the run-root guard first; a missing root is never created."""
    calls = []
    monkeypatch.setattr(images, 'DockerCLI', lambda *a, **k: DockerCLI(FakeRunner(calls=calls)))
    root = tmp_path / 'absent-root'
    assert _refusing_cli(tmp_path, root, tmp_path / 'x') == 2
    assert not root.exists() and calls == []
    assert 'does not exist' in capsys.readouterr().err


def test_image_build_refuses_root_under_a_live_root(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(images, 'DockerCLI', lambda *a, **k: DockerCLI(FakeRunner(calls=calls)))
    live = tmp_path / 'live'
    live.mkdir()
    before = sorted(p.relative_to(live) for p in live.rglob('*'))
    assert _refusing_cli(tmp_path, live / 'run', live) == 2
    assert sorted(p.relative_to(live) for p in live.rglob('*')) == before and calls == []
    (live / 'run').mkdir()
    assert _refusing_cli(tmp_path, live / 'run', live) == 2
    assert list((live / 'run').iterdir()) == [] and calls == []


def test_build_image_refuses_bad_root_before_any_docker_call(tmp_path):
    cfg = hti_config.load(write_config(tmp_path, tmp_path / 'absent', live_roots=[str(tmp_path / 'x')]))
    runner = FakeRunner()
    with pytest.raises(Refused, match='does not exist'):
        images.build_image(cfg, 'pin', tmp_path, 'hti-pin:v0.23.6', docker=DockerCLI(runner),
                           popen=lambda a: FakeProc(finish_after=0), sleep=lambda s: None)
    assert runner.calls == [] and not (tmp_path / 'absent').exists()


@pytest.mark.parametrize('rc', [0, 1])
def test_build_context_created_under_root_build_and_removed_afterwards(tmp_path, monkeypatch, rc):
    cfg = _cfg(tmp_path)
    made = []

    def fake_export(cfg_, clone, dest):
        assert dest.parent == cfg.root / 'build'
        assert dest.parent.is_dir() and not dest.exists()
        dest.mkdir()
        (dest / 'Dockerfile').write_text('FROM scratch\n')
        made.append(dest)
        return dest

    monkeypatch.setattr(images, 'export_pin', fake_export)
    runner = FakeRunner(answers=[(['docker', 'image', 'inspect'], _inspect_answer(100))])
    statvfs = SeqStatvfs('/var/lib/docker', [FakeStatvfs(used=10 * GiB, avail=90 * GiB)])
    monkeypatch.setattr(images, 'build_image', _wrap_build(images.build_image, statvfs, rc))
    if rc == 0:
        images.build_pin(cfg, tmp_path / 'clone', docker=DockerCLI(runner))
    else:
        with pytest.raises(images.BuildFailed):
            images.build_pin(cfg, tmp_path / 'clone', docker=DockerCLI(runner))
    assert made and not made[0].exists(), 'the build context is removed after the build'


def _wrap_build(real, statvfs, rc):
    def wrapped(*a, **k):
        k.update(statvfs=statvfs, popen=lambda argv: FakeProc(finish_after=0, rc=rc), sleep=lambda s: None)
        return real(*a, **k)
    return wrapped


def test_build_sampler_uses_the_observer_dockerfile_and_reports_the_image_id(tmp_path, monkeypatch):
    """D-3: the py-spy sampler is built locally, disk-gated, and referenced by its image ID."""
    cfg = _cfg(tmp_path)
    seen = {}

    def fake_build_image(cfg_, role, context, tag, docker=None, dockerfile=None, **kw):
        seen.update(role=role, context=context, tag=tag, dockerfile=dockerfile)
        return {'id': 'sha256:' + 'c' * 64, 'role': role, 'size': 1}
    monkeypatch.setattr(images, 'build_image', fake_build_image)
    runner = FakeRunner([(['docker', 'buildx', 'inspect'], Result(0))])
    out = images.build_sampler(cfg, docker=DockerCLI(runner))
    assert seen['role'] == 'sampler' and seen['tag'] == images.SAMPLER_TAG
    assert seen['dockerfile'].name == 'Dockerfile' and seen['dockerfile'].parent.name == 'observer'
    assert out == {'tag': images.SAMPLER_TAG, 'stacks_image': 'sha256:' + 'c' * 64}


def test_sampler_role_is_purged_with_the_other_hti_images():
    assert 'sampler' in images.ROLES
