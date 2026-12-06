from pathlib import Path


def _status(field):
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith(field + ":"):
            return line.split(":", 1)[1].strip()
    raise AssertionError(field)


def test_no_effective_capabilities():
    assert int(_status("CapEff"), 16) == 0


def test_no_new_privileges():
    assert _status("NoNewPrivs") == "1"


def test_not_root():
    import os

    assert os.getuid() != 0
