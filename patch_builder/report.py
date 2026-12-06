"""Build report, schema 1. Every file is written to a temporary name and renamed into place."""
from __future__ import annotations

import json
import os
from pathlib import Path

SCHEMA = 1


def write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=False)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def write_text(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def create_run_dir(report_root: Path, run_id: str) -> Path:
    """Create <report-root>/<run-id>/; refuses an existing folder so no run overwrites another."""
    run_dir = Path(report_root) / run_id
    run_dir.mkdir()
    (run_dir / "logs").mkdir()
    return run_dir


class Report:
    def __init__(self, run_dir: Path, data: dict):
        self.run_dir = Path(run_dir)
        self.data = data

    def write_initial(self) -> None:
        initial = {
            "schema": SCHEMA,
            "run_id": self.data["run_id"],
            "started": self.data["started"],
            "list_sha256": self.data.get("list_sha256"),
            "destination": {"ref": self.data["destination"]["ref"], "old": self.data["destination"]["old"]},
            "pin": self.data.get("pin"),
        }
        write_json(self.run_dir / "initial.json", initial)

    def write_about_to_update(self, old: str | None, new: str) -> None:
        write_json(
            self.run_dir / "about-to-update.json",
            {"schema": SCHEMA, "run_id": self.data["run_id"], "ref": self.data["destination"]["ref"],
             "old": old, "new": new},
        )

    def write_final(self) -> None:
        write_json(self.run_dir / "report.json", self.data)
        write_text(self.run_dir / "report.md", render_markdown(self.data))


def render_markdown(d: dict) -> str:
    dest = d.get("destination") or {}
    lines = [
        f"# Patch build {d.get('run_id')}",
        "",
        f"- Status: **{d.get('status')}** (exit {d.get('exit_code')})"
        + (f", category `{d['category']}`" if d.get("category") else ""),
    ]
    if d.get("message"):
        lines.append(f"- Message: {d['message']}")
    pin = d.get("pin") or {}
    if pin:
        lines.append(f"- Pin: {pin.get('tag')} = {pin.get('commit')} (decided by {pin.get('decided_by')}, "
                     f"{pin.get('reference')})")
    lines += [
        f"- Destination: `{dest.get('ref')}` old {dest.get('old')}, new {dest.get('new')}, "
        f"readback {dest.get('readback')}",
        f"- Candidate ref: {d.get('candidate_ref')}",
        f"- Tree: {d.get('tree')}",
        f"- Started {d.get('started')}, ended {d.get('ended')}",
    ]
    if d.get("prior_run"):
        pr = d["prior_run"]
        lines.append(f"- Prior run: {pr.get('outcome')} (run {pr.get('run_id')}, old {pr.get('old')}, "
                     f"new {pr.get('new')}, current {pr.get('current')})")
    lines += ["", "| PR | Decision | Source | Tests | Exit | Category | Reviewed head |",
              "|---|---|---|---|---|---|---|"]
    for p in d.get("prs") or []:
        flag = "matches" if not p.get("unreviewed_head") else "NOT internally reviewed"
        lines.append(
            f"| {p.get('number')} | {p.get('decision')} | {p.get('source_kind') or ''} "
            f"{(p.get('source_head') or '')[:12]} | {', '.join(p.get('test_paths') or [])} | "
            f"{p.get('test_exit')} | {p.get('category') or ''} | {flag} |"
        )
    if d.get("not_reached"):
        lines.append("")
        lines.append("Not reached: " + ", ".join(str(n) for n in d["not_reached"]))
    ft = d.get("final_tests")
    if ft:
        lines.append("")
        lines.append(f"Final tests: {ft.get('category')} (exit {ft.get('exit')})")
    return "\n".join(lines) + "\n"
