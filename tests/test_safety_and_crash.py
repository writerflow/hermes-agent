"""Task 8: live install untouched, concurrency and Unknown after a crash (V-14, V-15, V-15b)."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from conftest import PASSING_TEST, FakeProvider, Fixture, Sentinel, git, run_builder, tree_hash
from patch_builder import guard, lock as lockmod
from patch_builder.lock import process_start_time
from patch_builder.report import Report

REF = "refs/heads/patched/v1.0"


def _seed(fx, value=None):
    git(fx.clone, "fetch", "-q", "upstream", "refs/tags/v1.0:refs/tags/v1.0")
    git(fx.clone, "update-ref", REF, value or fx.base)


def _local_sentinel(root: Path) -> Sentinel:
    live_root = root / "dot-hermes"
    live_install = live_root / "hermes-agent"
    live_install.mkdir(parents=True)
    (live_root / "config.yaml").write_text("local sentinel\n")
    return Sentinel(live_install, live_root, "")


def test_report_root_inside_live_install_is_refused(fx, executor, capsys):
    fx.write_list([])
    before = tree_hash(fx.sentinel.live_root)
    code = fx.run(provider=FakeProvider(), executor=executor, report_root=fx.sentinel.live_install / "reports")
    assert code == 3
    assert "live-path" in capsys.readouterr().out
    assert tree_hash(fx.sentinel.live_root) == before
    assert not (fx.sentinel.live_install / "reports").exists()
    assert fx.dest() is None


def test_clone_inside_live_root_is_refused(tmp_path, executor, capsys):
    sentinel = _local_sentinel(tmp_path / "local")
    work = sentinel.live_root / "work"
    work.mkdir()
    fx = Fixture(work, sentinel)
    fx.write_list([])
    outside_reports = tmp_path / "reports-outside"
    before = tree_hash(sentinel.live_root)
    code = fx.run(provider=FakeProvider(), executor=executor, report_root=outside_reports)
    assert code == 3
    assert "live-path" in capsys.readouterr().out
    assert tree_hash(sentinel.live_root) == before
    assert not outside_reports.exists()


def test_linked_worktree_of_live_repo_is_refused(fx, executor, tmp_path, capsys):
    sentinel = _local_sentinel(tmp_path / "local")
    live = sentinel.live_install
    git(live, "init", "-q", "-b", "main")
    (live / "f.txt").write_text("live\n")
    git(live, "add", "-A")
    git(live, "commit", "-q", "-m", "live")
    git(live, "remote", "add", "upstream", str(fx.upstream))
    linked = tmp_path / "linked"
    git(live, "worktree", "add", "-q", "--detach", str(linked), "HEAD")
    before = tree_hash(sentinel.live_root)
    fx.write_list([])
    argv = ["build", "--list", str(fx.list_path), "--destination", REF, "--report-root", str(fx.report_root)]
    code = run_builder(argv, sentinel, provider=FakeProvider(), executor=executor, cwd=linked)
    out = capsys.readouterr().out
    assert code == 3
    assert "live-path" in out
    assert str(live / ".git") in out
    assert not (live / ".git" / "patch-build.lock").exists()
    assert tree_hash(sentinel.live_root) == before
    assert fx.reports() == []


def test_verify_is_guarded_too(fx, tmp_path, capsys):
    sentinel = _local_sentinel(tmp_path / "local")
    live = sentinel.live_install
    git(live, "init", "-q", "-b", "main")
    (live / "f.txt").write_text("live\n")
    git(live, "add", "-A")
    git(live, "commit", "-q", "-m", "live")
    before = tree_hash(sentinel.live_root)
    fx.write_list([])
    argv = ["verify", "--list", str(fx.list_path), "--ref", "HEAD"]
    code = run_builder(argv, sentinel, provider=FakeProvider(), cwd=live)
    assert code == 3
    assert "live-path" in capsys.readouterr().out
    assert tree_hash(sentinel.live_root) == before


def test_bind_alias_is_refused_by_identity():
    ids = {"/home/u/.hermes": (2049, 11), "/alias/hermes": (2049, 11), "/home/u/.hermes/hermes-agent": (2049, 12)}

    def fake_stat(path):
        path = os.fspath(path)
        if path in ids:
            dev, ino = ids[path]
            return os.stat_result((0o40755, ino, dev, 1, 0, 0, 0, 0, 0, 0))
        raise FileNotFoundError(path)

    live = [Path("/home/u/.hermes/hermes-agent"), Path("/home/u/.hermes")]
    candidate = Path("/alias/hermes/reports/x")
    # Path text alone would not see it.
    assert not any(str(candidate).startswith(str(p)) for p in live)
    hit = guard.check_write_roots([candidate], live, stat=fake_stat)
    assert hit is not None
    assert hit.candidate == candidate
    assert hit.live_path == Path("/home/u/.hermes")
    assert guard.check_write_roots([Path("/elsewhere/reports")], live, stat=fake_stat) is None


def test_default_live_paths_come_from_password_database(monkeypatch):
    monkeypatch.setenv("HOME", "/somewhere/else")

    class Pw:
        pw_dir = "/fake/home"

    install, root = guard.default_live_paths(getpwuid=lambda uid: Pw(), getuid=lambda: 1234)
    assert install == Path("/fake/home/.hermes/hermes-agent")
    assert root == Path("/fake/home/.hermes")


def _remote_refs(path):
    return subprocess.run(["git", "ls-remote", str(path)], capture_output=True, text=True, check=True).stdout


def test_build_never_pushes(fx, executor):
    [h] = fx.make_pr(801, [{"src/x.txt": "x\n", "tests/test_x.py": PASSING_TEST}])
    fx.push_fork_branch("existing", fx.pin)
    fork_before, upstream_before = _remote_refs(fx.fork), _remote_refs(fx.upstream)
    fx.write_list([fx.entry(801, h)])
    assert fx.run(provider=FakeProvider({801: fx.meta(801, h)}), executor=executor) == 0
    assert _remote_refs(fx.fork) == fork_before
    assert _remote_refs(fx.upstream) == upstream_before


def test_checked_out_destination_is_refused(fx, executor):
    _seed(fx)
    git(fx.clone, "switch", "-q", "patched/v1.0")
    fx.write_list([])
    code = fx.run(provider=FakeProvider(), executor=executor)
    assert code == 1
    assert fx.last_report()["category"] == "destination-checked-out"
    assert fx.dest() == fx.base


def test_destination_moved_during_run_is_cas_refused(fx, executor):
    _seed(fx)
    [h] = fx.make_pr(802, [{"src/x.txt": "x\n", "tests/test_x.py": PASSING_TEST}])
    fx.write_list([fx.entry(802, h)])
    third = fx.pr50_merge
    provider = FakeProvider({802: fx.meta(802, h)},
                            on_reread=lambda: git(fx.clone, "update-ref", REF, third))
    code = fx.run(provider=provider, executor=executor)
    assert code == 1
    report = fx.last_report()
    assert report["category"] == "destination-moved"
    assert report["destination"]["readback"] == third
    assert third in report["message"]
    assert fx.dest() == third


def test_head_drift_between_reads_stops(fx, executor):
    _seed(fx)
    [h, h2] = fx.make_pr(803, [{"src/x.txt": "x\n", "tests/test_x.py": PASSING_TEST}, {"src/y.txt": "y\n"}])
    fx.write_list([fx.entry(803, h)])
    # The first read sees only the first commit; the re-read sees the PR moved on.
    first = fx.meta(803, h, commits=fx.commits_meta(h))
    git(fx.author, "push", "-q", "-f", str(fx.upstream), f"{h}:refs/pull/803/head")
    provider = FakeProvider({803: first}, drift={803: fx.meta(803, h2)})
    code = fx.run(provider=provider, executor=executor)
    assert code == 1
    report = fx.last_report()
    assert report["category"] == "head-drift"
    assert h in report["message"] and h2 in report["message"]
    assert fx.dest() == fx.base


def _write_lock(fx, run_id, pid, start):
    path = fx.clone / ".git" / "patch-build.lock"
    path.write_text(json.dumps({"run_id": run_id, "pid": pid, "start_time": start}))
    return path


def test_live_lock_exits_busy(fx, executor):
    fx.write_list([])
    path = _write_lock(fx, "20261201T000000Z-0000live", os.getpid(), process_start_time(os.getpid()))
    body = path.read_text()
    code = fx.run(provider=FakeProvider(), executor=executor)
    assert code == 5
    report = fx.last_report()
    assert report["status"] == "busy"
    assert "20261201T000000Z-0000live" in report["message"]
    assert path.read_text() == body


PRIOR = "20261201T000000Z-deadbeef"


@pytest.mark.parametrize("case", ["a-not-updated", "b-updated", "c-third", "d-no-initial"])
def test_stale_lock_reconciles_prior_outcome(fx, executor, monkeypatch, case):
    old, new, third = fx.base, fx.pr50_head, fx.pr50_merge
    current = {"a-not-updated": old, "b-updated": new, "c-third": third, "d-no-initial": old}[case]
    _seed(fx, current)
    if case != "d-no-initial":
        prior = fx.report_root / PRIOR
        prior.mkdir()
        (prior / "initial.json").write_text(json.dumps({"schema": 1, "run_id": PRIOR,
                                                        "destination": {"ref": REF, "old": old}}))
        if case == "b-updated":
            (prior / "about-to-update.json").write_text(json.dumps({"schema": 1, "run_id": PRIOR, "ref": REF,
                                                                    "old": old, "new": new}))
    _write_lock(fx, PRIOR, os.getpid(), "1")  # our PID, wrong start time: the holder is gone

    seen = {}
    real_break = lockmod.break_stale

    def checking_break(git_dir, run_id, prior):
        files = list(fx.report_root.glob(f"*/prior-outcome.json"))
        seen["prior_written_first"] = len(files) == 1
        return real_break(git_dir, run_id, prior)

    monkeypatch.setattr(lockmod, "break_stale", checking_break)
    fx.write_list([])
    code = fx.run(provider=FakeProvider(), executor=executor)

    expected = {"a-not-updated": "not-updated", "b-updated": "updated-report-missing",
                "c-third": "moved-by-someone-else", "d-no-initial": "unknown-no-initial-report"}[case]
    report = fx.last_report()
    prior_rec = report["prior_run"]
    assert prior_rec["outcome"] == expected
    assert prior_rec["run_id"] == PRIOR
    assert prior_rec["current"] == current
    if case != "d-no-initial":
        assert prior_rec["old"] == old
    assert prior_rec["new"] == (new if case == "b-updated" else None)
    assert seen["prior_written_first"] is True
    # The destination was not reset: this run started from what it found.
    assert report["destination"]["old"] == current
    assert report["status"] == "succeeded"
    assert code == (0 if case == "a-not-updated" else 4)
    run_dir = fx.reports()[-1]
    assert (run_dir / "stale-lock.json").is_file()
    assert not (fx.clone / ".git" / "patch-build.lock").exists()


def test_report_unwritable_before_update_means_no_update(fx, executor, monkeypatch):
    _seed(fx)

    def fail(self, old, new):
        raise OSError("disk full (simulated)")

    monkeypatch.setattr(Report, "write_about_to_update", fail)
    fx.write_list([])
    code = fx.run(provider=FakeProvider(), executor=executor)
    assert code == 1
    assert fx.last_report()["category"] == "report-unwritable"
    assert fx.dest() == fx.base


def test_symlink_then_dotdot_into_live_root_is_refused(fx, executor, tmp_path, capsys):
    # `link/..` is the link target's parent for the kernel, but text-level `..` collapsing
    # would read it as `elsewhere`. The guard must follow the kernel.
    sentinel = _local_sentinel(tmp_path / "local")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "link").symlink_to(sentinel.live_install)
    fx.write_list([])
    before = tree_hash(sentinel.live_root)
    argv = ["build", "--list", str(fx.list_path), "--destination", REF,
            "--report-root", f"{elsewhere}/link/../reports"]
    code = run_builder(argv, sentinel, provider=FakeProvider(), executor=executor, cwd=fx.clone)
    assert code == 3
    assert "live-path" in capsys.readouterr().out
    assert tree_hash(sentinel.live_root) == before
    assert not (sentinel.live_root / "reports").exists()
    assert not (elsewhere / "reports").exists()


def test_second_breaker_does_not_take_a_fresh_lock(tmp_path):
    # Both runs saw the same stale holder; A broke it first and holds a live lock.
    path = tmp_path / "patch-build.lock"
    path.write_text(json.dumps({"run_id": "dead", "pid": os.getpid(), "start_time": "1"}))
    a = lockmod.acquire(tmp_path, "run-a")
    b = lockmod.acquire(tmp_path, "run-b")
    assert isinstance(a, lockmod.Stale) and isinstance(b, lockmod.Stale)
    lock_a, _ = lockmod.break_stale(tmp_path, "run-a", a.prior)
    assert isinstance(lock_a, lockmod.Lock)
    result, renamed = lockmod.break_stale(tmp_path, "run-b", b.prior)
    assert isinstance(result, lockmod.Busy)
    assert json.loads(path.read_text())["run_id"] == "run-a"
    assert renamed is None
    assert sorted(p.name for p in tmp_path.iterdir()) == ["patch-build.lock", "patch-build.lock.stale-run-a"]


def test_unexpected_error_still_writes_the_report(fx):
    _seed(fx)

    class Exploding:
        def run(self, *args, **kwargs):
            raise RuntimeError("executor blew up (simulated)")

    [h] = fx.make_pr(804, [{"src/x.txt": "x\n", "tests/test_x.py": PASSING_TEST}])
    fx.write_list([fx.entry(804, h)])
    code = fx.run(provider=FakeProvider({804: fx.meta(804, h)}), executor=Exploding())
    assert code == 3
    report = fx.last_report()
    assert report["status"] == "error"
    assert report["category"] == "internal-error"
    assert "executor blew up" in report["message"]
    assert fx.dest() == fx.base
    run_dir = fx.reports()[-1]
    assert not (run_dir / "worktree").exists()
    assert not list(run_dir.glob("export-*"))
    assert not (fx.clone / ".git" / "patch-build.lock").exists()


def test_update_ref_failure_is_not_called_a_moved_destination(fx, executor):
    _seed(fx)
    [h] = fx.make_pr(805, [{"src/x.txt": "x\n", "tests/test_x.py": PASSING_TEST}])
    fx.write_list([fx.entry(805, h)])
    # A leftover ref lock makes `git update-ref` fail while the destination still holds old.
    ref_lock = fx.clone / ".git" / "refs" / "heads" / "patched" / "v1.0.lock"
    provider = FakeProvider({805: fx.meta(805, h)}, on_reread=lambda: ref_lock.write_text(""))
    code = fx.run(provider=provider, executor=executor)
    assert code == 1
    report = fx.last_report()
    assert report["category"] == "update-failed"
    assert report["destination"]["readback"] == fx.base
    assert fx.dest() == fx.base
