#!/usr/bin/env bash
# Source this file, then call: hti_git_guard <dir> <expected-clone-root>
# It exits the shell unless <dir>'s git common dir is <expected-clone-root>/.git and lies
# outside the live install. Run it before every git write (fetch, commit, push, worktree add).
LIVE="${HTI_LIVE_GIT_PREFIX:-/home/macpro/.hermes/}"

hti_git_guard() {  # usage: hti_git_guard <dir> <expected-clone-root>
  local common
  common=$(git -C "$1" rev-parse --path-format=absolute --git-common-dir) || { echo "REFUSED: $1 is not a git folder" >&2; exit 1; }
  case "$common" in "$LIVE"*) echo "REFUSED: live git ($common)" >&2; exit 1 ;; esac
  [ "$common" = "$2/.git" ] || { echo "REFUSED: $1 uses $common, not $2/.git" >&2; exit 1; }
}
