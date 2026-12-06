"""Read pin (v0.23.6) source files without touching any local clone.

From HTI_PIN_SOURCE_DIR (an exported tree) when set, else fetched with curl from GitHub at the
pinned commit, which content-addresses the files. curl, not urllib: urllib stalled on this
host's IPv6 route where curl falls back.
"""
import os
import subprocess
from pathlib import Path

PIN_COMMIT = 'a6d60eda2aa6d0bf59189a79647ca8e35600a141'
RAW = f'https://raw.githubusercontent.com/NousResearch/hermes-agent/{PIN_COMMIT}/'


def reader(cache: Path):
    local = os.environ.get('HTI_PIN_SOURCE_DIR')

    def path_of(rel):
        if local:
            return Path(local) / rel
        p = Path(cache) / rel
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(['curl', '-sfL', '--max-time', '60', '-o', str(p), RAW + rel], check=True)
        return p

    return path_of
