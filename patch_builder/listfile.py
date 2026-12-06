"""`patches.yaml`, schema 1 (TRD Domain model)."""
from __future__ import annotations

import datetime as dt
import hashlib
import re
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


SCHEMA = 1
UPSTREAM = "NousResearch/hermes-agent"
TOP_KEYS = {"schema", "upstream", "pin", "prs"}
PIN_KEYS = {"tag", "commit", "decided_by", "decided_on", "reference"}
ENTRY_KEYS = {"number", "reviewed_head", "extra_tests", "test_image", "pin_adjusted", "kept_closed", "note"}
ADJUSTED_KEYS = {"branch", "head", "based_on_head", "reason", "review"}
KEPT_KEYS = {"decided_by", "date", "reference", "last_head"}
TEST_IMAGES = {"pin", "cumulative"}
_HEX40 = re.compile(r"^[0-9a-f]{40}$")


def _mapping(value, field):
    if not isinstance(value, dict):
        raise ListError(field, "must be a mapping")
    return value


def _keys(value: dict, allowed: set, required: set, field: str):
    for key in value:
        if key not in allowed:
            raise ListError(f"{field}.{key}" if field else str(key), "unknown key")
    for key in sorted(required):
        if key not in value:
            raise ListError(f"{field}.{key}" if field else key, "required")


def _text(value, field, category="bad-list") -> str:
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if not isinstance(value, str) or not value.strip():
        raise ListError(field, "must be a non-empty string", category)
    return value


def _commit(value, field) -> str:
    if not isinstance(value, str) or not _HEX40.match(value):
        raise ListError(field, "must be a full 40-character lowercase commit ID")
    return value


def check_test_path(value, field) -> str:
    if not isinstance(value, str) or not value:
        raise ListError(field, "must be a non-empty string")
    if value.startswith("-"):
        raise ListError(field, "must not start with '-'")
    if value.startswith("/") or "\\" in value:
        raise ListError(field, "must be a relative path")
    parts = value.split("/")
    if ".." in parts or "." in parts or "" in parts:
        raise ListError(field, "must not contain '..', '.' or empty parts")
    if parts[0] != "tests":
        raise ListError(field, "must be under tests/")
    return value


def _pin(raw) -> Pin:
    pin = _mapping(raw, "pin")
    for key in pin:
        if key not in PIN_KEYS:
            raise ListError(f"pin.{key}", "unknown key")
    if pin.get("decided_by") != "Seth":
        raise ListError("pin.decided_by", "must be Seth (the pin is Seth's decision)", "pin-record")
    reference = pin.get("reference")
    if not isinstance(reference, str) or not reference.strip():
        raise ListError("pin.reference", "must name Seth's decision", "pin-record")
    if "decided_on" not in pin:
        raise ListError("pin.decided_on", "required", "pin-record")
    _keys(pin, PIN_KEYS, PIN_KEYS, "pin")
    return Pin(
        tag=_text(pin["tag"], "pin.tag"), commit=_commit(pin["commit"], "pin.commit"),
        decided_by="Seth", decided_on=_text(pin["decided_on"], "pin.decided_on", "pin-record"),
        reference=reference,
    )


def _entry(raw, i: int, seen: set) -> Entry:
    f = f"prs[{i}]"
    e = _mapping(raw, f)
    _keys(e, ENTRY_KEYS, {"number", "reviewed_head"}, f)
    number = e["number"]
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        raise ListError(f"{f}.number", "must be a positive integer")
    if number in seen:
        raise ListError(f"{f}.number", f"duplicate PR number {number}")
    seen.add(number)
    extra = e.get("extra_tests", [])
    if not isinstance(extra, list):
        raise ListError(f"{f}.extra_tests", "must be a list")
    extra = tuple(check_test_path(p, f"{f}.extra_tests[{j}]") for j, p in enumerate(extra))
    test_image = e.get("test_image", "pin")
    if test_image not in TEST_IMAGES:
        raise ListError(f"{f}.test_image", "must be pin or cumulative")
    adjusted = None
    if "pin_adjusted" in e:
        a = _mapping(e["pin_adjusted"], f"{f}.pin_adjusted")
        _keys(a, ADJUSTED_KEYS, ADJUSTED_KEYS, f"{f}.pin_adjusted")
        adjusted = PinAdjusted(
            branch=_text(a["branch"], f"{f}.pin_adjusted.branch"),
            head=_commit(a["head"], f"{f}.pin_adjusted.head"),
            based_on_head=_commit(a["based_on_head"], f"{f}.pin_adjusted.based_on_head"),
            reason=_text(a["reason"], f"{f}.pin_adjusted.reason"),
            review=_text(a["review"], f"{f}.pin_adjusted.review"),
        )
        if not adjusted.branch.startswith("pin-adjusted/"):
            raise ListError(f"{f}.pin_adjusted.branch", "must be a pin-adjusted/<pin-tag>/pr-<N> branch")
    kept = None
    if "kept_closed" in e:
        k = _mapping(e["kept_closed"], f"{f}.kept_closed")
        _keys(k, KEPT_KEYS, KEPT_KEYS, f"{f}.kept_closed")
        if k["decided_by"] != "Seth":
            raise ListError(f"{f}.kept_closed.decided_by", "must be Seth")
        kept = KeptClosed(
            decided_by="Seth", date=_text(k["date"], f"{f}.kept_closed.date"),
            reference=_text(k["reference"], f"{f}.kept_closed.reference"),
            last_head=_commit(k["last_head"], f"{f}.kept_closed.last_head"),
        )
    note = e.get("note")
    if note is not None and not isinstance(note, str):
        raise ListError(f"{f}.note", "must be a string")
    return Entry(
        number=number, reviewed_head=_commit(e["reviewed_head"], f"{f}.reviewed_head"),
        extra_tests=extra, test_image=test_image, pin_adjusted=adjusted, kept_closed=kept, note=note,
    )


def load_list(path) -> PatchList:
    raw = Path(path).read_bytes()
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ListError("(file)", f"not valid YAML: {exc}") from exc
    data = _mapping(data, "(file)")
    if data.get("schema") != SCHEMA:
        raise ListError("schema", f"must be {SCHEMA}; this builder does not know {data.get('schema')!r}")
    _keys(data, TOP_KEYS, TOP_KEYS, "")
    if data["upstream"] != UPSTREAM:
        raise ListError("upstream", f"must be {UPSTREAM}")
    pin = _pin(data["pin"])
    prs_raw = data["prs"]
    if prs_raw is None:
        prs_raw = []
    if not isinstance(prs_raw, list):
        raise ListError("prs", "must be a list (an empty list is valid)")
    seen: set = set()
    prs = tuple(_entry(e, i, seen) for i, e in enumerate(prs_raw))
    return PatchList(schema=SCHEMA, upstream=UPSTREAM, pin=pin, prs=prs, sha256=hashlib.sha256(raw).hexdigest())
