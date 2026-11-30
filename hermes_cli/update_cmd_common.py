"""Shared leaf helpers for the ``hermes update`` modules (no Hermes imports; no cycle)."""

import logging
import sys
from contextlib import contextmanager

# Log-record parity with the origin module.
logger = logging.getLogger("hermes_cli.update_cmd")


def _update_movement_baseline(run_git, git_cmd, pre_pull_sha, pre_sync_sha, rollback_branch, target_sha):
    """Distinguish a branch awaiting repair from an already-applied early sync."""
    if rollback_branch is not None and pre_pull_sha and target_sha:
        # Target already in the branch => checkout/early sync did the moving (even if its push
        # failed), so count from pre_sync. Anything else (rc 1, or 128 for an unresolvable SHA)
        # verifies from the branch tip, so a no-op merge fails loudly instead of passing.
        contains_target = run_git(
            git_cmd, ["merge-base", "--is-ancestor", target_sha, pre_pull_sha])
        if contains_target.returncode != 0:
            return pre_pull_sha
    return pre_sync_sha or pre_pull_sha


def _record_stop(reason: str, *, without_receipt: str | None = None) -> None:
    """Name the exit about to stop this update as one closed token (see update_receipt.record_stop_reason).

    ``without_receipt`` (``refused``/``failed``) is for an exit that fires before the receipt
    opens: a metrics row only. The receipt module is read from ``sys.modules``, never imported:
    an older updater can load this tree after the swap while its own, older ``update_receipt``
    (without these calls) stays loaded.
    """
    receipt = sys.modules.get("hermes_cli.update_receipt")
    if without_receipt is None:
        record = getattr(receipt, "record_stop_reason", None)
        if record is not None:
            record(reason)
    elif (record := getattr(receipt, "record_stop_without_receipt", None)) is not None:
        record(reason, without_receipt)


@contextmanager
def _best_effort(message: str):
    """Run a non-critical update step; swallow ``Exception`` and log it at debug.

    The updater must never die on bookkeeping (receipt, notices, cache seeds):
    ``message`` is the ``%s``-style debug line the inline ``try/except`` used.
    """
    try:
        yield
    except Exception as exc:
        logger.debug(message, exc)
