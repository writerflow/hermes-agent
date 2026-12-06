import json
import os
from pathlib import Path


def test_host_home_absent():
    facts = json.loads((Path(__file__).parent / "facts.json").read_text())
    assert not os.path.exists(facts["host_home"]), facts["host_home"]
    assert os.environ.get("HOME") != facts["host_home"]
