"""Per-PR state decision (TRD "Per-PR state decision"). The list entry's exceptions are checked first."""
from __future__ import annotations

from dataclasses import dataclass, field

UPSTREAM = "NousResearch/hermes-agent"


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


def _stop(category, reason, **evidence) -> Decision:
    return Decision("stop", category, reason, evidence=evidence)


def decide(meta, entry, pin, git) -> Decision:
    n = entry.number
    if meta is None:
        return _stop("unknown-pr", f"PR {n} was not found upstream")
    if meta.base_repo != UPSTREAM:
        return _stop("unknown-pr", f"PR {n} targets {meta.base_repo}, not {UPSTREAM}")

    if meta.merged:
        mc = meta.merge_commit_sha
        if not mc or not git.ensure_commit(mc):
            return _stop("containment-unknown", f"PR {n} is merged but its merge commit {mc} is not available",
                         merge_commit=mc)
        contained = git.is_ancestor(mc, pin.commit)
        if contained is True:
            evidence = {"merge_commit": mc, "check": f"git merge-base --is-ancestor {mc} {pin.commit} exit 0"}
            note = ""
            if entry.pin_adjusted is not None:
                note = "the pin already contains this PR, so its pin-adjusted version has no use"
                evidence["pin_adjusted_unused"] = entry.pin_adjusted.branch
            return Decision("skip", "skipped-contained", note, evidence=evidence)
        if contained is False:
            return _stop("merged-not-in-pin",
                         f"PR {n} is merged upstream as {mc}, which the pin {pin.commit} does not contain; "
                         "Seth raises the pin, or the entry leaves the list", merge_commit=mc)
        return _stop("containment-unknown", f"PR {n}: ancestry of merge commit {mc} is unknown", merge_commit=mc)

    if meta.state == "open":
        return _adjusted_or(entry, meta) or Decision(
            "carry", source=Source("open", meta.head_sha, "upstream", f"refs/pull/{n}/head"))

    if meta.state == "closed":
        kept = entry.kept_closed
        if kept is not None and kept.last_head == meta.head_sha:
            return _adjusted_or(entry, meta) or Decision(
                "carry", source=Source("kept-closed", kept.last_head, "upstream", f"refs/pull/{n}/head"))
        if kept is not None:
            return _stop("closed-unmerged",
                         f"PR {n} is closed without merge and its head {meta.head_sha} is not the kept "
                         f"last_head {kept.last_head}", api_head=meta.head_sha, last_head=kept.last_head)
        return _stop("closed-unmerged", f"PR {n} is closed without merge and has no kept_closed record from Seth")

    return _stop("unknown-pr", f"PR {n} has unknown state {meta.state!r}")


def _adjusted_or(entry, meta) -> Decision | None:
    """With a pin_adjusted record: carry the adjusted branch if it is current, else stop stale."""
    adj = entry.pin_adjusted
    if adj is None:
        return None
    if adj.based_on_head != meta.head_sha:
        return _stop("adjusted-stale",
                     f"PR {entry.number}: the adjusted version was made from {adj.based_on_head}, but the PR "
                     f"head is now {meta.head_sha}; re-adjust from the new head",
                     based_on_head=adj.based_on_head, pr_head=meta.head_sha)
    return Decision("carry", source=Source("pin-adjusted", adj.head, "origin", f"refs/heads/{adj.branch}"),
                    evidence={"branch": adj.branch, "based_on_head": adj.based_on_head, "review": adj.review})
