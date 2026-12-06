"""Per-PR state decision (TRD "Per-PR state decision")."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Source:
    kind: str  # open | kept-closed | pin-adjusted
    head: str
    remote: str  # upstream | origin
    refspec: str  # what to fetch


@dataclass(frozen=True)
class Decision:
    kind: str  # carry | skip | stop
    category: str | None = None
    reason: str = ""
    source: Source | None = None
    evidence: dict = field(default_factory=dict)


def decide(meta, entry, pin, git) -> Decision:
    n = entry.number
    return Decision(
        "carry", source=Source("open", meta.head_sha, "upstream", f"refs/pull/{n}/head"),
    )
