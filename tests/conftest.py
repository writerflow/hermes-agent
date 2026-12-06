"""Shared L1 fixtures: real git in temporary repositories, fake GitHub, fixture executor.

No test here touches the network or calls `gh`. Every builder call goes through
`run_builder`, which passes sentinel `--live-install` and `--live-root` folders;
the session fixture `live_sentinel` checks their file tree is unchanged (V-14).
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest
import yaml

TOOL_ROOT = Path(__file__).resolve().parents[1]
if str(TOOL_ROOT) not in sys.path:
    sys.path.insert(0, str(TOOL_ROOT))

from patch_builder import cli  # noqa: E402
from patch_builder.executor import TestResult  # noqa: E402
from patch_builder.provider import CommitInfo, LookupFailed, PRMeta  # noqa: E402

# The probe files are copied into an export and run inside the container; never collect them here.
collect_ignore = ["docker/probe"]

UPSTREAM_REPO = "NousResearch/hermes-agent"
GIT_ID = ["-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid"]
TAG = "v1.0"

PASSING_TEST = "import sys\nsys.exit(0)\n"


def exiting_test(code: int) -> str:
    return f"import sys\nsys.exit({code})\n"


def needs_file_test(rel: str) -> str:
    """A test that passes only when the export holds `rel` (proves the PR's code is there)."""
    return (
        "import pathlib, sys\n"
        f"root = pathlib.Path(__file__).resolve().parents[1]\n"
        f"sys.exit(0 if (root / {rel!r}).exists() else 9)\n"
    )


@pytest.fixture(autouse=True, scope="session")
def _isolated_git_config():
    old = {k: os.environ.get(k) for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT")}
    os.environ["GIT_CONFIG_GLOBAL"] = "/dev/null"
    os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    yield
    for k, v in old.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def git(cwd, *args, check=True, input=None) -> str:
    proc = subprocess.run(
        ["git", *GIT_ID, *args], cwd=cwd, capture_output=True, text=True, input=input
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed in {cwd}: {proc.stderr}")
    return proc.stdout.strip()


def tree_hash(root: Path) -> str:
    """Hash of a folder's full file tree: relative path, mode and bytes."""
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(dirnames + filenames):
            p = Path(dirpath) / name
            st = os.lstat(p)
            h.update(str(p.relative_to(root)).encode())
            h.update(oct(st.st_mode).encode())
            if p.is_file() and not p.is_symlink():
                h.update(p.read_bytes())
            elif p.is_symlink():
                h.update(os.readlink(p).encode())
    return h.hexdigest()


@dataclass
class Sentinel:
    live_install: Path
    live_root: Path
    digest: str


@pytest.fixture(scope="session")
def live_sentinel(tmp_path_factory):
    root = tmp_path_factory.mktemp("sentinel")
    live_root = root / "dot-hermes"
    live_install = live_root / "hermes-agent"
    (live_install / "src").mkdir(parents=True)
    (live_install / "src" / "live.txt").write_text("live install, must not change\n")
    (live_root / "config.yaml").write_text("sentinel: true\n")
    s = Sentinel(live_install, live_root, tree_hash(live_root))
    yield s
    assert tree_hash(live_root) == s.digest, "the builder wrote inside the sentinel live root"


# ---------------------------------------------------------------- fake GitHub


class FakeProvider:
    """PR metadata from a dict. The second read of a PR may return a drifted answer."""

    def __init__(self, prs=None, drift=None, on_reread=None):
        self.prs: dict[int, object] = dict(prs or {})
        self.drift: dict[int, object] = dict(drift or {})
        self.on_reread = on_reread
        self.calls: list[int] = []
        self._fired = False

    def read(self, number: int) -> PRMeta | None:
        self.calls.append(number)
        count = self.calls.count(number)
        value = self.prs.get(number)
        if count >= 2:
            if self.on_reread and not self._fired:
                self._fired = True
                self.on_reread()
            value = self.drift.get(number, value)
        if isinstance(value, Exception):
            raise value
        return value


class FixtureExecutor:
    """Runs `python <export>/<path>` per selected path; exit is the first non-zero exit."""

    def __init__(self):
        self.calls: list[tuple[Path, list[str]]] = []

    def run(self, export_dir, test_paths, timeout, *, log_path, name):
        export_dir = Path(export_dir)
        self.calls.append((export_dir, list(test_paths)))
        assert not (export_dir / ".git").exists()
        exit_code = 0
        lines = []
        deadline = time.monotonic() + timeout
        for rel in test_paths:
            remaining = max(deadline - time.monotonic(), 0.01)
            try:
                proc = subprocess.run(
                    [sys.executable, str(export_dir / rel)],
                    cwd=export_dir, capture_output=True, text=True, timeout=remaining,
                )
            except subprocess.TimeoutExpired:
                Path(log_path).write_text("\n".join(lines + [f"{rel}: timeout"]) + "\n")
                return TestResult(exit=None, timed_out=True, category="timeout", log_path=str(log_path))
            lines.append(f"{rel}: exit {proc.returncode}\n{proc.stdout}{proc.stderr}")
            if proc.returncode != 0 and exit_code == 0:
                exit_code = proc.returncode
        Path(log_path).write_text("\n".join(lines) + "\n")
        return TestResult(
            exit=exit_code, timed_out=False,
            category="pass" if exit_code == 0 else "failed", log_path=str(log_path),
        )


# ---------------------------------------------------------------- repositories


class Fixture:
    """Bare upstream with a tagged pin and PR heads at refs/pull/<N>/head; bare fork; working clone."""

    def __init__(self, root: Path, sentinel: Sentinel):
        self.root = root
        self.sentinel = sentinel
        self.upstream = root / "upstream.git"
        self.fork = root / "fork.git"
        self.author = root / "author"
        self.clone = root / "clone"
        self.report_root = root / "reports"
        self.report_root.mkdir()
        for bare in (self.upstream, self.fork):
            git(root, "init", "-q", "--bare", "-b", "main", str(bare))
        git(root, "init", "-q", "-b", "main", str(self.author))
        a = self.author
        self.write({
            "README": "fixture upstream\n",
            "pyproject.toml": "[project]\nname = 'fixture'\n",
            "pm/uv.lock": "lock v1\n",
            "src/base.txt": "line one\nline two\nline three\n",
            "tests/test_base.py": PASSING_TEST,
        })
        git(a, "add", "-A")
        git(a, "commit", "-q", "-m", "base")
        self.base = git(a, "rev-parse", "HEAD")
        # PR 50 is merged into main before the pin (merged and contained).
        git(a, "switch", "-q", "-c", "pr50")
        self.write({"src/merged50.txt": "from pr 50\n"})
        git(a, "add", "-A")
        git(a, "commit", "-q", "-m", "pr 50 change")
        self.pr50_head = git(a, "rev-parse", "HEAD")
        git(a, "switch", "-q", "main")
        git(a, "merge", "-q", "--no-ff", "-m", "Merge pull request 50", "pr50")
        self.pr50_merge = git(a, "rev-parse", "HEAD")
        self.write({"src/base.txt": "line one\nline two (pin)\nline three\n"})
        git(a, "commit", "-q", "-am", "pin commit")
        self.pin = git(a, "rev-parse", "HEAD")
        git(a, "tag", "-a", TAG, "-m", "release", self.pin)
        git(a, "push", "-q", str(self.upstream), "main", f"refs/tags/{TAG}",
            f"{self.pr50_head}:refs/pull/50/head")
        git(root, "init", "-q", "-b", "work", str(self.clone))
        git(self.clone, "config", "user.name", "fixture")
        git(self.clone, "config", "user.email", "fixture@example.invalid")
        git(self.clone, "remote", "add", "upstream", str(self.upstream))
        git(self.clone, "remote", "add", "origin", str(self.fork))
        self.list_path = root / "patches.yaml"

    # -- authoring helpers

    def write(self, files: dict):
        for rel, body in files.items():
            p = self.author / rel
            if body is None:
                git(self.author, "rm", "-q", rel)
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body)

    def commit_on(self, base: str, changes: list[dict], message: str = "change") -> list[str]:
        git(self.author, "switch", "-q", "--detach", base)
        shas = []
        for i, files in enumerate(changes):
            renames = files.pop("__rename__", None) if isinstance(files, dict) else None
            if renames:
                for old, new in renames:
                    (self.author / new).parent.mkdir(parents=True, exist_ok=True)
                    git(self.author, "mv", old, new)
            self.write(files)
            git(self.author, "add", "-A")
            git(self.author, "commit", "-q", "--allow-empty", "-m", f"{message} {i + 1}")
            shas.append(git(self.author, "rev-parse", "HEAD"))
        return shas

    def make_pr(self, number: int, changes: list[dict], base: str | None = None, message=None) -> list[str]:
        shas = self.commit_on(base or self.pin, changes, message or f"pr {number}")
        git(self.author, "push", "-q", "-f", str(self.upstream), f"{shas[-1]}:refs/pull/{number}/head")
        return shas

    def merge_after_pin(self, head: str, message="merge after pin") -> str:
        git(self.author, "switch", "-q", "--detach", self.pin)
        git(self.author, "merge", "-q", "--no-ff", "-m", message, head)
        sha = git(self.author, "rev-parse", "HEAD")
        git(self.author, "push", "-q", "-f", str(self.upstream), f"{sha}:refs/heads/after-pin")
        return sha

    def push_fork_branch(self, branch: str, sha: str):
        git(self.author, "push", "-q", "-f", str(self.fork), f"{sha}:refs/heads/{branch}")

    def move_tag(self, sha: str):
        git(self.author, "tag", "-f", "-a", TAG, "-m", "moved", sha)
        git(self.author, "push", "-q", "-f", str(self.upstream), f"refs/tags/{TAG}")

    def commits_meta(self, head: str, base: str | None = None) -> list[CommitInfo]:
        out = git(self.author, "rev-list", "--reverse", "--parents", f"{base or self.pin}..{head}")
        result = []
        for line in out.splitlines():
            sha, *parents = line.split()
            result.append(CommitInfo(sha=sha, parents=tuple(parents)))
        return result

    def meta(self, number: int, head: str, *, state="open", merged=False, merge_commit=None,
             base=None, base_repo=UPSTREAM_REPO, commits=None, count=None) -> PRMeta:
        commits = self.commits_meta(head, base) if commits is None else commits
        return PRMeta(
            number=number, state=state, merged=merged, merge_commit_sha=merge_commit,
            head_sha=head, base_repo=base_repo, commits=tuple(commits),
            commits_count=len(commits) if count is None else count,
        )

    # -- list file

    def entry(self, number: int, reviewed_head: str, **extra) -> dict:
        e = {"number": number, "reviewed_head": reviewed_head}
        e.update(extra)
        return e

    def write_list(self, prs: list[dict], *, pin: dict | None = None, path: Path | None = None, **top) -> Path:
        data = {
            "schema": 1,
            "upstream": UPSTREAM_REPO,
            "pin": {
                "tag": TAG, "commit": self.pin, "decided_by": "Seth",
                "decided_on": "2026-12-05", "reference": "fixture decision",
            },
            "prs": prs,
        }
        if pin is not None:
            data["pin"] = pin
        data.update(top)
        path = path or self.list_path
        path.write_text(yaml.safe_dump(data, sort_keys=False))
        return path

    # -- running

    def run(self, *args, provider=None, executor=None, cwd=None, report_root=None,
            destination="refs/heads/patched/v1.0", live=True, test_timeout=None):
        argv = ["build", "--list", str(self.list_path), "--destination", destination,
                "--report-root", str(report_root or self.report_root)]
        if test_timeout is not None:
            argv += ["--test-timeout", str(test_timeout)]
        argv += list(args)
        return run_builder(argv, self.sentinel if live else None, provider=provider,
                           executor=executor, cwd=cwd or self.clone)

    def verify(self, ref="refs/heads/patched/v1.0", provider=None, cwd=None):
        argv = ["verify", "--list", str(self.list_path), "--ref", ref]
        return run_builder(argv, self.sentinel, provider=provider, cwd=cwd or self.clone)

    def dest(self, ref="refs/heads/patched/v1.0") -> str | None:
        out = git(self.clone, "rev-parse", "-q", "--verify", ref, check=False)
        return out or None

    def reports(self) -> list[Path]:
        """Run folders, oldest first. Two runs in the same second have unordered run IDs, so order
        by when each folder's final report was written."""
        def key(p: Path):
            report = p / "report.json"
            return (report.stat().st_mtime_ns if report.exists() else 0, p.name)
        return sorted((p for p in self.report_root.iterdir() if p.is_dir()), key=key)

    def last_report(self) -> dict:
        runs = self.reports()
        assert runs, "no report folder written"
        return json.loads((runs[-1] / "report.json").read_text())


def run_builder(argv, sentinel, *, provider=None, executor=None, cwd):
    if sentinel is not None:
        argv = list(argv) + ["--live-install", str(sentinel.live_install),
                             "--live-root", str(sentinel.live_root)]
    old = os.getcwd()
    os.chdir(cwd)
    try:
        return cli.main(argv, provider=provider, executor=executor)
    finally:
        os.chdir(old)


@pytest.fixture
def fx(tmp_path, live_sentinel) -> Fixture:
    return Fixture(tmp_path, live_sentinel)


@pytest.fixture
def executor() -> FixtureExecutor:
    return FixtureExecutor()


__all__ = [
    "Fixture", "FakeProvider", "FixtureExecutor", "LookupFailed", "PASSING_TEST", "exiting_test",
    "needs_file_test", "git", "tree_hash", "replace", "field",
]
