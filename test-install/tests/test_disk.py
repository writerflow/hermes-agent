from hti import disk
from hti.disk import MountBudget

from helpers import FakeStatvfs, GiB


def test_disk_use_percent_matches_df():
    st = FakeStatvfs(used=378_414_333_952, avail=87_829_331_968, reserved=24_000_000_000)
    assert disk.use_percent(st) == 82
    # df rounds up: 81.0001 % is shown as 82 %.
    assert disk.use_percent(FakeStatvfs(used=810_001, avail=189_999)) == 82
    assert disk.use_percent(FakeStatvfs(used=81, avail=19)) == 81


def _statvfs_by_path(table):
    return lambda path: table[path]


def test_budget_checked_per_mount():
    sda1 = FakeStatvfs(used=378_414_333_952, avail=87_829_331_968)   # 82 %, about 8.6 GB to 83 %
    sdd1 = FakeStatvfs(used=1 * GiB, avail=900 * GiB)                 # nearly empty
    statvfs = _statvfs_by_path({'/var/lib/docker': sda1, '/mnt/scratch': sdd1})

    # A big root budget on the empty run-root disk passes while images stay small.
    ok = disk.check_start([
        MountBudget('docker_root', '/var/lib/docker', 1 * GiB, 83),
        MountBudget('run_root', '/mnt/scratch', 400 * GiB, 90),
    ], statvfs=statvfs)
    assert ok.ok, ok.findings

    # An images budget that lifts sda1 to 83 % refuses, whatever the run-root disk holds.
    bad = disk.check_start([
        MountBudget('docker_root', '/var/lib/docker', 10 * GiB, 83),
        MountBudget('run_root', '/mnt/scratch', 1 * GiB, 90),
    ], statvfs=statvfs)
    assert not bad.ok
    assert [f.mount for f in bad.findings] == ['docker_root']

    # The other way round: the run-root budget is checked against its own mount and limit.
    bad2 = disk.check_start([
        MountBudget('docker_root', '/var/lib/docker', 1 * GiB, 83),
        MountBudget('run_root', '/mnt/scratch', 850 * GiB, 90),
    ], statvfs=statvfs)
    assert not bad2.ok
    assert [f.mount for f in bad2.findings] == ['run_root']


def test_mount_of_finds_the_mount_point(tmp_path):
    assert disk.mount_of('/') == '/'
    m = disk.mount_of(str(tmp_path))
    assert str(tmp_path).startswith(m)
