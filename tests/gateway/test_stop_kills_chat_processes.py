"""Invariant: messaging ``/stop`` kills the background processes THIS chat's session started (idle, or
mid-turn through the busy fast path) and never another chat's, so a forgotten server cannot outlive
the stop that should have ended it. Real ``GatewayRunner``, real process registry, real ``sleep``.
"""
import json
import time

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from tests.gateway.test_stop_ends_background_delegations import _Adapter
from terminal_backends.process_registry import process_registry

pytestmark = pytest.mark.platforms("posix")


def _status(key: str) -> list[str]:
    return [p["status"] for p in process_registry.list_sessions(session_key=key)]


@pytest.mark.asyncio
@pytest.mark.parametrize("session_state", ["idle", "busy"])
async def test_stop_kills_only_this_chats_background_processes(monkeypatch, session_state):
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "u1")
    adapter = _Adapter()
    runner = GatewayRunner(config=GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="x")}))
    runner.adapters = {Platform.TELEGRAM: adapter}
    def chat(chat_id: str) -> MessageEvent:
        source = SessionSource(platform=Platform.TELEGRAM, chat_id=chat_id, chat_type="dm", user_id="u1",
                               user_name="tester")
        return MessageEvent(text="/stop", message_type=MessageType.TEXT, source=source)
    event = chat(f"mine-{session_state}")
    source, key = event.source, adapter._event_session_key(event)
    other_key = adapter._event_session_key(chat(f"other-{session_state}"))
    mine = process_registry.spawn_local("sleep 300", session_key=key)
    other = process_registry.spawn_local("sleep 300", session_key=other_key)
    try:
        if session_state == "busy":
            reply = await runner._busy_stop_command(event, key, source)
        else:
            reply = await runner._handle_stop_command(event)
        assert "background process" in str(reply), reply  # not "No active task to stop."
        assert _status(key) == ["exited"]
        assert _status(other_key) == ["running"]  # another chat's process is untouched
    finally:
        for proc in (mine, other):
            process_registry.kill_process(proc.id)


# OPS620DIAG: bounded, read-only evidence for a macOS-only failure of the test below (see its
# assertion message). Test-only; remove this block, the ``diag`` lines and the message suffix together.
def _try(fn):
    try:
        return fn()
    except Exception as exc:
        return f"err:{type(exc).__name__}"


def _diag_kids(pid):
    """Count of non-zombie descendants (cap 8), read from the process table only: reaps nothing."""
    import psutil
    try:
        kids = psutil.Process(pid).children(recursive=True)
    except psutil.ZombieProcess:
        return "zombie"
    except psutil.NoSuchProcess:
        return "gone"
    live = 0
    for kid in kids:
        try:
            live += kid.status() != psutil.STATUS_ZOMBIE
        except psutil.Error:
            pass
    return min(live, 8)


def _diag_ps(pid):
    import psutil
    try:
        return psutil.Process(pid).status()
    except psutil.NoSuchProcess:
        return "gone"


def _diag_fields(proc, own_sid):
    """Allow-listed ints, bools and short enums of one test-created session. Read from the held
    object, never through ``get()``, which returns None for a session of another sandbox."""
    from gateway.status import _pid_exists, get_process_start_time
    from terminal_backends.hosted_scope import current_sandbox_key
    from terminal_backends.process_registry import process_registry
    return {
        "id": proc.id[:12], "pid": proc.pid, "own_sid": proc.session_key == own_sid,
        "exited": proc.exited, "code": proc.exit_code, "why": str(proc.completion_reason)[:24],
        "src": str(proc.termination_source)[:24], "sb": proc.sandbox_key == current_sandbox_key(),
        "ssp": proc._scope_stop_pending, "hst": proc.host_start_time,
        "st": _try(lambda: get_process_start_time(proc.pid)), "ps": _try(lambda: _diag_ps(proc.pid)),
        "alive": _try(lambda: _pid_exists(proc.pid)), "kids": _try(lambda: _diag_kids(proc.pid)),
        "vis": process_registry.get(proc.id) is not None,  # the only get(): read-only for a local spawn
        "inreg": (process_registry._running.get(proc.id) is proc
                  or process_registry._finished.get(proc.id) is proc),
    }


class _StopDiag:
    """Pass-through spies and read-only captures around ``/stop``. Nothing here polls, waits, reaps or
    reconciles a process, and every failure inside it is recorded as ``diag_error``, never raised."""

    MAX_CHARS = 1500

    def __init__(self, mine, other, mine_sid, other_sid):
        self.held = {"mine": (mine, mine_sid), "other": (other, other_sid)}
        self.t_spawn = time.monotonic_ns()
        self.snap, self.calls, self.kills, self.errors = {}, [], [], []

    def _ms(self):
        return (time.monotonic_ns() - self.t_spawn) // 1_000_000

    def _fail(self, exc):
        if len(self.errors) < 4:
            self.errors.append(type(exc).__name__)

    def capture(self, tag):
        try:
            self.snap[tag] = {"ms": self._ms(), **{name: _diag_fields(proc, sid)
                                                  for name, (proc, sid) in self.held.items()}}
        except Exception as exc:
            self._fail(exc)

    def install(self, monkeypatch):
        try:
            from gateway import stop_processes
            from terminal_backends.process_registry import process_registry
            original_ids, original_kill = stop_processes.chat_process_ids, process_registry.kill_process
        except Exception as exc:
            return self._fail(exc)

        def chat_ids(*args, **kwargs):
            record = self._before(args, kwargs)
            result = original_ids(*args, **kwargs)
            self._after(record, result)
            return result

        def kill(*args, **kwargs):
            try:
                result = original_kill(*args, **kwargs)
            except BaseException as exc:
                self._kill_record(args, kwargs, {"status": "raised", "error": type(exc).__name__})
                raise
            self._kill_record(args, kwargs, result)
            return result

        monkeypatch.setattr(stop_processes, "chat_process_ids", chat_ids)
        monkeypatch.setattr(process_registry, "kill_process", kill)

    def _before(self, args, kwargs):
        """The three filter terms ``chat_process_ids`` evaluates (stop_processes.py), taken from copies
        of its arguments before the original runs. An argument that is not a set, list or tuple is
        never iterated: K is then unknown, which routes the failure to row E."""
        try:
            from terminal_backends.hosted_scope import sandbox_visible
            if len(self.calls) >= 4:
                return None
            session_keys = args[0] if args else kwargs.get("session_keys")
            conversation_ids = args[1] if len(args) > 1 else kwargs.get("conversation_ids", ())
            copies = [list(v) if isinstance(v, (set, frozenset, list, tuple)) else None
                      for v in (session_keys, conversation_ids)]
            known = None not in copies
            keys = {k for k in (*(copies[0] or ()), *(copies[1] or ())) if isinstance(k, str) and k}
            record = {"ms": self._ms(), "unc": not known, "nkeys": len(keys),
                      "cid8": [k[:8] for k in (copies[1] or ()) if isinstance(k, str)][:4]}
            for name, (proc, sid) in self.held.items():
                record[name] = {
                    "K": (proc.session_key in keys) if known else None,
                    "S": sandbox_visible(proc.sandbox_key),
                    "X": bool(proc.exited and not proc._scope_stop_pending),
                    "code": proc.exit_code, "kids": _try(lambda: _diag_kids(proc.pid)),
                    "sid_in_cid": sid in (copies[1] or ()), "sid_in_keys": sid in keys}
            self.calls.append(record)
            return record
        except Exception as exc:
            self._fail(exc)
            return None

    def _after(self, record, result):
        try:
            if record is None:
                return
            record["ret"] = sorted(str(i)[:12] for i in result)[:8]
            for name, (proc, _) in self.held.items():
                item = record[name]
                item["R"] = proc.id in result
                item["ok"] = (item["K"] and item["S"] and not item["X"]) == item["R"] if item["K"] is not None else False
        except Exception as exc:
            self._fail(exc)

    def _kill_record(self, args, kwargs, result):
        try:
            if len(self.kills) < 8:
                target = args[0] if args else kwargs.get("session_id")
                self.kills.append({
                    "id": str(target)[:12], "ms": self._ms(), "post": "T1" in self.snap,
                    "src": str(kwargs.get("source", ""))[:24], "status": str(result.get("status"))[:24],
                    "err": str(result.get("error", ""))[:120], "ssf": "scope_stop_failed" in result})
        except Exception as exc:
            self._fail(exc)

    def rows(self):
        """Every row of the pre-registered reading that matches the first ``chat_process_ids`` call."""
        call, rows = (self.calls[0] if self.calls else None), []
        if call is not None:
            mine, ids = call["mine"], {k["id"]: k for k in self.kills if not k["post"]}
            if mine["X"]:
                rows.append("A")
            if mine["K"] is False:
                rows.append("B")
            if not mine["S"]:
                rows.append("C")
            mine_id = self.held["mine"][0].id[:12]
            kill = ids.get(mine_id)
            if mine.get("R") and (kill is None or kill["status"] not in {"killed", "already_exited"} or kill["ssf"]):
                rows.append("D")
        if call is None or self.errors or not rows or any(
                not c[name].get("ok") for c in self.calls for name in self.held):
            rows.append("E")
        return rows

    def render(self):
        try:
            dump = lambda value: json.dumps(value, sort_keys=True, separators=(",", ":"))
            text = (f"OPS620DIAG rows={''.join(self.rows())} calls={dump(self.calls)} kills={dump(self.kills)}"
                    f" T0={dump(self.snap.get('T0'))} T1={dump(self.snap.get('T1'))}"
                    f" diag_error={','.join(self.errors) or 'none'}")
        except Exception as exc:
            text = f"OPS620DIAG diag_error={type(exc).__name__}"
        if len(text) <= self.MAX_CHARS:
            return text
        cut = self.MAX_CHARS - 20  # room for the suffix: the whole message stays within the cap
        return f"{text[:cut]}...<{len(text) - cut} more>"


@pytest.mark.asyncio
async def test_stop_kills_a_process_a_subagent_handed_back_to_this_chat(monkeypatch):
    """``handoff_process`` re-keys a subagent's process to the parent agent's ``session_id`` (the
    conversation id), not the route key: an idle ``/stop`` still ends it, and never another chat's."""
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "u1")
    adapter = _Adapter()
    runner = GatewayRunner(config=GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="x")}))
    runner.adapters = {Platform.TELEGRAM: adapter}

    def chat(chat_id: str) -> MessageEvent:
        source = SessionSource(platform=Platform.TELEGRAM, chat_id=chat_id, chat_type="dm", user_id="u1",
                               user_name="tester")
        return MessageEvent(text="/stop", message_type=MessageType.TEXT, source=source)

    event, other_event = chat("handoff-mine"), chat("handoff-other")
    mine_sid = (await runner.async_session_store.get_or_create_session(event.source)).session_id
    other_sid = (await runner.async_session_store.get_or_create_session(other_event.source)).session_id
    mine = process_registry.spawn_local("sleep 300", session_key=mine_sid)
    other = process_registry.spawn_local("sleep 300", session_key=other_sid)
    diag = _StopDiag(mine, other, mine_sid, other_sid)
    diag.install(monkeypatch)
    diag.capture("T0")
    try:
        reply = await runner._handle_stop_command(event)
        diag.capture("T1")
        assert "background process" in str(reply), f"{reply} {diag.render()}"
        assert _status(mine_sid) == ["exited"]
        assert _status(other_sid) == ["running"]
    finally:
        for proc in (mine, other):
            process_registry.kill_process(proc.id)
