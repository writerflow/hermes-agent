"""Select known synthetic marker groups from the contiguous guest audit input."""

from collections import defaultdict
from dataclasses import dataclass

from .dispatcher_cut import EOE, MAX_PREFIX, SYSCALL, frames
from .exec_aux import ExecutedFixture, PathFact, PROCTITLE, _fields, matches_exec

_FORK_CALLS = {b"56", b"57", b"58", b"435"}
_MILLISECOND = 1_000_000


@dataclass(frozen=True)
class MarkerFacts:
    label: str
    exec: ExecutedFixture
    fork_executable: bytes
    fork_title: bytes
    fork_window: tuple[int, int]
    exec_window: tuple[int, int]


def _clock_matches(key, window):
    if (not isinstance(window, tuple) or len(window) != 2
            or not all(type(reading) is int for reading in window)
            or not 0 <= window[0] <= window[1]):
        return False
    second, millisecond, _ = key
    start = (1000 * second + millisecond) * _MILLISECOND
    return window[0] < start + _MILLISECOND and start <= window[1]


def _members(raw):
    groups = defaultdict(list)
    syscall_fields = defaultdict(list)
    endings = {}
    serial_keys = {}
    for key, kind, body, end in frames(raw):
        if serial_keys.setdefault(key[2], key) != key or key in endings:
            raise ValueError("inconsistent event key or record after its terminator")
        if kind == EOE:
            if body != b"":
                raise ValueError("malformed event terminator")
            endings[key] = end
            continue
        groups[key].append((kind, body))
        if kind == SYSCALL:
            if not isinstance(body, bytes):
                raise ValueError("unreadable syscall group")
            syscall_fields[key].append(_fields(body))
    return groups, syscall_fields, endings


def _candidate_scalar(row, key):
    token = row.get(key, b"").strip(b'"')
    try:
        return str(int(token)).encode("ascii")
    except ValueError:
        return token


def _fork_candidate(row, parent, child):
    return (_candidate_scalar(row, b"syscall") in _FORK_CALLS
            and _candidate_scalar(row, b"pid") == parent
            and _candidate_scalar(row, b"exit") == child)


def _exec_candidate(row, child):
    return _candidate_scalar(row, b"syscall") == b"59" and _candidate_scalar(row, b"pid") == child


def _matches_fork(rows, syscall, fact):
    expected = {b"arch": b"c000003e", b"success": b"yes", b"items": b"0", b"uid": b"1000",
                b"key": b'"calibration"', b"exe": b'"' + fact.fork_executable + b'"',
                b"pid": str(fact.exec.parent).encode("ascii"), b"exit": str(fact.exec.child).encode("ascii")}
    if len(rows) != 2 or [kind for kind, _ in rows] != [SYSCALL, PROCTITLE]:
        return False
    if syscall.get(b"syscall") not in _FORK_CALLS or not all(
            syscall.get(key) == value for key, value in expected.items()):
        return False
    if not isinstance(rows[1][1], bytes):
        return False
    title = _fields(rows[1][1])
    if title.keys() != {b"proctitle"}:
        return False
    token = title[b"proctitle"]
    if len(token) != len(fact.fork_title) * 2:
        return False
    return token.lower() == fact.fork_title.hex().encode("ascii")


def live_cut(raw, facts):
    """Use authorized independent marker facts. Return exact groups and last required end offset."""
    if (not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_PREFIX
            or not isinstance(facts, tuple) or not facts
            or not all(isinstance(fact, MarkerFacts) and fact.label for fact in facts)
            or len({fact.label for fact in facts}) != len(facts)):
        raise ValueError("missing or malformed marker cohort")
    groups, syscall_fields, endings = _members(raw)
    selected = {}
    seen = set()
    for fact in facts:
        parent = str(fact.exec.parent).encode("ascii")
        child = str(fact.exec.child).encode("ascii")
        forks = [key for key, rows in syscall_fields.items()
                 if any(_fork_candidate(row, parent, child) for row in rows)]
        execs = [key for key, rows in syscall_fields.items()
                 if any(_exec_candidate(row, child) for row in rows)]
        if len(forks) != 1 or len(execs) != 1:
            raise ValueError("missing or ambiguous marker event group")
        fork, executed = forks[0], execs[0]
        distinct = {fork, executed}
        if (len(distinct) != 2 or distinct & seen or not distinct <= endings.keys()
                or len(syscall_fields[fork]) != 1 or len(syscall_fields[executed]) != 1):
            raise ValueError("missing terminator or inconsistent marker event group")
        if not _clock_matches(fork, fact.fork_window) or not _clock_matches(executed, fact.exec_window):
            raise ValueError("marker audit stamp is outside its independently observed window")
        if executed[:2] < fork[:2]:
            raise ValueError("exec audit timestamp precedes the creating fork")
        if (not _matches_fork(groups[fork], syscall_fields[fork][0], fact)
                or not matches_exec(groups[executed], fact.exec)):
            raise ValueError("marker group differs from the independent observations")
        selected[fact.label] = {"fork": list(fork), "exec": list(executed)}
        seen.update(distinct)
    return selected, max(endings[key] for key in seen)


def _valid_path(path):
    return (type(path) is PathFact and type(path.name) is bytes and bool(path.name)
            and type(path.device) is tuple and len(path.device) == 2
            and all(type(value) is int and value >= 0 for value in
                    (*path.device, path.mode, path.uid, path.gid))
            and type(path.inode) is int and path.inode > 0)


def valid_marker(fact):
    if type(fact) is not MarkerFacts or type(fact.label) is not str or type(fact.exec) is not ExecutedFixture:
        return False
    executed = fact.exec
    return (
        all(type(value) is int and value > 0 for value in (executed.parent, executed.child))
        and executed.parent != executed.child
        and all(type(value) is bytes and value for value in
                (executed.executable, executed.cwd, executed.title, fact.fork_executable, fact.fork_title))
        and type(executed.argv) is tuple and bool(executed.argv)
        and all(type(arg) is bytes for arg in executed.argv)
        and type(executed.paths) is tuple and len(executed.paths) == 2
        and all(_valid_path(path) for path in executed.paths)
        and all(type(window) is tuple and len(window) == 2
                and all(type(value) is int for value in window)
                and 0 <= window[0] <= window[1] for window in (fact.fork_window, fact.exec_window))
    )
