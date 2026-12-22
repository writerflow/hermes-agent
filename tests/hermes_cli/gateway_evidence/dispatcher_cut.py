"""Read framed marker evidence and bind its receipt."""

import hashlib
import re
import struct


HEADER = struct.Struct('<IIII')


MAX_PAYLOAD = 8970


SYSCALL, EXECVE, EOE = 1300, 1309, 1320


EVENT = re.compile(rb'audit\(([0-9]+)\.([0-9]{3}):([1-9][0-9]*)\):(?: ([ -~]*))?\n?')


MAX_PREFIX = 96 * 1024


EVENT_KEY = re.compile(rb'audit\(([0-9]+)\.([0-9]{3}):([1-9][0-9]*)\):')


def frames(raw):
    offset = 0
    while offset < len(raw):
        if len(raw) - offset < HEADER.size:
            raise ValueError('incomplete header')
        version, header_size, kind, length = HEADER.unpack_from(raw, offset)
        end = offset + HEADER.size + length
        if version != 0 or header_size != HEADER.size or not 0 < length <= MAX_PAYLOAD or end > len(raw):
            raise ValueError('invalid or incomplete binary frame')
        payload = raw[offset + HEADER.size:end]
        content, _, padding = payload.partition(b'\x00')
        key = EVENT_KEY.match(content)
        match = EVENT.fullmatch(content) if not any(padding) else None
        if match is None and kind in (SYSCALL, EXECVE, EOE):
            raise ValueError('required record type without a complete event payload')
        if key is not None:
            event = tuple(int(part) for part in key.groups())
            body = (match[4] or b'') if match else None
            yield event, kind, body, end
        offset = end


def bound_identity(identity, boot):
    return (isinstance(identity, dict) and set(identity) == {'boot', 'pid', 'birth', 'uid'}
            and identity['boot'] == boot and all(type(identity[field]) is int and identity[field] > 0
                                                 for field in ('pid', 'birth'))
            and type(identity['uid']) is int and identity['uid'] >= 0)


def prepare(raw, expected, request, recorder, sealed_at, *, select_cut):
    if (not isinstance(request, dict) or set(request) != {'boot', 'fixture', 'nonce'}
            or not all(isinstance(value, str) and value for value in request.values())
            or not bound_identity(recorder, request['boot']) or type(sealed_at) is not int or sealed_at <= 0):
        return None
    try:
        events, end = select_cut(raw, expected)
    except ValueError:
        return None
    prefix = raw[:end]
    return prefix, dict(request=request.copy(), recorder=recorder.copy(), sealed_at=sealed_at,
                        events=events, byte_count=end, sha256=hashlib.sha256(prefix).hexdigest())


def clean_status(status, daemon):
    return (isinstance(status, dict) and bound_identity(status.get('daemon'), daemon['boot'])
            and status['daemon'] == daemon
            and type(status.get('observed_at')) is int and status['observed_at'] > 0
            and type(status.get('kernel_loss')) is int and status['kernel_loss'] == 0
            and status.get('complete') is True and status.get('overflow') is False
            and status.get('suspended') is False)
