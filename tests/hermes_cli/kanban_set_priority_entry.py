"""Test-only entry point for the WRI-2670 real-process tests (A2: no product hook, no HERMES_* env).

Runs ``hermes kanban ...`` after wrapping named module functions with file-barrier seams. The
test passes the seams as JSON in ``WRI2670_SEAMS``::

    [{"target": "hermes_cli.kanban_db_connect:connect",   # module:attribute to wrap
      "when": "before" | "after",                          # around the original call
      "nth": 2,                                            # only this call (1-based); omit = all
      "count_file": "<path>",                              # append one line per call (A10)
      "signal": "<path>", "wait": "<path>",                # write signal, then block on wait file
      "actions": [{"op": "replace", "src": "...", "dst": "..."}]}]  # run after the barrier

``WRI2670_AUDIT_BOARD=<path>`` installs an ``open`` audit hook (A12) that is armed only while the
wrapped ``kanban_db_priority.write_txn`` is active; violations are appended to
``WRI2670_AUDIT_LOG``. ``WRI2670_MODE=audit-selftest`` opens the board by every path type inside
the armed window and exits, to show the hook sees each of them.
"""

from __future__ import annotations

import contextlib
import functools
import importlib
import json
import os
import sys
from pathlib import Path

WAIT_LIMIT_S = 120.0


def _wait_for(path: str) -> None:
    from tests.waiting import wait_until

    wait_until(lambda: os.path.exists(path), timeout=WAIT_LIMIT_S, what=f"seam file {path}")


def _run_actions(actions: list[dict]) -> None:
    for act in actions:
        if act["op"] == "replace":
            os.replace(act["src"], act["dst"])
        elif act["op"] == "link":
            os.link(act["src"], act["dst"])
        else:  # pragma: no cover - test authoring error
            raise SystemExit(f"unknown seam action {act!r}")


def _seam(spec: dict) -> None:
    if spec.get("signal"):
        Path(spec["signal"]).write_text("1")
    if spec.get("wait"):
        _wait_for(spec["wait"])
    _run_actions(spec.get("actions", []))


def _wrap(spec: dict) -> None:
    modname, attr = spec["target"].split(":")
    mod = importlib.import_module(modname)
    orig = getattr(mod, attr)
    calls = {"n": 0}

    @functools.wraps(orig)
    def wrapper(*a, **k):
        calls["n"] += 1
        if spec.get("count_file"):
            with open(spec["count_file"], "a") as fh:
                fh.write("1\n")
        hit = spec.get("nth") in (None, calls["n"])
        if hit and spec["when"] == "before":
            _seam(spec)
        result = orig(*a, **k)
        if hit and spec["when"] == "after":
            _seam(spec)
        return result

    setattr(mod, attr, wrapper)


class _Audit:
    """``open`` audit hook, armed only inside ``write_txn``; handles str, bytes, PathLike, int fd."""

    def __init__(self, board: str, log: str):
        self.armed = False
        self.log = log
        real = os.path.realpath(board)
        self.watched = {real, real + "-wal", real + "-shm", real + "-journal"}
        sys.addaudithook(self._hook)

    def _resolve(self, target) -> str | None:
        if isinstance(target, int):
            try:
                return os.path.realpath(os.readlink(f"/proc/self/fd/{target}"))
            except OSError:
                return None
        try:
            return os.path.realpath(os.fsdecode(os.fspath(target)))
        except (TypeError, ValueError):
            return None

    def _hook(self, event, args):
        if event != "open" or not self.armed:
            return
        self.armed = False  # the resolve below must not re-enter
        try:
            if self._resolve(args[0]) in self.watched:
                with open(self.log, "a") as fh:  # not watched: a different path
                    fh.write(f"{type(args[0]).__name__}\n")
        finally:
            self.armed = True

    def wrap_write_txn(self) -> None:
        mod = importlib.import_module("hermes_cli.kanban_db_priority")
        orig = mod.write_txn
        audit = self

        @contextlib.contextmanager
        def armed(*a, **k):
            with orig(*a, **k) as conn:
                audit.armed = True
                try:
                    yield conn
                finally:
                    audit.armed = False

        mod.write_txn = armed


def _selftest(audit: _Audit, board: str) -> None:
    audit.armed = True
    for target in (board, os.fsencode(board), Path(board)):
        with open(target, "rb"):
            pass
    fd = os.open(board, os.O_RDONLY)
    with open(fd, "rb", closefd=True):
        pass
    audit.armed = False


def main() -> None:
    for spec in json.loads(os.environ.get("WRI2670_SEAMS", "[]")):
        _wrap(spec)
    board = os.environ.get("WRI2670_AUDIT_BOARD")
    if board:
        audit = _Audit(board, os.environ["WRI2670_AUDIT_LOG"])
        if os.environ.get("WRI2670_MODE") == "audit-selftest":
            _selftest(audit, board)
            return
        audit.wrap_write_txn()
    from hermes_cli.main import main as hermes_main

    sys.argv = ["hermes", *sys.argv[1:]]
    hermes_main()


if __name__ == "__main__":
    main()
