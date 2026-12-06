"""`patches.yaml`, schema 1 (TRD Domain model)."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import yaml


class ListError(Exception):
    """A list problem. category is `pin-record` (stop, exit 1) or `bad-list` (usage, exit 3)."""

    def __init__(self, field: str, reason: str, category: str = "bad-list"):
        super().__init__(f"{field}: {reason}")
        self.field = field
        self.reason = reason
        self.category = category


@dataclass(frozen=True)
class Pin:
    tag: str
    commit: str
    decided_by: str
    decided_on: str
    reference: str


@dataclass(frozen=True)
class PinAdjusted:
    branch: str
    head: str
    based_on_head: str
    reason: str
    review: str


@dataclass(frozen=True)
class KeptClosed:
    decided_by: str
    date: str
    reference: str
    last_head: str


@dataclass(frozen=True)
class Entry:
    number: int
    reviewed_head: str
    extra_tests: tuple = ()
    test_image: str = "pin"
    pin_adjusted: PinAdjusted | None = None
    kept_closed: KeptClosed | None = None
    note: str | None = None


@dataclass(frozen=True)
class PatchList:
    schema: int
    upstream: str
    pin: Pin
    prs: tuple
    sha256: str


def load_list(path) -> PatchList:
    raw = Path(path).read_bytes()
    data = yaml.safe_load(raw)
    pin = data["pin"]
    prs = []
    for e in data.get("prs") or []:
        prs.append(Entry(number=e["number"], reviewed_head=e["reviewed_head"]))
    return PatchList(
        schema=data["schema"], upstream=data["upstream"],
        pin=Pin(pin["tag"], pin["commit"], pin["decided_by"], str(pin["decided_on"]), pin["reference"]),
        prs=tuple(prs), sha256=hashlib.sha256(raw).hexdigest(),
    )
