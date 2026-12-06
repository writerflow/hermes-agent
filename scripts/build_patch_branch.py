#!/usr/bin/env python3
"""Entry point: python scripts/build_patch_branch.py build|verify ... (see README.md)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from patch_builder.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
