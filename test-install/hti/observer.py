"""Observation record under <root>/<run-id>/record/."""
from __future__ import annotations

import json
import os
from pathlib import Path


def record_dir(root, run_id) -> Path:
    return Path(root) / run_id / 'record'


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(obj, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    os.replace(tmp, path)


def append_jsonl(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'a', encoding='utf-8') as fh:
        fh.write(json.dumps(obj, sort_keys=True) + '\n')


def image_role(image_inspect: dict | None) -> str:
    labels = ((image_inspect or {}).get('Config') or {}).get('Labels') or {}
    return labels.get('hti.role') or 'unlabelled'


def write_meta(root, run_id, *, image_tag, image_inspect, extra=None) -> dict:
    meta = {
        'run_id': run_id,
        'image_tag': image_tag,
        'image_id': (image_inspect or {}).get('Id'),
        'role': image_role(image_inspect),
        **(extra or {}),
    }
    write_json(record_dir(root, run_id) / 'meta.json', meta)
    return meta


def read_meta(record: Path) -> dict:
    return json.loads((Path(record) / 'meta.json').read_text(encoding='utf-8'))
