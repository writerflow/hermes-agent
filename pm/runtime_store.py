"""Locate the runtime store and its recorded interpreter without starting PM."""

from __future__ import annotations

import json
import os
from pathlib import Path


def _payload_manifest(root: Path) -> tuple[dict, Path] | None:
    """The manifest of the sealed payload whose tree is the resolved *root*, with the
    payload directory its entries resolve from, or ``None``.

    The manifest sits at the payload root: beside the tree, or on the tree itself when
    the tree IS the payload root (the Docker image's in-place ``repo: "."`` assembly).
    Every install asks, so a ``manifest.json`` that some other tool left beside a
    checkout, or one with a mistyped field, must read as "not a payload", never as an
    error. Readers then take each field with ``.get`` and treat an absent one as unset.
    """
    for path in (root.parent / "manifest.json", root / "manifest.json"):
        try:
            manifest = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(manifest, dict) or not isinstance(manifest.get("repo"), str):
            continue
        runtime = manifest.get("runtime", {})
        commands = runtime.get("commands", {}) if isinstance(runtime, dict) else None
        well_formed = (isinstance(commands, dict)
                       and isinstance(commands.get("hermes", ""), str)
                       and all(isinstance(manifest.get(key, ""), str) for key in ("venv", "store")))
        if well_formed and (path.parent / manifest["repo"]).resolve() == root:
            return manifest, path.parent
    return None


def _payload_path(payload_root: Path, relative: str, what: str) -> Path:
    """*relative* resolved from the payload root its manifest was read from; a manifest
    may not point outside it."""
    path = (payload_root / relative).resolve()
    if not path.is_relative_to(payload_root):
        raise RuntimeError(f"payload {what} escapes its root")
    return path


def store_root(project_root: Path, *, honor_runtime_override: bool = True) -> Path:
    """Resolve a payload-relative or stamped store before PM imports.

    ``HERMES_RUNTIME_DIR`` exists so a running process can point PM at a
    non-default runtime location. Publication paths must pass
    ``honor_runtime_override=False``: a persisted artifact (an installed
    launcher) has to bind the store of the tree it serves, never a runtime
    directory inherited through the environment.
    """
    if honor_runtime_override:
        override = os.environ.get("HERMES_RUNTIME_DIR")
        if override:
            return Path(override).resolve()
    root = Path(project_root).resolve()
    payload = _payload_manifest(root)
    if payload:
        store = payload[0].get("store")
        if store:
            return _payload_path(payload[1], store, "store")
    from pm.paths import install_stamp_path

    for directory in (root, *root.parents):
        stamp = install_stamp_path(directory)
        if stamp.is_file():
            try:
                data = json.loads(stamp.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                break
            value = data.get("runtimeDir") if isinstance(data, dict) else None
            if value:
                return Path(value).resolve()
            break
    else:
        from hermes_constants import get_default_hermes_root

        return get_default_hermes_root() / "tools"

    from pm.environments import _unstamped_store

    return _unstamped_store(root)


def recorded_store_python(runtime: Path, *, windows: bool) -> Path | None:
    rel = "python.exe" if windows else "bin/python3"

    facts = runtime / "facts.json"
    if facts.is_file():
        try:
            packages = json.loads(facts.read_text(encoding="utf-8-sig")).get(
                "packages", {}
            )
            entry = (packages.get("python") or {}).get("entry")
        except (OSError, ValueError):
            entry = None
        if entry:
            candidate = runtime / entry / rel
            if candidate.is_file():
                return candidate

    return None
