import os
from pathlib import Path


def _status(field):
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith(field + ":"):
            return line.split(":", 1)[1].strip()
    raise AssertionError(field)


def test_no_capabilities():
    # CapEff is 0 for any non-root user; CapBnd is 0 only when every capability was dropped.
    assert int(_status("CapBnd"), 16) == 0, _status("CapBnd")
    assert int(_status("CapPrm"), 16) == 0
    assert int(_status("CapEff"), 16) == 0


def test_no_new_privileges():
    assert _status("NoNewPrivs") == "1"


def test_not_root():
    assert os.getuid() != 0
