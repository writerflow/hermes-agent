"""CLI: `build` and `verify`. Tests inject a provider and an executor through main()."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import build as buildmod


class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # exit 3 (usage), not argparse's 2
        raise _UsageError(message)


def default_report_root() -> Path:
    return Path.home() / ".cache" / "hermes-patch-builds"


def parser() -> argparse.ArgumentParser:
    ap = _Parser(prog="build_patch_branch.py", description="Build or verify a patched Hermes branch.")
    sub = ap.add_subparsers(dest="command", required=True, parser_class=_Parser)
    b = sub.add_parser("build", help="build the destination ref from the pin plus the PR list")
    b.add_argument("--list", required=True, type=Path)
    b.add_argument("--destination", required=True)
    b.add_argument("--report-root", type=Path, default=None)
    b.add_argument("--live-install", type=Path, default=None)
    b.add_argument("--live-root", type=Path, default=None)
    b.add_argument("--test-timeout", type=int, default=1800)
    v = sub.add_parser("verify", help="rebuild a built branch commit by commit and compare trees")
    v.add_argument("--list", required=True, type=Path)
    v.add_argument("--ref", required=True)
    v.add_argument("--live-install", type=Path, default=None)
    v.add_argument("--live-root", type=Path, default=None)
    return ap


def main(argv=None, *, provider=None, executor=None) -> int:
    try:
        ns = parser().parse_args(argv)
    except _UsageError as exc:
        print(f"usage error: {exc}", file=sys.stderr)
        return buildmod.EXIT_USAGE
    if provider is None:
        from .provider import GitHubProvider
        provider = GitHubProvider()
    if ns.command == "build":
        args = buildmod.BuildArgs(
            list_path=ns.list.absolute(), destination=ns.destination,
            report_root=(ns.report_root or default_report_root()).absolute(),
            live_install=ns.live_install, live_root=ns.live_root,
            test_timeout=ns.test_timeout, cwd=Path.cwd(),
        )
        return buildmod.run_build(args, provider, executor)
    from . import verify as verifymod
    vargs = verifymod.VerifyArgs(list_path=ns.list.absolute(), ref=ns.ref, live_install=ns.live_install,
                                 live_root=ns.live_root, cwd=Path.cwd())
    return verifymod.run_verify(vargs, provider)
