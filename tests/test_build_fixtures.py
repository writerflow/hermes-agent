"""Task 1 tracer bullet (V-02): one clean open PR, end to end."""
from pathlib import Path

from conftest import TOOL_ROOT, FakeProvider, git, needs_file_test

from patch_builder.listfile import load_list


def test_clean_open_pr_applies_and_reports_tests(fx, executor):
    shas = fx.make_pr(101, [{"src/feature.txt": "feature\n", "tests/test_feature.py": needs_file_test("src/feature.txt")}])
    head = shas[-1]
    fx.write_list([fx.entry(101, head)])
    provider = FakeProvider({101: fx.meta(101, head)})

    code = fx.run(provider=provider, executor=executor)

    assert code == 0
    dest = fx.dest()
    assert dest is not None
    # First-parent chain reaches the pin, exactly one commit past it.
    assert git(fx.clone, "rev-list", "--count", f"{fx.pin}..{dest}") == "1"
    assert git(fx.clone, "rev-parse", f"{dest}^") == fx.pin
    assert git(fx.clone, "show", f"{dest}:src/feature.txt") == "feature"
    message = git(fx.clone, "log", "-1", "--format=%B", dest)
    assert f"(cherry picked from commit {head})" in message
    assert f"Patch-Source: open 101 {head}" in message

    report = fx.last_report()
    assert report["schema"] == 1
    assert report["status"] == "succeeded"
    assert report["exit_code"] == 0
    [pr] = report["prs"]
    assert pr["number"] == 101
    assert pr["decision"] == "carried"
    assert pr["source_kind"] == "open"
    assert pr["test_paths"] == ["tests/test_feature.py"]
    assert pr["test_exit"] == 0
    assert pr["applied_commits"] == [{"source": head, "new": dest}]
    assert report["destination"]["readback"] == dest
    assert report["destination"]["new"] == dest
    assert report["tree"] == git(fx.clone, "rev-parse", f"{dest}^{{tree}}")
    assert executor.calls and executor.calls[0][1] == ["tests/test_feature.py"]
    assert fx.verify(provider=FakeProvider({101: fx.meta(101, head)})) == 0

    run_dir = fx.reports()[-1]
    for name in ("initial.json", "about-to-update.json", "report.json", "report.md"):
        assert (run_dir / name).is_file(), name
    assert not (run_dir / "worktree").exists()
    assert not list(run_dir.glob("export-*"))
    # The lock is released.
    assert not (fx.clone / ".git" / "patch-build.lock").exists()


def test_repo_patches_yaml_is_valid():
    plist = load_list(TOOL_ROOT / "patches.yaml")
    assert plist.schema == 1
    assert plist.upstream == "NousResearch/hermes-agent"
    assert plist.pin.tag == "v0.23.6"
    assert plist.pin.commit == "a6d60eda2aa6d0bf59189a79647ca8e35600a141"
    assert plist.pin.decided_by == "Seth"
    # U3 (WRI-2707) then U4 (WRI-2708), each at the head that passed our internal review.
    assert [(e.number, e.reviewed_head) for e in plist.prs] == [
        (165685, "06f59a6ddeb07e4f2a6351eba8974b84d345a96d"),
        (165096, "07349893b24be30ce7a219a8a2c94474f2eec65a"),
    ]
