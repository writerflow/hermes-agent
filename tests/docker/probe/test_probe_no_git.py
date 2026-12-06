from pathlib import Path


def test_export_has_no_git_dir():
    root = Path(__file__).resolve().parents[2]
    assert str(root) == "/work"
    assert not (root / ".git").exists()
