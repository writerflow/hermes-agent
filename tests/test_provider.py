"""GitHubProvider parsing and failure mapping, with a fake `gh` on PATH (no network)."""
import json
import os

import pytest

from patch_builder.provider import GitHubProvider, LookupFailed

PR = {"state": "open", "merged": False, "merge_commit_sha": None, "commits": 2,
      "head": {"sha": "b" * 40}, "base": {"repo": {"full_name": "NousResearch/hermes-agent"}}}
COMMITS = [{"sha": "a" * 40, "parents": [{"sha": "p" * 40}]}, {"sha": "b" * 40, "parents": [{"sha": "a" * 40}]}]


@pytest.fixture
def fake_gh(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "calls"

    def install(script_body):
        gh = bindir / "gh"
        gh.write_text("#!/bin/sh\n" f'echo "$*" >> {calls}\n' + script_body)
        gh.chmod(0o755)

    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    install.calls = calls
    return install


def test_reads_pr_and_ordered_commits(fake_gh, tmp_path):
    lines = "\n".join(json.dumps({"sha": c["sha"], "parents": [p["sha"] for p in c["parents"]]}) for c in COMMITS)
    (tmp_path / "pr.json").write_text(json.dumps(PR))
    (tmp_path / "commits.jsonl").write_text(lines + "\n")
    fake_gh(f'case "$*" in *commits*) cat {tmp_path}/commits.jsonl;; *) cat {tmp_path}/pr.json;; esac\n')
    meta = GitHubProvider().read(42)
    assert meta.number == 42 and meta.state == "open" and meta.merged is False
    assert meta.head_sha == "b" * 40
    assert meta.base_repo == "NousResearch/hermes-agent"
    assert meta.commits_count == 2
    assert [c.sha for c in meta.commits] == ["a" * 40, "b" * 40]
    assert meta.commits[1].parents == ("a" * 40,)
    calls = fake_gh.calls.read_text()
    assert "repos/NousResearch/hermes-agent/pulls/42" in calls
    assert "--paginate" in calls


def test_not_found_is_none(fake_gh):
    fake_gh('echo "gh: Not Found (HTTP 404)" >&2; exit 1\n')
    assert GitHubProvider().read(42) is None


def test_other_errors_are_lookup_failed(fake_gh):
    fake_gh('echo "gh: Bad Gateway (HTTP 502)" >&2; exit 1\n')
    with pytest.raises(LookupFailed):
        GitHubProvider().read(42)


def test_timeout_is_lookup_failed(fake_gh):
    fake_gh("sleep 5\n")
    with pytest.raises(LookupFailed):
        GitHubProvider(timeout=1).read(42)
