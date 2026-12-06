#!/usr/bin/env bash
# One-time setup: a standalone clone of the fork plus a worktree on a new branch from
# origin/patch-tools. Every git write is preceded by the guard; a failed guard ends the script.
set -euo pipefail
C="${HTI_CLONE:-$HOME/code/hermes-agent-patch-tools}"         # overrides exist for the shell tests only
W="${HTI_WORKTREE:-$HOME/code/hermes-agent-patch-tools-wri2750}"
# shellcheck source=hti-git-guard.sh
source "$(dirname "${BASH_SOURCE[0]}")/hti-git-guard.sh"

if [ ! -e "$C" ]; then
  git clone https://github.com/writerflow/hermes-agent.git "$C"   # a new standalone clone
fi
hti_git_guard "$C" "$C"
git -C "$C" remote get-url upstream >/dev/null 2>&1 || {
  hti_git_guard "$C" "$C"; git -C "$C" remote add upstream https://github.com/NousResearch/hermes-agent.git; }
hti_git_guard "$C" "$C"; git -C "$C" fetch origin
hti_git_guard "$C" "$C"; git -C "$C" worktree add -b wri-2750-test-install-harness "$W" origin/patch-tools
hti_git_guard "$W" "$C"
echo "setup ok: $W"
