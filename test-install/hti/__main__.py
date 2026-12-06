"""hti command line. Exit codes: 0 ok, 2 refused by a guard, 3 usage, 4 probe failed, 5 disk abort."""
from __future__ import annotations

import argparse
import json
import sys

from . import cli


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        print(f'hti: usage error: {message}', file=sys.stderr)
        sys.exit(3)


def main(argv=None) -> int:
    parser = _Parser(prog='hti', description='Test-install harness for the pinned patch branch.')
    sub = parser.add_subparsers(dest='cmd', required=True, parser_class=_Parser)
    cli.register(sub)
    args = parser.parse_args(argv)
    try:
        out = args.func(args)
    except Exception as exc:  # map guard and probe errors to their exit codes
        code = getattr(exc, 'exit_code', None)
        if code is None:
            raise
        print(f'hti {args.cmd}: {exc}', file=sys.stderr)
        return code
    if out is not None:
        print(json.dumps(out, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == '__main__':
    sys.exit(main())
