from dataclasses import dataclass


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
    pass


class GitHubProvider:
    """Reads PR metadata with the account's `gh` login (read only). Filled in below."""

    def read(self, number):
        raise LookupFailed("GitHubProvider not implemented")
