"""Task 6: pin-adjusted versions and reviewed heads (V-12, V-12b)."""
import pytest

from conftest import PASSING_TEST, FakeProvider, git

BRANCH = "pin-adjusted/v1.0/pr-601"


def _seed_destination(fx):
    git(fx.clone, "fetch", "-q", "upstream", "refs/tags/v1.0:refs/tags/v1.0")
    git(fx.clone, "update-ref", "refs/heads/patched/v1.0", fx.base)


def _adjusted_fixture(fx, start=None):
    """PR 601 written against base conflicts with the pin; its adjusted version starts at `start`."""
    [pr_head] = fx.make_pr(601, [{"src/base.txt": "line one\nline two (pr 601)\nline three\n",
                                  "tests/test_601.py": PASSING_TEST}], base=fx.base)
    [adj] = fx.commit_on(start or fx.pin, [{"src/base.txt": "line one\nline two (pin, pr 601)\nline three\n",
                                            "tests/test_601.py": PASSING_TEST}], "pr 601 adjusted")
    fx.push_fork_branch(BRANCH, adj)
    record = {"branch": BRANCH, "head": adj, "based_on_head": pr_head, "reason": "conflicts with the pin",
              "review": "fixture reviewer, PASS"}
    return pr_head, adj, record


def test_pin_adjusted_branch_is_carried(fx, executor):
    pr_head, adj, record = _adjusted_fixture(fx)
    fx.write_list([fx.entry(601, adj, pin_adjusted=record)])
    provider = FakeProvider({601: fx.meta(601, pr_head, base=fx.base)})
    code = fx.run(provider=provider, executor=executor)
    assert code == 0
    report = fx.last_report()
    assert report["status"] == "succeeded"
    [pr] = report["prs"]
    assert pr["source_kind"] == "pin-adjusted"
    assert pr["source_head"] == adj
    assert pr["applied_commits"][0]["source"] == adj
    dest = fx.dest()
    assert git(fx.clone, "rev-parse", f"{dest}^") == fx.pin
    assert f"Patch-Source: pin-adjusted 601 {adj}" in git(fx.clone, "log", "-1", "--format=%B", dest)
    assert fx.verify(provider=FakeProvider({601: fx.meta(601, pr_head, base=fx.base)})) == 0


def test_pin_adjusted_stale_when_pr_head_moved(fx, executor):
    _seed_destination(fx)
    pr_head, adj, record = _adjusted_fixture(fx)
    [moved] = fx.make_pr(601, [{"src/other.txt": "moved\n"}], base=pr_head)
    fx.write_list([fx.entry(601, adj, pin_adjusted=record)])
    provider = FakeProvider({601: fx.meta(601, moved, base=fx.base)})
    code = fx.run(provider=provider, executor=executor)
    assert code == 1
    report = fx.last_report()
    assert report["category"] == "adjusted-stale"
    assert pr_head in report["message"] and moved in report["message"]
    assert fx.dest() == fx.base


def test_pin_adjusted_branch_not_starting_at_pin_is_refused(fx, executor):
    _seed_destination(fx)
    pr_head, adj, record = _adjusted_fixture(fx, start=fx.base)
    fx.write_list([fx.entry(601, adj, pin_adjusted=record)])
    provider = FakeProvider({601: fx.meta(601, pr_head, base=fx.base)})
    code = fx.run(provider=provider, executor=executor)
    assert code == 1
    report = fx.last_report()
    assert report["category"] == "adjusted-not-at-pin"
    assert "601" in report["message"]
    assert fx.dest() == fx.base


def test_merged_contained_pr_with_adjusted_record_is_skipped_and_says_so(fx, executor):
    record = {"branch": "pin-adjusted/v1.0/pr-50", "head": fx.pr50_head, "based_on_head": fx.pr50_head,
              "reason": "fixture", "review": "fixture"}
    fx.write_list([fx.entry(50, fx.pr50_head, pin_adjusted=record)])
    provider = FakeProvider({50: fx.meta(50, fx.pr50_head, state="closed", merged=True,
                                         merge_commit=fx.pr50_merge, base=fx.base)})
    code = fx.run(provider=provider, executor=executor)
    assert code == 0
    [pr] = fx.last_report()["prs"]
    assert pr["decision"] == "skipped-contained"
    assert "pin-adjusted version has no use" in pr["evidence"]["note"]


def test_unreviewed_head_flags_entry(fx, executor):
    [h] = fx.make_pr(602, [{"src/x.txt": "x\n", "tests/test_x.py": PASSING_TEST}])
    fx.write_list([fx.entry(602, fx.base)])  # reviewed an older head
    code = fx.run(provider=FakeProvider({602: fx.meta(602, h)}), executor=executor)
    assert code == 0
    report = fx.last_report()
    assert report["status"] == "succeeded-unreviewed-heads"
    assert report["prs"][0]["unreviewed_head"] is True
    assert fx.dest() is not None


@pytest.mark.parametrize("reviewed", [False, True])
def test_cumulative_image_entry_is_a_named_not_pass(fx, executor, reviewed):
    _seed_destination(fx)
    [h] = fx.make_pr(603, [{"pyproject.toml": "[project]\nname = 'dep'\n", "tests/test_dep.py": PASSING_TEST}])
    fx.write_list([fx.entry(603, h if reviewed else fx.base, test_image="cumulative")])
    code = fx.run(provider=FakeProvider({603: fx.meta(603, h)}), executor=executor)
    assert code == 2
    report = fx.last_report()
    assert report["status"] == "tests-failed"
    expected = "cumulative-image-not-built" if reviewed else "cumulative-image-unreviewed"
    assert report["prs"][0]["category"] == expected
    assert executor.calls == []
    assert fx.dest() == fx.base
