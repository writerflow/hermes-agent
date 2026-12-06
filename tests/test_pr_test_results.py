"""Task 5: failing, timed-out and untestable PR tests (V-10 and the dependency rule)."""
from conftest import PASSING_TEST, FakeProvider, exiting_test, git


def _seed_destination(fx):
    git(fx.clone, "fetch", "-q", "upstream", "refs/tags/v1.0:refs/tags/v1.0")
    git(fx.clone, "update-ref", "refs/heads/patched/v1.0", fx.base)


def _one_pr(fx, number, changes, **entry_extra):
    head = fx.make_pr(number, changes)[-1]
    fx.write_list([fx.entry(number, head, **entry_extra)])
    return head, FakeProvider({number: fx.meta(number, head)})


def _assert_tests_failed(fx, code):
    assert code == 2
    report = fx.last_report()
    assert report["status"] == "tests-failed"
    assert report["exit_code"] == 2
    assert fx.dest() == fx.base
    return report


def test_failing_pr_test_reports_exit_and_keeps_destination(fx, executor):
    _seed_destination(fx)
    [h1] = fx.make_pr(501, [{"src/f501.txt": "x\n", "tests/test_501.py": exiting_test(7)}])
    [h2] = fx.make_pr(502, [{"src/f502.txt": "y\n", "tests/test_502.py": PASSING_TEST}])
    fx.write_list([fx.entry(501, h1), fx.entry(502, h2)])
    provider = FakeProvider({501: fx.meta(501, h1), 502: fx.meta(502, h2)})
    code = fx.run(provider=provider, executor=executor)
    report = _assert_tests_failed(fx, code)
    first, second = report["prs"]
    assert first["test_exit"] == 7
    assert first["category"] == "failed"
    assert second["decision"] == "carried"
    assert second["test_exit"] == 0
    cand = report["candidate_ref"]
    assert cand and git(fx.clone, "rev-parse", "-q", "--verify", cand)
    assert git(fx.clone, "show", f"{cand}:src/f502.txt") == "y"
    assert report["destination"]["new"] is None
    assert not (fx.reports()[-1] / "about-to-update.json").exists()


def test_timeout_is_not_a_pass(fx, executor):
    _seed_destination(fx)
    _, provider = _one_pr(fx, 503, [{"tests/test_sleep.py": "import time\ntime.sleep(30)\n"}])
    code = fx.run(provider=provider, executor=executor, test_timeout=2)
    report = _assert_tests_failed(fx, code)
    assert report["prs"][0]["category"] == "timeout"
    assert report["prs"][0]["timed_out"] is True


def test_pr_with_no_tests_cannot_succeed(fx, executor):
    _seed_destination(fx)
    _, provider = _one_pr(fx, 504, [{"src/only.txt": "no tests\n"}])
    code = fx.run(provider=provider, executor=executor)
    report = _assert_tests_failed(fx, code)
    assert report["prs"][0]["category"] == "no-tests"
    assert executor.calls == []


def test_extra_tests_are_run(fx, executor):
    _, provider = _one_pr(fx, 509, [{"src/only.txt": "no tests\n"}], extra_tests=["tests/test_base.py"])
    code = fx.run(provider=provider, executor=executor)
    assert code == 0
    assert fx.last_report()["prs"][0]["test_paths"] == ["tests/test_base.py"]


def test_dependency_change_is_not_run_in_pin_image(fx, executor):
    _seed_destination(fx)
    _, provider = _one_pr(fx, 505, [{"pyproject.toml": "[project]\nname = 'changed'\n",
                                     "tests/test_dep.py": PASSING_TEST}])
    code = fx.run(provider=provider, executor=executor)
    report = _assert_tests_failed(fx, code)
    assert report["prs"][0]["category"] == "dependency-change"
    assert report["prs"][0]["dependency_files"] == ["pyproject.toml"]
    assert executor.calls == []


def test_non_test_files_under_tests_are_listed_not_run(fx, executor):
    _, provider = _one_pr(fx, 506, [{"tests/conftest.py": "# helper\n", "tests/data/x.json": "{}\n",
                                     "tests/unit/test_y.py": PASSING_TEST}])
    code = fx.run(provider=provider, executor=executor)
    assert code == 0
    pr = fx.last_report()["prs"][0]
    assert pr["test_paths"] == ["tests/unit/test_y.py"]
    assert pr["non_test_files"] == ["tests/conftest.py", "tests/data/x.json"]
    assert executor.calls[0][1] == ["tests/unit/test_y.py"]


def test_renamed_test_file_is_selected(fx, executor):
    _, provider = _one_pr(fx, 507, [{"__rename__": [("tests/test_base.py", "tests/test_b.py")]}])
    code = fx.run(provider=provider, executor=executor)
    assert code == 0
    assert fx.last_report()["prs"][0]["test_paths"] == ["tests/test_b.py"]


def test_deleted_lock_file_is_a_dependency_change(fx, executor):
    _seed_destination(fx)
    _, provider = _one_pr(fx, 508, [{"pm/uv.lock": None, "tests/test_lock.py": PASSING_TEST}])
    code = fx.run(provider=provider, executor=executor)
    report = _assert_tests_failed(fx, code)
    assert report["prs"][0]["category"] == "dependency-change"
    assert report["prs"][0]["dependency_files"] == ["pm/uv.lock"]
