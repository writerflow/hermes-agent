"""Validate selected binary audit exec rows against independent fixture facts."""

import re
from collections import defaultdict
from dataclasses import dataclass

from .argv import ARGV_FIELD, decode_argv

SYSCALL, EXECVE, CWD, PATH, PROCTITLE = 1300, 1309, 1307, 1302, 1327
_FIELDS = re.compile(rb'([A-Za-z_][A-Za-z_0-9]*)=("[^"\x00-\x1f]*"|[^\s"\x00-\x1f]+)(?: +|$)')
_SUPPORTED = {SYSCALL, EXECVE, CWD, PATH, PROCTITLE}


@dataclass(frozen=True)
class PathFact:
    name: bytes
    device: tuple[int, int]
    inode: int
    mode: int
    uid: int
    gid: int


@dataclass(frozen=True)
class ExecutedFixture:
    parent: int
    child: int
    executable: bytes
    cwd: bytes
    argv: tuple[bytes, ...]
    paths: tuple[PathFact, ...]
    title: bytes


def _fields(row):
    values = {}
    pos = 0
    while pos < len(row):
        match = _FIELDS.match(row, pos)
        if match is None:
            raise ValueError("malformed audit fields")
        key, token = match.groups()
        if key in values:
            raise ValueError("repeated audit field")
        values[key] = token
        pos = match.end()
    return values


def _integer(value, base):
    valid = {8: rb"[0-7]+", 10: rb"[0-9]+", 16: rb"[0-9a-fA-F]+"}
    if not re.fullmatch(valid[base], value):
        raise ValueError("invalid audit number")
    return int(value, base)


def _observe_path(row, index):
    fields = _fields(row)
    if _integer(fields[b"item"], 10) != index or fields[b"nametype"] != b"NORMAL":
        raise ValueError("unexpected path identity")
    name = fields[b"name"]
    if not name.startswith(b'"'):
        raise ValueError("unexpected fixture path spelling")
    major, minor = fields[b"dev"].split(b":")
    return PathFact(name[1:-1], (_integer(major, 16), _integer(minor, 16)),
                    _integer(fields[b"inode"], 10), _integer(fields[b"mode"], 8),
                    _integer(fields[b"ouid"], 10), _integer(fields[b"ogid"], 10))


def _native_argv(rows):
    for row in rows:
        fields = list(ARGV_FIELD.finditer(row))
        if not fields or not all(match[2] for match in fields):
            raise ValueError("empty or malformed native EXECVE row")
    return decode_argv([row.decode("ascii") for row in rows])


def matches_exec(rows, fixture):
    """Confirm a selected event's rows without using PROCTITLE to reconstruct argv."""
    if len(fixture.paths) != 2 or min(fixture.parent, fixture.child) <= 0 or fixture.parent == fixture.child:
        return False
    groups = defaultdict(list)
    for kind, body in rows:
        if kind not in _SUPPORTED or not isinstance(body, bytes):
            return False
        groups[kind].append(body)
    if not all(len(groups[kind]) == 1 for kind in (SYSCALL, CWD, PROCTITLE)):
        return False
    if not groups[EXECVE] or len(groups[PATH]) != len(fixture.paths):
        return False
    try:
        call = _fields(groups[SYSCALL][0])
        wanted = {b"arch": b"c000003e", b"syscall": b"59", b"success": b"yes", b"exit": b"0",
                  b"uid": b"1000", b"key": b'"calibration"', b"exe": b'"' + fixture.executable + b'"'}
        if not all(call.get(key) == value for key, value in wanted.items()):
            return False
        if (_integer(call[b"ppid"], 10), _integer(call[b"pid"], 10), _integer(call[b"items"], 10)) != (
                fixture.parent, fixture.child, len(fixture.paths)):
            return False
        if _fields(groups[CWD][0]) != {b"cwd": b'"' + fixture.cwd + b'"'}:
            return False
        if tuple(_observe_path(row, i) for i, row in enumerate(groups[PATH])) != fixture.paths:
            return False
        title = _fields(groups[PROCTITLE][0])
        if title.keys() != {b"proctitle"} or not re.fullmatch(rb"[0-9a-fA-F]+", title[b"proctitle"]):
            return False
        if bytes.fromhex(title[b"proctitle"].decode("ascii")) != fixture.title:
            return False
        return _native_argv(groups[EXECVE]) == [arg.hex() for arg in fixture.argv]
    except (KeyError, ValueError):
        return False
