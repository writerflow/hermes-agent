"""`verify`: rebuild a built branch from its named sources and compare trees (TRD "Verify").

Exit 0 pass; 1 refused, naming the commit; 3 usage or lookup error. Tree equality is the
proof; the trailer only names the source. Patch-id is not used.
"""
from __future__ import annotations

import re
import secrets
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from . import gitops, guard
from .listfile import ListError, load_list
from .provider import LookupFailed

EXIT_PASS, EXIT_REFUSED, EXIT_USAGE = 0, 1, 3

_TRAILER = re.compile(r"^Patch-Source: (open|kept-closed|pin-adjusted) ([1-9][0-9]*) ([0-9a-f]{40})$")
_PICKED = re.compile(r"^\(cherry picked from commit ([0-9a-f]{40})\)$")


@dataclass
class VerifyArgs:
    list_path: Path
    ref: str
    live_install: Path | None
    live_root: Path | None
    cwd: Path


class Refused(Exception):
    def __init__(self, commit: str, reason: str):
        super().__init__(f"{commit}: {reason}")
        self.commit = commit
        self.reason = reason


class UsageError(Exception):
    pass


class Verifier:
    def __init__(self, cwd: Path, common_dir: Path, plist, provider):
        self.cwd = cwd
        self.common_dir = common_dir
        self.plist = plist
        self.provider = provider
        self.entries = {e.number: e for e in plist.prs}
        self.metas: dict[int, object] = {}
        self.wt: Path | None = None

    # -------------------------------------------------------------- inputs

    def branch_commits(self, ref: str) -> list[str]:
        """C1..Cn above the pin, oldest first; refuses a merge commit or a chain that misses the pin."""
        head = gitops.resolve(self.cwd, ref)
        if head is None:
            raise UsageError(f"ref {ref!r} does not resolve to a commit")
        pin = self.plist.pin.commit
        if not gitops.has_commit(self.cwd, pin):
            try:
                gitops.fetch(self.cwd, "upstream", f"+refs/tags/{self.plist.pin.tag}:refs/tags/{self.plist.pin.tag}")
            except gitops.GitError as exc:
                raise UsageError(f"the pin {pin} is not available: {exc}") from exc
        chain = []
        for line in gitops.out(self.cwd, "rev-list", "--first-parent", "--parents", head).splitlines():
            sha, *parents = line.split()
            if sha == pin:
                return list(reversed(chain))
            if len(parents) != 1:
                raise Refused(sha, f"has {len(parents)} parents; a built branch is linear from the pin")
            chain.append(sha)
        raise Refused(head, f"its first-parent chain does not reach the pin {pin}")

    def provenance(self, sha: str) -> tuple[str, int, str, str]:
        lines = gitops.run(self.cwd, "log", "-1", "--format=%B", sha).stdout.splitlines()
        trailers = [m.groups() for m in (_TRAILER.match(line) for line in lines) if m]
        picked = [m.group(1) for m in (_PICKED.match(line) for line in lines) if m]
        if len(trailers) != 1 or len(picked) != 1:
            raise Refused(sha, f"needs exactly one Patch-Source trailer and one cherry-picked line "
                               f"(found {len(trailers)} and {len(picked)})")
        kind, number, head = trailers[0]
        return kind, int(number), head, picked[0]

    def _meta(self, number: int):
        if number not in self.metas:
            try:
                self.metas[number] = self.provider.read(number)
            except LookupFailed as exc:
                raise UsageError(f"PR {number}: lookup failed: {exc}") from exc
        return self.metas[number]

    def _ensure(self, sha: str, remote: str, refspec: str) -> bool:
        if gitops.has_commit(self.cwd, sha):
            return True
        try:
            gitops.fetch(self.cwd, remote, refspec)
        except gitops.GitError:
            return False
        return gitops.has_commit(self.cwd, sha)

    def check_source(self, sha: str, kind: str, number: int, source: str) -> None:
        entry = self.entries.get(number)
        if entry is None:
            raise Refused(sha, f"its source names PR {number}, which is not on the list")
        if entry.pin_adjusted is not None:
            allowed = {"pin-adjusted"}
        else:
            allowed = {"open"} | ({"kept-closed"} if entry.kept_closed is not None else set())
        if kind not in allowed:
            raise Refused(sha, f"source kind {kind} does not match the list entry for PR {number} "
                               f"(allowed: {', '.join(sorted(allowed))})")
        pin = self.plist.pin.commit
        if kind == "open":
            meta = self._meta(number)
            members = [c.sha for c in meta.commits] if meta is not None else []
            if source not in members:
                raise Refused(sha, f"source not in current PR {number}: {source} is not in its commit list; "
                                   "rebuild")
            self._ensure(source, "upstream", f"refs/pull/{number}/head")
        elif kind == "kept-closed":
            last = entry.kept_closed.last_head
            if not self._ensure(last, "upstream", f"refs/pull/{number}/head"):
                raise UsageError(f"PR {number}: kept-closed last_head {last} is not available")
            base = gitops.out(self.cwd, "merge-base", last, pin, check=False)
            span = gitops.out(self.cwd, "rev-list", "--first-parent", last, *([f"^{base}"] if base else []))
            if source not in span.split():
                raise Refused(sha, f"source not in current PR {number}: {source} is not in last_head {last}")
        else:
            adj = entry.pin_adjusted
            if not self._ensure(adj.head, "origin", f"refs/heads/{adj.branch}"):
                raise UsageError(f"PR {number}: adjusted head {adj.head} is not available")
            span = gitops.out(self.cwd, "rev-list", f"{pin}..{adj.head}")
            if source not in span.split():
                raise Refused(sha, f"source not in current PR {number}: {source} is not in {adj.branch}")
        if not gitops.has_commit(self.cwd, source):
            raise UsageError(f"PR {number}: source commit {source} is not available")

    # -------------------------------------------------------------- rebuild

    def rebuild_tree(self, sha: str, source: str) -> str | None:
        """Cherry-pick source onto sha's parent in a temporary worktree; the resulting tree, or None."""
        parent = gitops.parents(self.cwd, sha)[0]
        if self.wt is None:
            self.wt = self.common_dir / "patch-verify" / secrets.token_hex(4)
            self.wt.parent.mkdir(exist_ok=True)
            gitops.worktree_add_detached(self.cwd, self.wt, parent)
        else:
            gitops.run(self.wt, "cherry-pick", "--quit", check=False)
            gitops.run(self.wt, "checkout", "--quiet", "--force", "--detach", parent)
            gitops.run(self.wt, "reset", "--quiet", "--hard", parent)
        proc = gitops.run(self.wt, "cherry-pick", "--no-commit", "--allow-empty", source, check=False)
        if proc.returncode != 0:
            return None
        return gitops.out(self.wt, "write-tree")

    def close(self):
        if self.wt is not None:
            gitops.run(self.wt, "cherry-pick", "--quit", check=False)
            gitops.worktree_remove(self.cwd, self.wt)
            shutil.rmtree(self.wt, ignore_errors=True)
            try:
                self.wt.parent.rmdir()
            except OSError:
                pass

    def verify(self, ref: str) -> int:
        commits = self.branch_commits(ref)
        for sha in commits:
            kind, number, _head, source = self.provenance(sha)
            self.check_source(sha, kind, number, source)
            tree = self.rebuild_tree(sha, source)
            want = gitops.tree_of(self.cwd, sha)
            if tree is None:
                raise Refused(sha, f"source {source} does not apply onto its parent; tree mismatch")
            if tree != want:
                raise Refused(sha, f"tree mismatch: rebuilding {source} onto its parent gives {tree}, "
                                   f"the commit has {want}")
            print(f"ok {sha} = {kind} PR {number} {source}")
        print(f"PASS {ref}: {len(commits)} commit(s) above the pin {self.plist.pin.commit} rebuild to the same trees")
        return EXIT_PASS


def run_verify(args: VerifyArgs, provider) -> int:
    try:
        paths = gitops.rev_parse_paths(args.cwd)
    except gitops.GitError as exc:
        print(f"verify: not inside a git clone: {exc}", file=sys.stderr)
        return EXIT_USAGE
    common = Path(paths["common_dir"])
    candidates = [Path(paths["toplevel"]), Path(paths["git_dir"]), common, common / "patch-verify"]
    hit, _record = guard.run_guard(candidates, args.live_install, args.live_root)
    if hit is not None:
        print(f"verify: exit {EXIT_USAGE} {hit.message()}")
        return EXIT_USAGE
    try:
        plist = load_list(args.list_path)
    except (ListError, OSError) as exc:
        print(f"verify: bad list: {exc}", file=sys.stderr)
        return EXIT_USAGE
    v = Verifier(Path(paths["toplevel"]), Path(paths["common_dir"]), plist, provider)
    try:
        return v.verify(args.ref)
    except Refused as exc:
        print(f"REFUSED {exc.commit}: {exc.reason}")
        return EXIT_REFUSED
    except UsageError as exc:
        print(f"verify: {exc}", file=sys.stderr)
        return EXIT_USAGE
    finally:
        v.close()
