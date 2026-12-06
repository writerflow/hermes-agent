"""Task 4: commit selection, conflicts and cleanup (V-06, V-07, V-15 topology)."""
import pytest

from conftest import PASSING_TEST, FakeProvider, git
from patch_builder.provider import CommitInfo


def _seed_destination(fx):
    git(fx.clone, "fetch", "-q", "upstream", "refs/tags/v1.0:refs/tags/v1.0")
    git(fx.clone, "update-ref", "refs/heads/patched/v1.0", fx.base)


def _assert_clean_stop(fx, code, category):
    assert code == 1
    report = fx.last_report()
    assert report["status"] == "stopped"
    assert report["category"] == category
    assert fx.dest() == fx.base
    run_dir = fx.reports()[-1]
    assert not (run_dir / "worktree").exists()
    assert not list(run_dir.glob("export-*"))
    # No cherry-pick left in progress anywhere and no run worktree registered.
    assert "worktree" not in git(fx.clone, "worktree", "list")
    assert git(fx.clone, "for-each-ref", "refs/patch-build-src/") == ""
    return report


def test_conflict_with_pin_stops_names_pr_and_keeps_destination(fx, executor):
    _seed_destination(fx)
    # PR 201 was written against base, editing the line the pin changed.
    [h201] = fx.make_pr(201, [{"src/base.txt": "line one\nline two (pr 201)\nline three\n"}], base=fx.base)
    [h202] = fx.make_pr(202, [{"src/later.txt": "later\n", "tests/test_later.py": PASSING_TEST}])
    fx.write_list([fx.entry(201, h201), fx.entry(202, h202)])
    provider = FakeProvider({201: fx.meta(201, h201, base=fx.base), 202: fx.meta(202, h202)})
    code = fx.run(provider=provider, executor=executor)
    report = _assert_clean_stop(fx, code, "conflict")
    assert "201" in report["message"]
    pr = report["prs"][0]
    assert pr["conflict_paths"] == ["src/base.txt"]
    assert pr["conflict_with"] == "pin"
    assert report["not_reached"] == [202]
    assert (fx.reports()[-1] / "logs" / "pr-201.log").is_file()
    assert executor.calls == []


def test_two_prs_conflict_names_both(fx, executor):
    _seed_destination(fx)
    [h301] = fx.make_pr(301, [{"src/shared.txt": "from 301\n", "tests/test_301.py": PASSING_TEST}])
    [h302] = fx.make_pr(302, [{"src/shared.txt": "from 302\n", "tests/test_302.py": PASSING_TEST}])
    fx.write_list([fx.entry(301, h301), fx.entry(302, h302)])
    provider = FakeProvider({301: fx.meta(301, h301), 302: fx.meta(302, h302)})
    code = fx.run(provider=provider, executor=executor)
    report = _assert_clean_stop(fx, code, "conflict")
    assert "302" in report["message"] and "301" in report["message"]
    second = report["prs"][1]
    assert second["conflict_with"] == "PR 301"
    assert "src/shared.txt" in second["conflict_paths"]


@pytest.mark.parametrize("variant", ["merge-commit", "short-list", "wrong-last", "fetched-head-differs"])
def test_nonlinear_or_incomplete_commit_list_stops(fx, executor, variant):
    _seed_destination(fx)
    if variant == "merge-commit":
        [side] = fx.commit_on(fx.pin, [{"src/side.txt": "side\n"}], "side")
        [main] = fx.commit_on(fx.pin, [{"src/main.txt": "main\n"}], "main")
        git(fx.author, "merge", "-q", "--no-ff", "-m", "merge side", side)
        head = git(fx.author, "rev-parse", "HEAD")
        git(fx.author, "push", "-q", "-f", str(fx.upstream), f"{head}:refs/pull/401/head")
        meta = fx.meta(401, head)
    else:
        shas = fx.make_pr(401, [{"src/a.txt": "a\n"}, {"src/b.txt": "b\n", "tests/test_b.py": PASSING_TEST}])
        head = shas[-1]
        full = fx.commits_meta(head)
        if variant == "short-list":
            meta = fx.meta(401, head, commits=full[1:], count=2)
        elif variant == "wrong-last":
            meta = fx.meta(401, head, commits=full[:1], count=1)
        else:
            # The API says the head is the first commit, but pull/401/head holds the second.
            meta = fx.meta(401, shas[0], commits=full[:1], count=1)
    fx.write_list([fx.entry(401, head)])
    code = fx.run(provider=FakeProvider({401: meta}), executor=executor)
    report = _assert_clean_stop(fx, code, "commit-list")
    assert "401" in report["message"]
    assert executor.calls == []
