"""Seed test-install profiles from an allowlist of non-secret live settings.

Reads only `config.yaml` files: the live root's and each `profiles/<name>/config.yaml`.
It never opens `.env`, `auth.json` or anything else. A value that looks like a secret
is rejected even when its key is allowlisted. The allowlist is a starting list; keys
missing from a live file are simply absent.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ALLOWLIST = (
    'gateway.multiplex_profiles',
    'agent.max_turns',
    'agent.reasoning_effort',
    'agent.disabled_toolsets',
    'terminal.backend',
    'terminal.timeout',
    'kanban.dispatch_in_gateway',
    'kanban.max_parallel',
    'memory.provider',
    'toolsets',
)
SKIP_DIRS = re.compile(r'(backup|\.bak|-old$)', re.I)
SECRET_KEY = re.compile(r'(key|token|secret|passw|auth|credential|bearer|cookie)', re.I)
SECRET_VALUE = re.compile(r'^(sk-|xox[abprs]-|ghp_|gho_|ghs_|github_pat_|AKIA|Bearer\s|eyJ)')
LONG_TOKEN = re.compile(r'^[A-Za-z0-9_\-+/=.]{32,}$')


def looks_secret(value) -> bool:
    if isinstance(value, (list, tuple)):
        return any(looks_secret(v) for v in value)
    if isinstance(value, dict):
        return any(looks_secret(v) for v in value.values())
    if not isinstance(value, str):
        return False
    return bool(SECRET_VALUE.match(value) or LONG_TOKEN.match(value))


def _flatten(d, prefix=''):
    for k, v in (d or {}).items():
        key = f'{prefix}{k}'
        if isinstance(v, dict) and v:
            yield from _flatten(v, key + '.')
        else:
            yield key, v


def _get(d, dotted):
    cur = d
    for part in dotted.split('.'):
        if not isinstance(cur, dict) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def _set(d, dotted, value):
    parts = dotted.split('.')
    for part in parts[:-1]:
        d = d.setdefault(part, {})
    d[parts[-1]] = value


@dataclass
class Seeded:
    configs: dict = field(default_factory=dict)
    left_out: dict = field(default_factory=dict)
    rejected: dict = field(default_factory=dict)
    skipped: list = field(default_factory=list)


def _read_config(path: Path) -> dict:
    with open(path, encoding='utf-8') as fh:
        return yaml.safe_load(fh) or {}


def _seed_one(raw, allowlist):
    out, rejected = {}, []
    for key in allowlist:
        present, value = _get(raw, key)
        if not present:
            continue
        if any(SECRET_KEY.search(part) for part in key.split('.')) or looks_secret(value):
            rejected.append(key)
            continue
        _set(out, key, value)
    kept = {k for k, _ in _flatten(out)}
    left = sorted(k for k, _ in _flatten(raw) if k not in kept and not any(k.startswith(a + '.') or k == a
                                                                          for a in allowlist if a in kept))
    return out, left, rejected


def seed(live_root, allowlist=ALLOWLIST) -> Seeded:
    live_root = Path(live_root)
    res = Seeded()
    sources = [('root', live_root / 'config.yaml')]
    pdir = live_root / 'profiles'
    if pdir.is_dir():
        for d in sorted(pdir.iterdir()):
            if not d.is_dir():
                continue
            if SKIP_DIRS.search(d.name) or not (d / 'config.yaml').is_file():
                res.skipped.append(d.name)
                continue
            sources.append((d.name, d / 'config.yaml'))
    for name, path in sources:
        if not path.is_file():
            continue
        out, left, rejected = _seed_one(_read_config(path), allowlist)
        res.configs[name], res.left_out[name], res.rejected[name] = out, left, rejected
    return res


def _merge(base, overlay):
    out = dict(base)
    for k, v in overlay.items():
        out[k] = _merge(out.get(k, {}), v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def write(seeded: Seeded, data_root, overlay=None):
    """Write seeded configs under the test install's data root (the run folder's data mount)."""
    data_root = Path(data_root)
    for name, cfg in seeded.configs.items():
        target = data_root / 'config.yaml' if name == 'root' else data_root / 'profiles' / name / 'config.yaml'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(yaml.safe_dump(_merge(cfg, overlay or {}), sort_keys=True), encoding='utf-8')
