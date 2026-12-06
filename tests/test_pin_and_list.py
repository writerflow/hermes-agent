"""Task 2: pin binding and list validation (V-01, V-13, V-15 input half)."""
import pytest

from conftest import FakeProvider, git


def _no_build_refs(fx):
    return git(fx.clone, "for-each-ref", "refs/patch-build/") == ""


def test_tag_moved_to_other_commit_stops_pin_mismatch(fx, executor):
    fx.move_tag(fx.base)
    fx.write_list([])
    code = fx.run(provider=FakeProvider(), executor=executor)
    assert code == 1
    report = fx.last_report()
    assert report["status"] == "stopped"
    assert report["category"] == "pin-mismatch"
    assert _no_build_refs(fx)
    assert fx.dest() is None


@pytest.mark.parametrize("change", ["missing", "adrian", "empty-reference"])
def test_list_without_seth_pin_record_stops(fx, executor, change):
    pin = {"tag": "v1.0", "commit": fx.pin, "decided_by": "Seth", "decided_on": "2026-12-05",
           "reference": "fixture decision"}
    if change == "missing":
        del pin["decided_by"]
    elif change == "adrian":
        pin["decided_by"] = "Adrian"
    else:
        pin["reference"] = ""
    fx.write_list([], pin=pin)
    code = fx.run(provider=FakeProvider(), executor=executor)
    assert code == 1
    report = fx.last_report()
    assert report["status"] == "stopped"
    assert report["category"] == "pin-record"
    # No fetch was attempted: the working clone has no tag ref and no FETCH_HEAD.
    assert git(fx.clone, "for-each-ref", "refs/tags/") == ""
    assert not (fx.clone / ".git" / "FETCH_HEAD").exists()
    assert fx.dest() is None


def test_empty_list_builds_the_pin(fx, executor):
    fx.write_list([])
    code = fx.run(provider=FakeProvider(), executor=executor)
    assert code == 0
    assert fx.dest() == fx.pin
    report = fx.last_report()
    assert report["status"] == "succeeded"
    assert report["prs"] == []
    assert executor.calls == []


def _bad(fx, kind):
    head = "a" * 40
    good = {"number": 101, "reviewed_head": head}
    prs = [dict(good)]
    top = {}
    if kind == "unknown-key":
        prs[0]["colour"] = "blue"
        field = "prs[0].colour"
    elif kind == "duplicate":
        prs.append(dict(good))
        field = "prs[1].number"
    elif kind == "zero":
        prs[0]["number"] = 0
        field = "prs[0].number"
    elif kind == "short-commit":
        prs[0]["reviewed_head"] = "abc1234"
        field = "prs[0].reviewed_head"
    elif kind == "dotdot":
        prs[0]["extra_tests"] = ["tests/../secret.py"]
        field = "prs[0].extra_tests[0]"
    elif kind == "dash":
        prs[0]["extra_tests"] = ["-x"]
        field = "prs[0].extra_tests[0]"
    elif kind == "absolute":
        prs[0]["extra_tests"] = ["/etc/passwd"]
        field = "prs[0].extra_tests[0]"
    elif kind == "schema2":
        top["schema"] = 2
        field = "schema"
    else:
        raise AssertionError(kind)
    return prs, top, field


@pytest.mark.parametrize("kind", ["unknown-key", "duplicate", "zero", "short-commit", "dotdot", "dash",
                                  "absolute", "schema2"])
def test_bad_list_input_is_named(fx, executor, kind):
    git(fx.clone, "fetch", "-q", "upstream", f"refs/tags/v1.0:refs/tags/v1.0")
    git(fx.clone, "update-ref", "refs/heads/patched/v1.0", fx.base)
    prs, top, field = _bad(fx, kind)
    fx.write_list(prs, **top)
    provider = FakeProvider()
    code = fx.run(provider=provider, executor=executor)
    assert code == 3
    report = fx.last_report()
    assert report["status"] == "error"
    assert report["category"] == "bad-list"
    assert field in report["message"]
    assert fx.dest() == fx.base
    assert provider.calls == []
