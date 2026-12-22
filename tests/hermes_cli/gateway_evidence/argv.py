"""Decode synthetic argument records."""

import re


ARGV_FIELD = re.compile(rb'(argc|a[0-9]+(?:_len|\[[0-9]+\])?)=("[^"]*"|[0-9A-Fa-f]*)(?: |$)')


ARG_NAME = re.compile(r"a(\d+)(?:\[(\d+)\]|(_len))?")


class Unknown(ValueError):
    """The evidence does not support a diagnostic conclusion."""


def require(condition, reason):
    if not condition:
        raise Unknown(reason)


def decode_argv(lines):
    fields = {}
    try:
        for line in lines:
            row = line.encode("ascii")
            pos = 0
            while pos < len(row):
                match = ARGV_FIELD.match(row, pos)
                require(match, "argv")
                name, word = match.groups()
                name = name.decode("ascii")
                require(name not in fields, "argv")
                fields[name] = word
                pos = match.end()
        count = int(fields.pop("argc"))
        require(0 <= count <= len(fields), "argv")
        plain, chunks, lengths = {}, {}, {}
        for name, word in fields.items():
            number, part, length = ARG_NAME.fullmatch(name).groups()
            i = int(number)
            require(number == str(i) and 0 <= i < count, "argv")
            if length:
                lengths[i] = int(word)
                continue
            arg = word[1:-1] if word.startswith(b'"') else bytes.fromhex(word.decode("ascii"))
            require(b"\0" not in arg, "argv")
            if part is None:
                plain[i] = arg
            else:
                j = int(part)
                require(part == str(j), "argv")
                chunks.setdefault(i, {})[j] = arg
        require(lengths.keys() == chunks.keys() and not plain.keys() & chunks.keys(), "argv")
        for i, parts in chunks.items():
            require(set(parts) == set(range(len(parts))), "argv")
            plain[i] = b"".join(parts[j] for j in range(len(parts)))
            require(lengths[i] == 2 * len(plain[i]), "argv")
        require(set(plain) == set(range(count)), "argv")
        return [plain[i].hex() for i in range(count)]
    except Unknown:
        raise
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise Unknown("argv") from exc
