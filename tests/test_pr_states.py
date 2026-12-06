"""Task 3: per-PR state decisions (V-03, V-04, V-05, V-08, V-09)."""
import os

import pytest

from conftest import PASSING_TEST, FakeProvider, LookupFailed, git


@pytest.fixture
def no_gh(tmp_path, monkeypatch):
    """A `gh` on PATH that records any call and fails, so a call is visible."""
    bindir = tmp_path / "fake-bin"
    bindir.mkdir()
    marker = tmp_path / "gh-called"
    gh = bindir / "gh"
    gh.write_text(f"#!/bin/sh\necho \"$@\" >> {marker}\nexit 1\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return marker


def _seed_destination(fx):
    git(fx.clone, "fetch", "-q", "upstream", "refs/tags/v1.0:refs/tags/v1.0")
    git(fx.clone, "update-ref", "refs/heads/patched/v1.0", fx.base)


def _assert_stopped(fx, code, category, number):
    assert code == 1
    report = fx.last_report()
    assert report["status"] == "stopped"
    assert report["category"] == category
    assert str(number) in report["message"]
    assert fx.dest() == fx.base
    return report


def test_merged_contained_is_skipped(fx, executor):
    fx.write_list([fx.entry(50, fx.pr50_head)])
    provider = FakeProvider({50: fx.meta(50, fx.pr50_head, state="closed", merged=True,
                                         merge_commit=fx.pr50_merge, base=fx.base)})
    code = fx.run(provider=provider, executor=executor)
    assert code == 0
    assert fx.dest() == fx.pin
    [pr] = fx.last_report()["prs"]
    assert pr["decision"] == "skipped-contained"
    assert pr["evidence"]["merge_commit"] == fx.pr50_merge
    assert pr["applied_commits"] == []
    assert executor.calls == []


def test_merged_missing_from_pin_stops(fx, executor, no_gh):
    _seed_destination(fx)
    [head] = fx.make_pr(103, [{"src/late.txt": "late\n"}])
    merge = fx.merge_after_pin(head)
    fx.write_list([fx.entry(103, head)])
    provider = FakeProvider({103: fx.meta(103, head, state="closed", merged=True, merge_commit=merge)})
    code = fx.run(provider=provider, executor=executor)
    report = _assert_stopped(fx, code, "merged-not-in-pin", 103)
    [pr] = report["prs"]
    eq = pr["equivalence"]
    assert eq["ran"] is True
    assert "--diff-file" in eq["argv"]
    assert "--source-repo" in eq["argv"] and "NousResearch/hermes-agent" in eq["argv"]
    assert eq["exit"] == 1  # the change is not in the pin
    assert provider.calls == [103]
    assert not no_gh.exists()


@pytest.mark.parametrize("merge_commit", [None, "f" * 40])
def test_merged_with_missing_merge_object_stops_unknown(fx, executor, merge_commit):
    _seed_destination(fx)
    [head] = fx.make_pr(104, [{"src/x.txt": "x\n"}])
    fx.write_list([fx.entry(104, head)])
    provider = FakeProvider({104: fx.meta(104, head, state="closed", merged=True, merge_commit=merge_commit)})
    code = fx.run(provider=provider, executor=executor)
    _assert_stopped(fx, code, "containment-unknown", 104)


def test_closed_unmerged_without_record_stops(fx, executor):
    _seed_destination(fx)
    [head] = fx.make_pr(105, [{"src/x.txt": "x\n"}])
    fx.write_list([fx.entry(105, head)])
    provider = FakeProvider({105: fx.meta(105, head, state="closed")})
    code = fx.run(provider=provider, executor=executor)
    _assert_stopped(fx, code, "closed-unmerged", 105)


def _kept(head):
    return {"decided_by": "Seth", "date": "2026-12-05", "reference": "fixture keep", "last_head": head}


def test_kept_closed_with_matching_last_head_is_carried(fx, executor):
    [head] = fx.make_pr(106, [{"src/kept.txt": "kept\n", "tests/test_kept.py": PASSING_TEST}])
    fx.write_list([fx.entry(106, head, kept_closed=_kept(head))])
    provider = FakeProvider({106: fx.meta(106, head, state="closed")})
    code = fx.run(provider=provider, executor=executor)
    assert code == 0
    [pr] = fx.last_report()["prs"]
    assert pr["decision"] == "carried"
    assert pr["source_kind"] == "kept-closed"
    assert pr["source_head"] == head
    assert f"Patch-Source: kept-closed 106 {head}" in git(fx.clone, "log", "-1", "--format=%B", fx.dest())
    assert fx.verify(provider=FakeProvider({106: fx.meta(106, head, state="closed")})) == 0


def test_kept_closed_with_mismatched_last_head_stops(fx, executor):
    _seed_destination(fx)
    [old, new] = fx.make_pr(107, [{"src/a.txt": "a\n"}, {"src/b.txt": "b\n"}])
    fx.write_list([fx.entry(107, new, kept_closed=_kept(old))])
    provider = FakeProvider({107: fx.meta(107, new, state="closed")})
    code = fx.run(provider=provider, executor=executor)
    _assert_stopped(fx, code, "closed-unmerged", 107)


@pytest.mark.parametrize("variant", ["not-found", "wrong-base"])
def test_unknown_pr_or_wrong_base_repo_stops(fx, executor, variant):
    _seed_destination(fx)
    [head] = fx.make_pr(108, [{"src/x.txt": "x\n"}])
    fx.write_list([fx.entry(108, head)])
    meta = None if variant == "not-found" else fx.meta(108, head, base_repo="someone/else")
    code = fx.run(provider=FakeProvider({108: meta}), executor=executor)
    _assert_stopped(fx, code, "unknown-pr", 108)


def test_lookup_failure_stops_naming_pr(fx, executor):
    _seed_destination(fx)
    [head] = fx.make_pr(109, [{"src/x.txt": "x\n"}])
    fx.write_list([fx.entry(109, head)])
    provider = FakeProvider({109: LookupFailed("HTTP 502")})
    code = fx.run(provider=provider, executor=executor)
    _assert_stopped(fx, code, "lookup-failed", 109)
