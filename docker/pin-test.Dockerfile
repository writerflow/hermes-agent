# syntax=docker/dockerfile:1
# The per-PR test image: the pin's own runtime_base stage plus the pin's dev and test
# dependency groups in /opt/pin-venv. Built from the pin alone, before any PR code exists.
# The pin's source is bind-mounted for the one RUN that needs it, so it is in no layer
# and not on the import path; tests import the exported tree mounted at /work.
ARG BASE=hermes-pin-test-base:unset
FROM ${BASE}
ARG PIN
LABEL org.writerflow.pin=${PIN}
USER root
RUN --mount=type=bind,source=.,target=/src,rw \
    set -eu; \
    python3 -m pm.build_env --source /src --out /opt/pin-venv --cache /tmp/pin-uv-cache \
        --no-install-project --group dev --group test; \
    rm -rf /tmp/pin-uv-cache; \
    chmod -R a+rX /opt/pin-venv; \
    /opt/pin-venv/bin/python -c 'import pytest'
ENV HERMES_PYTHON=/opt/pin-venv/bin/python \
    HERMES_DISABLE_LAZY_INSTALLS=1
WORKDIR /work
