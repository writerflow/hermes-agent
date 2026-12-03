"""Attribute unchanged files in an explicitly bound upstream integration."""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from pathlib import Path

from hermes_agent.compat.paths import PathMoves
from scripts.code_health import gitio
from scripts.code_health.measure import Measurer
from scripts.code_health.model import FileMeasure, Finding

_OPTIONS = ("--sync-merge", "--sync-fork-parent", "--sync-upstream-parent", "--pr-head")
_REGULAR_BLOBS = {("100644", "blob"), ("100755", "blob")}


def add_sync_arguments(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("upstream integration")
    for flag in _OPTIONS:
        group.add_argument(flag, metavar="COMMIT")


def sync_arguments(args: argparse.Namespace, parser: argparse.ArgumentParser) -> dict[str, str]:
    options = {}
    for flag in _OPTIONS:
        value = getattr(args, flag[2:].replace("-", "_"))
        if value is not None:
            options[flag] = value
    if options and len(options) != len(_OPTIONS):
        parser.error("all upstream integration arguments are required together")
    return options


def _exact_commit(repo: Path, rev: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", rev) or gitio.resolve_rev(repo, rev) != rev:
        raise RuntimeError("upstream integration requires full commit identifiers")
    return rev


@dataclass(frozen=True)
class MergeSync:
    integration: str
    fork: str
    upstream: str
    base: str
    evaluated: str
    repairs: tuple[str, ...]

    @classmethod
    def bind(cls, repo: Path, base: str, evaluated: str, options: dict[str, str]) -> MergeSync:
        merge, fork, upstream, pr_head = (_exact_commit(repo, options[flag]) for flag in _OPTIONS)
        _exact_commit(repo, base)
        _exact_commit(repo, evaluated)
        if gitio.commit_parents(repo, evaluated) != (base, pr_head):
            raise RuntimeError("evaluated commit parents do not match the target and pull request head")
        if gitio.commit_parents(repo, merge) != (fork, upstream):
            raise RuntimeError("integration commit parents do not match the approved fork and upstream")
        lineage = gitio.git(repo, "rev-list", "--first-parent", pr_head, "--").splitlines()
        if merge not in lineage:
            raise RuntimeError("integration commit is absent from the pull request's first-parent history")
        gitio.git(repo, "merge-base", "--is-ancestor", fork, base)
        return cls(merge, fork, upstream, base, evaluated, tuple(lineage[:lineage.index(merge)]))

    def _unchanged_paths(self, repo: Path, paths: set[str]) -> set[str]:
        upstream = gitio.tree_entries(repo, self.upstream, paths)
        eligible = {path for path, entry in upstream.items() if entry[:2] in _REGULAR_BLOBS}
        fork = gitio.tree_entries(repo, self.fork, eligible)
        target = gitio.tree_entries(repo, self.base, eligible)
        eligible = {path for path in eligible if fork.get(path) == target.get(path)}
        for commit in (self.integration, *self.repairs, self.evaluated):
            entries = gitio.tree_entries(repo, commit, eligible)
            eligible = {path for path in eligible if entries.get(path) == upstream[path]}
        return eligible

    def _declared_origins(self, repo: Path, paths: set[str]) -> tuple[PathMoves, dict[str, set[str]]]:
        moves = PathMoves(gitio.tree_moves(repo, self.upstream, strict=True))
        origins: dict[str, set[str]] = {}
        for source in gitio.tracked_files(repo, self.fork):
            destination = moves.current(source)
            if destination != source and destination in paths:
                origins.setdefault(destination, set()).add(source)
        return moves, origins

    def _verified_renames(self, repo: Path, renames: dict[str, str], moves: PathMoves,
                          origins: dict[str, set[str]]) -> set[str]:
        if not renames:
            return set()
        sources = {source for destination in renames for source in origins.get(destination, ())}
        paths = set(renames) | sources
        fork = gitio.tree_entries(repo, self.fork, paths)
        target = gitio.tree_entries(repo, self.base, paths)
        upstream = gitio.tree_entries(repo, self.upstream, sources)
        aliases = {source for source in gitio.generated_files(repo, self.upstream, strict=True)
                   if source in upstream and upstream[source][:2] in _REGULAR_BLOBS}
        stable_fork_sources = {
            source for source in sources
            if source in fork and fork[source][:2] in _REGULAR_BLOBS and target.get(source) == fork[source]
        }
        verified = {
            destination: origins[destination] for destination, source in renames.items()
            if source in origins.get(destination, ())
            and moves.original(destination) == source
            and destination not in fork and destination not in target
            and origins[destination] <= stable_fork_sources
            and (source not in upstream or source in aliases)
            and origins[destination] - {source} <= aliases
        }
        for commit in (self.integration, *self.repairs, self.evaluated):
            tracked_origins = {source for candidates in verified.values() for source in candidates}
            entries = gitio.tree_entries(repo, commit, tracked_origins)
            verified = {destination: candidates for destination, candidates in verified.items()
                        if all(entries.get(source) == upstream.get(source) for source in candidates)}
        return set(verified)

    def inherited_findings(self, repo: Path, ruff: list[str], changes: list[gitio.Change],
                           head: dict[str, FileMeasure], findings: list[Finding]) -> list[Finding]:
        paths = {f.path for f in findings if f.blocking and f.allowed_reason is None and f.rule != "MEASURE"}
        if not paths:
            return []
        moves, origins = self._declared_origins(repo, paths)
        same_path = {change.new for change in changes
                     if change.new and change.old in (None, change.new) and change.new not in origins}
        renames = {change.new: change.old for change in changes
                   if change.status == "R" and change.old and change.new and change.new in paths}
        verified = self._verified_renames(repo, renames, moves, origins)
        eligible = self._unchanged_paths(repo, (paths & same_path) | verified)
        if not eligible:
            return []
        measurer = Measurer(repo, ruff, known_env=gitio.known_env_names(repo, self.upstream, strict=True),
                            first_party=gitio.first_party_names(repo, self.upstream), strict=True)
        upstream = measurer.measure(self.upstream, sorted(eligible))
        proven = {path for path, fm in upstream.items() if fm.error is None and fm == head.get(path)}
        return [f for f in findings if f.path in proven and f.blocking and f.allowed_reason is None]
