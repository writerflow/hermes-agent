#!/usr/bin/env bash
# T-ALL: logic tests (T-L1) then real-Docker tests with the stand-in image (T-L2).
# Either run fails the script, including a run that collects zero tests (pytest exit 5).
# Host tests (T-HOST) never run here; they need HTI_HOST_TESTS=1 on the MacPro.
set -euo pipefail
cd "$(dirname "$0")"
PY="${HTI_PYTHON:-python3}"
TESTS="${HTI_TEST_PATH:-tests}"
TMP="${HTI_PYTEST_TMP:-.pytest-tmp}"
mkdir -p "$TMP"
"$PY" -m pytest "$TESTS" -m "not docker and not host" -q -p no:cacheprovider --basetemp="$TMP/l1"
"$PY" -m pytest "$TESTS" -m docker -q -p no:cacheprovider --basetemp="$TMP/l2"
