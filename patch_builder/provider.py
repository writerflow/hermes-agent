"""PR metadata from GitHub (read only), behind the PRProvider seam."""
import json
import subprocess
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class CommitInfo:
    sha: str
    parents: tuple


@dataclass(frozen=True)
class PRMeta:
    number: int
    state: str
    merged: bool
    merge_commit_sha: str | None
    head_sha: str
    base_repo: str
    commits: tuple
    commits_count: int


class LookupFailed(Exception):
    """GitHub could not be read: any error or timeout. The build stops naming the PR."""


class PRProvider(Protocol):
    def read(self, number: int) -> "PRMeta | None": ...


class GitHubProvider:
    """PR metadata with the account's `gh` login, read only. Any error or timeout is LookupFailed;
    HTTP 404 means the PR does not exist (None)."""

    def __init__(self, repo: str = "NousResearch/hermes-agent", *, gh: str = "gh", timeout: int = 60):
        self.repo = repo
        self.gh = gh
        self.timeout = timeout

    def _api(self, *args: str) -> str | None:
        try:
            proc = subprocess.run([self.gh, "api", *args], capture_output=True, text=True, timeout=self.timeout)
        except subprocess.TimeoutExpired as exc:
            raise LookupFailed(f"gh api {args[-1]} timed out after {self.timeout} s") from exc
        except OSError as exc:
            raise LookupFailed(f"gh could not run: {exc}") from exc
        if proc.returncode != 0:
            if "HTTP 404" in proc.stderr:
                return None
            raise LookupFailed(f"gh api {args[-1]} exited {proc.returncode}: {proc.stderr.strip()[:500]}")
        return proc.stdout

    def read(self, number: int) -> PRMeta | None:
        base = f"repos/{self.repo}/pulls/{number}"
        text = self._api(base)
        if text is None:
            return None
        try:
            pr = json.loads(text)
            listing = self._api("--paginate", f"{base}/commits",
                                "--jq", ".[] | {sha: .sha, parents: [.parents[].sha]}")
            if listing is None:
                raise LookupFailed(f"PR {number}: commit list not found")
            commits = []
            for line in listing.splitlines():
                if line.strip():
                    c = json.loads(line)
                    commits.append(CommitInfo(sha=c["sha"], parents=tuple(c["parents"])))
            return PRMeta(
                number=number, state=pr["state"], merged=bool(pr.get("merged")),
                merge_commit_sha=pr.get("merge_commit_sha"), head_sha=pr["head"]["sha"],
                base_repo=((pr.get("base") or {}).get("repo") or {}).get("full_name"),
                commits=tuple(commits), commits_count=int(pr["commits"]),
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise LookupFailed(f"PR {number}: unexpected API response: {exc}") from exc
