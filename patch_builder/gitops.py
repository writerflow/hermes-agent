"""Thin git wrappers. Every call is an argv list; nothing goes through a shell."""
from __future__ import annotations

import os
import subprocess
import tarfile
from pathlib import Path

ZERO = "0" * 40


class GitError(Exception):
    def __init__(self, args, returncode, stderr):
        super().__init__(f"git {' '.join(args)} exited {returncode}: {stderr.strip()}")
        self.args_ = args
        self.returncode = returncode
        self.stderr = stderr


def _env() -> dict:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_NO_LAZY_FETCH"] = "1"
    env.setdefault("LC_ALL", "C")
    return env


def run(cwd, *args, check=True, input=None) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, input=input, env=_env()
    )
    if check and proc.returncode != 0:
        raise GitError(list(args), proc.returncode, proc.stderr)
    return proc


def out(cwd, *args, check=True) -> str:
    return run(cwd, *args, check=check).stdout.strip()


def rev_parse_paths(cwd) -> dict:
    """Absolute toplevel, git dir and git common dir of the repository at cwd."""
    names = ["--show-toplevel", "--git-dir", "--git-common-dir"]
    lines = out(cwd, "rev-parse", "--path-format=absolute", *names).splitlines()
    return dict(zip(("toplevel", "git_dir", "common_dir"), lines))


def resolve(cwd, rev: str) -> str | None:
    proc = run(cwd, "rev-parse", "-q", "--verify", f"{rev}^{{commit}}", check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def ref_value(cwd, ref: str) -> str | None:
    proc = run(cwd, "rev-parse", "-q", "--verify", ref, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def has_commit(cwd, sha: str) -> bool:
    return run(cwd, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0


def fetch(cwd, remote: str, *refspecs: str) -> None:
    run(cwd, "fetch", "--no-tags", "--quiet", remote, *refspecs)


def peel_tag(cwd, tag: str) -> str | None:
    return resolve(cwd, f"refs/tags/{tag}")


def ls_remote_tag(cwd, remote: str, tag: str) -> str | None:
    """The commit the remote tag peels to, or None when the remote has no such tag."""
    text = out(cwd, "ls-remote", remote, f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")
    values = {}
    for line in text.splitlines():
        sha, name = line.split("\t", 1)
        values[name] = sha
    return values.get(f"refs/tags/{tag}^{{}}") or values.get(f"refs/tags/{tag}")


def is_ancestor(cwd, ancestor: str, descendant: str) -> bool | None:
    """True on exit 0, False on exit 1, None on anything else (unknown)."""
    proc = run(cwd, "merge-base", "--is-ancestor", ancestor, descendant, check=False)
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    return None


def worktree_add_detached(cwd, path: Path, commit: str) -> None:
    run(cwd, "worktree", "add", "--quiet", "--detach", str(path), commit)


def worktree_remove(cwd, path: Path) -> None:
    run(cwd, "worktree", "remove", "--force", str(path), check=False)
    run(cwd, "worktree", "prune", check=False)


def cherry_pick_x(wt, sha: str) -> subprocess.CompletedProcess:
    return run(wt, "cherry-pick", "-x", "--allow-empty", sha, check=False)


def cherry_pick_abort(wt) -> None:
    run(wt, "cherry-pick", "--abort", check=False)


def unmerged_paths(wt) -> list[str]:
    text = out(wt, "diff", "--name-only", "--diff-filter=U", check=False)
    return [p for p in text.splitlines() if p]


def add_trailer(wt, trailer: str) -> str:
    """Append a trailer to HEAD's message, keeping author and content. Returns the new commit."""
    message = run(wt, "log", "-1", "--format=%B").stdout
    new_message = run(wt, "interpret-trailers", "--trailer", trailer, input=message).stdout
    run(wt, "commit", "--quiet", "--amend", "--allow-empty", "-F", "-", input=new_message)
    return out(wt, "rev-parse", "HEAD")


def tree_of(cwd, rev: str) -> str:
    return out(cwd, "rev-parse", f"{rev}^{{tree}}")


def changed_files(cwd, before: str, after: str, diff_filter: str | None = None) -> list[str]:
    args = ["diff", "--no-renames", "--name-only"]
    if diff_filter:
        args.append(f"--diff-filter={diff_filter}")
    text = out(cwd, *args, before, after)
    return [p for p in text.splitlines() if p]


def export_tree(cwd, rev: str, dest: Path) -> None:
    """Write the tree at rev into dest with `git archive`; dest gets no .git."""
    dest.mkdir(parents=True)
    proc = subprocess.Popen(
        ["git", "archive", "--format=tar", rev], cwd=cwd, stdout=subprocess.PIPE, env=_env()
    )
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
            tar.extractall(dest, filter="data")
    finally:
        proc.stdout.close()
        if proc.wait() != 0:
            raise GitError(["archive", rev], proc.returncode, "")


def update_ref_cas(cwd, ref: str, new: str, old: str | None) -> tuple[bool, str | None, str]:
    """Move ref to new only if it still holds old (None: must not exist).

    Returns (update-ref succeeded, readback, update-ref's stderr).
    """
    proc = run(cwd, "update-ref", "-m", "patch-build", ref, new, old or ZERO, check=False)
    return proc.returncode == 0, ref_value(cwd, ref), proc.stderr.strip()


def checked_out_refs(cwd) -> set[str]:
    text = out(cwd, "worktree", "list", "--porcelain")
    return {line.split(" ", 1)[1] for line in text.splitlines() if line.startswith("branch ")}


def first_parent_chain(cwd, rev: str, stop: str) -> list[str] | None:
    """Commits from rev down to (not including) stop along first parents, oldest first.

    Returns None when the chain ends without reaching stop.
    """
    text = out(cwd, "rev-list", "--first-parent", rev)
    chain = []
    for sha in text.splitlines():
        if sha == stop:
            return list(reversed(chain))
        chain.append(sha)
    return None


def parents(cwd, sha: str) -> list[str]:
    return out(cwd, "rev-list", "--parents", "-n", "1", sha).split()[1:]
