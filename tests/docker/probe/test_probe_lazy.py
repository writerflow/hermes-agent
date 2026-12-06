import os


def test_lazy_installs_disabled():
    assert os.environ.get("HERMES_DISABLE_LAZY_INSTALLS") == "1"
