"""Live-path guard (plan decision 5): refuse any write root that is, or sits under, a live path.

Paths are compared by identity, (st_dev, st_ino), not by text, so a bind-mount alias of the
live root and a linked worktree sharing the live git directory are both caught. The guard
only calls `stat` on live paths. Both `build` and `verify` run it before the lock is taken and
before any file is created.
"""
from __future__ import annotations

import os
import pwd
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class LivePathHit:
    candidate: Path
    ancestor: Path
    live_path: Path

    def message(self) -> str:
        return (f"live-path: write root {self.candidate} is under the live path {self.live_path} "
                f"(same file as {self.ancestor}); refusing to run")


def default_live_paths(*, getpwuid=pwd.getpwuid, getuid=os.getuid) -> tuple[Path, Path]:
    """`<home>/.hermes/hermes-agent` and `<home>/.hermes`, home from the password database, not $HOME."""
    home = Path(getpwuid(getuid()).pw_dir)
    return home / ".hermes" / "hermes-agent", home / ".hermes"


def live_identities(live_paths, *, stat=os.stat) -> tuple[dict, list]:
    """Identity of each existing live path, and the live paths that do not exist."""
    ids: dict[tuple, Path] = {}
    missing: list[Path] = []
    for p in live_paths:
        try:
            st = stat(p)
        except FileNotFoundError:
            missing.append(Path(p))
            continue
        ids[(st.st_dev, st.st_ino)] = Path(p)
    return ids, missing


def check_write_roots(candidates, live_paths, *, stat=os.stat) -> LivePathHit | None:
    """The first candidate that is, or has an ancestor that is, a live path; else None.

    A candidate that does not exist yet is checked through its existing ancestors.
    """
    ids, _missing = live_identities(live_paths, stat=stat)
    if not ids:
        return None
    for cand in candidates:
        # realpath follows symlinks before resolving `..`, as the kernel does; abspath
        # collapses `..` as text. Both chains are walked, so neither reading slips past.
        for path in (Path(os.path.realpath(cand)), Path(os.path.abspath(cand))):
            for anc in (path, *path.parents):
                try:
                    st = stat(anc)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                live = ids.get((st.st_dev, st.st_ino))
                if live is not None:
                    return LivePathHit(Path(cand), anc, live)
    return None


def run_guard(candidates, live_install, live_root) -> tuple[LivePathHit | None, dict]:
    """Apply defaults and check; returns the hit (if any) and a record for the report."""
    d_install, d_root = default_live_paths()
    live = [Path(live_install or d_install), Path(live_root or d_root)]
    _ids, missing = live_identities(live)
    record = {
        "live_paths": [str(p) for p in live],
        "missing_live_paths": [str(p) for p in missing],
        "candidates": [str(c) for c in candidates],
    }
    return check_write_roots(candidates, live), record
