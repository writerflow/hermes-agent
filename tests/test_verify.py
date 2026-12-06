"""Task 7: `verify` rebuilds a built branch commit by commit and compares trees (V-11, V-11b)."""
import pytest

from conftest import PASSING_TEST, FakeProvider, git

REF = "refs/heads/patched/v1.0"


@pytest.fixture
def built(fx, executor):
    [h1] = fx.make_pr(701, [{"src/a.txt": "a\n", "tests/test_a701.py": PASSING_TEST}])
    h2_first, h2 = fx.make_pr(702, [{"src/b.txt": "b\n"}, {"src/b.txt": "b2\n", "tests/test_b702.py": PASSING_TEST}])
    fx.write_list([fx.entry(701, h1), fx.entry(702, h2)])
    provider = FakeProvider({701: fx.meta(701, h1), 702: fx.meta(702, h2)})
    assert fx.run(provider=provider, executor=executor) == 0
    fx.heads = {701: h1, 702: h2}
    fx.provider = provider
    return fx


def _fresh_provider(fx):
    return FakeProvider({n: fx.meta(n, h) for n, h in fx.heads.items()})


def _set_dest(fx, sha):
    git(fx.clone, "update-ref", REF, sha)


def _commit_tree(fx, tree, *parents, message):
    args = ["commit-tree", tree]
    for p in parents:
        args += ["-p", p]
    return git(fx.clone, *args, "-m", message)


def test_verify_passes_on_untouched_built_branch(built, capsys):
    capsys.readouterr()
    assert built.verify(provider=_fresh_provider(built)) == 0
    assert "PASS" in capsys.readouterr().out


def test_verify_refuses_extra_commit(built, capsys):
    dest = built.dest()
    extra = _commit_tree(built, f"{dest}^{{tree}}", dest, message="hand-made commit")
    _set_dest(built, extra)
    capsys.readouterr()
    assert built.verify(provider=_fresh_provider(built)) == 1
    out = capsys.readouterr().out
    assert extra in out


def test_verify_refuses_amended_commit_with_kept_trailer(built, capsys):
    dest = built.dest()
    message = git(built.clone, "log", "-1", "--format=%B", dest)
    assert "Patch-Source: open 702" in message
    # Same parent and message, different content.
    wt = built.root / "amend-wt"
    git(built.clone, "worktree", "add", "-q", "--detach", str(wt), dest)
    (wt / "src" / "b.txt").write_text("tampered\n")
    git(wt, "commit", "-q", "-a", "--amend", "--no-edit")
    amended = git(wt, "rev-parse", "HEAD")
    git(built.clone, "worktree", "remove", "--force", str(wt))
    assert git(built.clone, "log", "-1", "--format=%B", amended) == message
    _set_dest(built, amended)
    capsys.readouterr()
    assert built.verify(provider=_fresh_provider(built)) == 1
    out = capsys.readouterr().out
    assert amended in out
    assert "tree" in out


def test_verify_refuses_source_not_on_list(built, capsys):
    built.write_list([built.entry(701, built.heads[701])])
    capsys.readouterr()
    assert built.verify(provider=_fresh_provider(built)) == 1
    out = capsys.readouterr().out
    assert "702" in out and "not on the list" in out


def test_verify_refuses_first_parent_not_pin(built, capsys):
    off = _commit_tree(built, f"{built.base}^{{tree}}", built.base, message="not from the pin")
    _set_dest(built, off)
    capsys.readouterr()
    assert built.verify(provider=_fresh_provider(built)) == 1
    assert "pin" in capsys.readouterr().out


def test_verify_refuses_merge_commit_on_branch(built, capsys):
    dest = built.dest()
    merge = _commit_tree(built, f"{dest}^{{tree}}", dest, built.base, message="merge")
    _set_dest(built, merge)
    capsys.readouterr()
    assert built.verify(provider=_fresh_provider(built)) == 1
    out = capsys.readouterr().out
    assert merge in out and "parents" in out


def test_verify_refuses_source_not_in_current_pr(built, capsys):
    # PR 702 moved after the build: its current commit list no longer holds the carried commits.
    [moved] = built.make_pr(702, [{"src/b.txt": "b3\n", "tests/test_b702.py": PASSING_TEST}])
    provider = FakeProvider({701: built.meta(701, built.heads[701]), 702: built.meta(702, moved)})
    capsys.readouterr()
    assert built.verify(provider=provider) == 1
    assert "source not in current PR" in capsys.readouterr().out


def test_verify_refuses_source_kind_that_does_not_match_entry(built, capsys):
    # The list now says PR 701 is carried as a pin-adjusted version; the branch says "open".
    record = {"branch": "pin-adjusted/v1.0/pr-701", "head": built.heads[701],
              "based_on_head": built.heads[701], "reason": "fixture", "review": "fixture"}
    built.write_list([built.entry(701, built.heads[701], pin_adjusted=record),
                      built.entry(702, built.heads[702])])
    first = git(built.clone, "rev-list", "--reverse", f"{built.pin}..{built.dest()}").split()[0]
    capsys.readouterr()
    assert built.verify(provider=_fresh_provider(built)) == 1
    out = capsys.readouterr().out
    assert first in out
    assert "source kind open does not match" in out
