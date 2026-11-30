"""Request a held child's scope and observe the job on the same user bus."""

from __future__ import annotations

import ctypes as c
import re
import time
from contextlib import contextmanager

_BROKER = b"org.freedesktop.DBus"
_BROKER_PATH = b"/org/freedesktop/DBus"
_SYSTEMD = b"org.freedesktop.systemd1"
_MANAGER = _SYSTEMD + b".Manager"
_MANAGER_PATH = b"/org/freedesktop/systemd1"
_JOB_PATH = _MANAGER_PATH + b"/job/"
_PTR = c.c_void_p
_STR = c.c_char_p
_OUT = c.POINTER(_PTR)


def _checked(status: int, operation: str) -> int:
    if status < 0:
        raise OSError(-status, f"systemd bus {operation} failed")
    return status


def _load_bus():
    lib = c.CDLL("libsystemd.so.0")
    signatures = {
        "new": (c.c_int, _OUT),
        "unref": (_PTR, _PTR),
        "set_address": (c.c_int, _PTR, _STR),
        "set_bus_client": (c.c_int, _PTR, c.c_int),
        "start": (c.c_int, _PTR),
        "message_new_method_call": (c.c_int, _PTR, _OUT, _STR, _STR, _STR, _STR),
        "message_unref": (_PTR, _PTR),
        "message_append": (c.c_int, _PTR, _STR),
        "message_read": (c.c_int, _PTR, _STR),
        "message_get_sender": (_STR, _PTR),
        "message_get_signature": (_STR, _PTR, c.c_int),
        "message_is_signal": (c.c_int, _PTR, _STR, _STR),
        "message_get_path": (_STR, _PTR),
        "call": (c.c_int, _PTR, _PTR, c.c_uint64, _PTR, _OUT),
        "process": (c.c_int, _PTR, _OUT),
        "wait": (c.c_int, _PTR, c.c_uint64),
    }
    for name, (result, *parameters) in signatures.items():
        func = getattr(lib, "sd_bus_" + name)
        func.restype = result
        func.argtypes = parameters
    return lib


class _Connection:
    def __init__(self, lib, bus, deadline):
        self.lib = lib
        self.bus = bus
        self.deadline = deadline

    def remaining(self) -> int:
        remaining = int((self.deadline - time.monotonic()) * 1_000_000)
        if remaining <= 0:
            raise OSError("systemd scope job timed out")
        return remaining

    @contextmanager
    def call(self, destination, path, interface, member, signature=b"", *args):
        lib = self.lib
        request, reply = _PTR(), _PTR()
        try:
            _checked(lib.sd_bus_message_new_method_call(
                self.bus, c.byref(request), destination, path, interface, member,
            ), "request setup")
            if signature:
                _checked(lib.sd_bus_message_append(request, signature, *args), "request encoding")
            _checked(lib.sd_bus_call(self.bus, request, self.remaining(), None, c.byref(reply)), "call")
            if lib.sd_bus_message_get_sender(reply) != destination:
                raise OSError("systemd bus reply sender differed from the request destination")
            yield reply
        finally:
            lib.sd_bus_message_unref(reply)
            lib.sd_bus_message_unref(request)

    def broker(self, member, signature=b"", *args):
        return self.call(_BROKER, _BROKER_PATH, _BROKER, member, signature, *args)

    def reply_value(self, message, signature):
        value = _STR()
        if (self.lib.sd_bus_message_get_signature(message, 1) != signature or
                self.lib.sd_bus_message_read(message, signature, c.byref(value)) <= 0 or value.value is None):
            raise OSError("systemd bus reply had the wrong shape")
        return value.value

    def wait_for_job(self, owner, job, unit) -> str:
        lib = self.lib
        # sd_bus_call leaves unrelated incoming messages queued, including a
        # JobRemoved sent before the start method replies.
        while True:
            self.remaining()
            message = _PTR()
            progress = _checked(lib.sd_bus_process(self.bus, c.byref(message)), "message processing")
            if message:
                try:
                    result = _job_result(lib, message, owner, job, unit)
                finally:
                    lib.sd_bus_message_unref(message)
                if result is not None:
                    if not re.fullmatch(rb"[a-z][a-z0-9-]{0,63}", result):
                        raise OSError("systemd scope job reported an invalid result")
                    return result.decode("ascii")
            if progress == 0:
                _checked(lib.sd_bus_wait(self.bus, self.remaining()), "wait")


def _job_result(lib, message, owner, job, unit):
    if not (lib.sd_bus_message_get_sender(message) == owner and
            lib.sd_bus_message_is_signal(message, _MANAGER, b"JobRemoved") > 0 and
            lib.sd_bus_message_get_path(message) == _MANAGER_PATH and
            lib.sd_bus_message_get_signature(message, 1) == b"uoss"):
        return None
    job_id = c.c_uint32()
    path, name, result = _STR(), _STR(), _STR()
    if lib.sd_bus_message_read(message, b"uoss", c.byref(job_id), c.byref(path),
                               c.byref(name), c.byref(result)) <= 0:
        raise OSError("systemd job signal was unreadable")
    if path.value == job and name.value == unit and job == _JOB_PATH + str(job_id.value).encode("ascii"):
        return result.value
    return None


def request_scope_job(address: str, bus_id: str, owner: str, unit: str, memory_max: int,
                      deadline: float) -> tuple[str, str]:
    """Return the matching job path and result, not proof of cgroup placement."""
    if not (address and re.fullmatch(r":[0-9]+\.[0-9]+", owner) and 0 < memory_max < 2**64):
        raise OSError("systemd scope request identity or policy was invalid")
    lib = _load_bus()
    bus = _PTR()
    _checked(lib.sd_bus_new(c.byref(bus)), "allocation")
    try:
        _checked(lib.sd_bus_set_address(bus, address.encode()), "address setup")
        _checked(lib.sd_bus_set_bus_client(bus, 1), "client setup")
        _checked(lib.sd_bus_start(bus), "connection")
        connection = _Connection(lib, bus, deadline)
        expected_owner = owner.encode("ascii")
        with connection.broker(b"GetId") as reply:
            if connection.reply_value(reply, b"s") != bus_id.encode("ascii"):
                raise OSError("systemd bus identity changed")
        with connection.broker(b"GetNameOwner", b"s", _SYSTEMD) as reply:
            if connection.reply_value(reply, b"s") != expected_owner:
                raise OSError("systemd manager identity changed")
        rule = (b"type='signal',sender='" + expected_owner + b"',path='" + _MANAGER_PATH +
                b"',interface='" + _MANAGER + b"',member='JobRemoved'")
        with connection.broker(b"AddMatch", b"s", rule):
            pass
        with connection.call(expected_owner, _MANAGER_PATH, _MANAGER, b"Subscribe"):
            pass
        # PIDs=[0] resolves the caller from bus credentials, not a numeric PID
        # supplied by a different process. A timeout must not trigger a retry.
        name = unit.encode("ascii")
        with connection.call(
            expected_owner, _MANAGER_PATH, _MANAGER, b"StartTransientUnit", b"ssa(sv)a(sa(sv))",
            name, b"fail", 5, b"PIDs", b"au", 1, c.c_uint32(0),
            b"OOMPolicy", b"s", b"continue", b"MemoryAccounting", b"b", 1,
            b"MemoryMax", b"t", c.c_uint64(memory_max), b"CollectMode", b"s", b"inactive-or-failed", 0,
        ) as reply:
            job = connection.reply_value(reply, b"o")
        if not job.startswith(_JOB_PATH) or not job[len(_JOB_PATH):].isdigit():
            raise OSError("systemd returned an invalid scope job")
        return job.decode("ascii"), connection.wait_for_job(expected_owner, job, name)
    finally:
        lib.sd_bus_unref(bus)
