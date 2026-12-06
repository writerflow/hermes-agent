"""`build`: the run state machine of TRD "State and lifecycle model"."""
from __future__ import annotations

import dataclasses
import json
import os
import datetime as dt
import secrets
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from . import gitops, guard, lock as lockmod
from .decide import decide
from .executor import DockerExecutor
from .listfile import ListError, load_list
from .provider import LookupFailed
from .report import Report, create_run_dir, write_json

TOOL_ROOT = Path(__file__).resolve().parents[1]

EXIT_SUCCEEDED, EXIT_STOPPED, EXIT_TESTS_FAILED, EXIT_USAGE, EXIT_UNKNOWN, EXIT_BUSY = 0, 1, 2, 3, 4, 5


@dataclass
class BuildArgs:
    list_path: Path
    destination: str
    report_root: Path
    live_install: Path
    live_root: Path
    test_timeout: int = 1800
    cwd: Path = Path(".")


class Stop(Exception):
    def __init__(self, category: str, message: str, *, exit_code=EXIT_STOPPED, status="stopped"):
        super().__init__(message)
        self.category = category
        self.message = message
        self.exit_code = exit_code
        self.status = status


def usage(category: str, message: str) -> Stop:
    return Stop(category, message, exit_code=EXIT_USAGE, status="error")


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_run_id() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(4)


def tool_revision() -> str:
    proc = gitops.run(TOOL_ROOT, "rev-parse", "HEAD", check=False)
    return proc.stdout.strip() if proc.returncode == 0 else "unknown"


class Git:
    """The git operations decide() needs, bound to the clone."""

    def __init__(self, cwd: Path):
        self.cwd = cwd

    def is_ancestor(self, ancestor: str, descendant: str) -> bool | None:
        return gitops.is_ancestor(self.cwd, ancestor, descendant)

    def ensure_commit(self, sha: str) -> bool:
        """True when the commit object is local, fetching it from upstream by ID if needed."""
        if gitops.has_commit(self.cwd, sha):
            return True
        try:
            gitops.fetch(self.cwd, "upstream", sha)
        except gitops.GitError:
            return False
        return gitops.has_commit(self.cwd, sha)


class Run:
    def __init__(self, args: BuildArgs, provider, executor, paths: dict, run_id: str, run_dir: Path):
        self.args = args
        self.provider = provider
        self.executor = executor
        self.cwd = Path(paths["toplevel"])
        self.common_dir = Path(paths["common_dir"])
        self.run_id = run_id
        self.run_dir = run_dir
        self.worktree = run_dir / "worktree"
        self.worktree_added = False
        self.exports: list[Path] = []
        self.src_refs: list[str] = []
        self.first_reads: dict[int, object] = {}
        self.plist = None
        self.data = {
            "schema": 1,
            "run_id": run_id,
            "started": now(),
            "ended": None,
            "tool_revision": tool_revision(),
            "list_path": str(args.list_path),
            "list_sha256": None,
            "pin": None,
            "prior_run": None,
            "destination": {"ref": args.destination, "old": None, "new": None, "readback": None},
            "status": None,
            "exit_code": None,
            "category": None,
            "message": None,
            "prs": [],
            "not_reached": [],
            "final_tests": None,
            "candidate_ref": None,
            "tree": None,
        }
        self.report = Report(run_dir, self.data)

    # ------------------------------------------------------------ steps

    def load(self):
        try:
            self.plist = load_list(self.args.list_path)
        except ListError as exc:
            if exc.category == "pin-record":
                raise Stop("pin-record", f"pin record: {exc}") from exc
            raise usage("bad-list", f"list field {exc.field}: {exc.reason}") from exc
        except OSError as exc:
            raise usage("bad-list", f"cannot read the list: {exc}") from exc
        self.data["list_sha256"] = self.plist.sha256
        self.data["pin"] = dataclasses.asdict(self.plist.pin)
        if self.executor is None:
            self.executor = DockerExecutor(f"hermes-pin-test:{self.plist.pin.commit}")
        self.data["test_image"] = getattr(self.executor, "image", None)

    def check_destination(self):
        dest = self.args.destination
        if gitops.run(self.cwd, "check-ref-format", dest, check=False).returncode != 0 or not dest.startswith("refs/"):
            raise usage("bad-destination", f"destination {dest!r} is not a full ref name")
        if dest in gitops.checked_out_refs(self.cwd):
            raise Stop("destination-checked-out", f"destination {dest} is checked out in a worktree; "
                                                  "the builder does not move a checked-out branch")
        self.data["destination"]["old"] = gitops.ref_value(self.cwd, dest)

    def check_pin(self):
        pin = self.plist.pin
        try:
            gitops.fetch(self.cwd, "upstream", f"+refs/tags/{pin.tag}:refs/tags/{pin.tag}")
            remote = gitops.ls_remote_tag(self.cwd, "upstream", pin.tag)
        except gitops.GitError as exc:
            raise Stop("lookup-failed", f"fetching tag {pin.tag}: {exc}") from exc
        local = gitops.peel_tag(self.cwd, pin.tag)
        if local != pin.commit or remote != pin.commit:
            raise Stop("pin-mismatch",
                       f"tag {pin.tag} peels to {local} locally and {remote} on upstream; list pins {pin.commit}")

    def write_initial(self):
        try:
            self.report.write_initial()
        except OSError as exc:
            raise Stop("report-unwritable", f"cannot write the initial report: {exc}") from exc

    def apply_all(self):
        gitops.worktree_add_detached(self.cwd, self.worktree, self.plist.pin.commit)
        self.worktree_added = True
        entries = list(self.plist.prs)
        for i, entry in enumerate(entries):
            try:
                self.process(i, entry)
            except Stop as stop:
                rec = self.data["prs"][-1] if self.data["prs"] else None
                if rec is not None and rec["number"] == entry.number:
                    rec["decision"] = "stopped"
                    rec["category"] = rec["category"] or stop.category
                self.data["not_reached"] = [e.number for e in entries[i + 1:]]
                raise

    def process(self, index: int, entry):
        rec = {
            "number": entry.number, "state": None, "decision": None, "source_kind": None,
            "source_head": None, "reviewed_head": entry.reviewed_head, "unreviewed_head": False,
            "applied_commits": [], "test_paths": [], "non_test_files": [], "test_exit": None,
            "timed_out": False, "duration_s": None, "category": None, "log": None, "evidence": {},
        }
        self.data["prs"].append(rec)
        n = entry.number
        try:
            meta = self.provider.read(n)
        except LookupFailed as exc:
            rec["decision"] = "stopped"
            rec["category"] = "lookup-failed"
            raise Stop("lookup-failed", f"PR {n}: lookup failed: {exc}") from exc
        self.first_reads[n] = meta
        if meta is not None:
            rec["state"] = "merged" if meta.merged else meta.state
        d = decide(meta, entry, self.plist.pin, Git(self.cwd))
        rec["evidence"] = dict(d.evidence)
        if d.kind == "skip":
            rec["decision"] = "skipped-contained"
            if d.reason:
                rec["evidence"]["note"] = d.reason
            return
        if d.kind == "stop":
            rec["decision"] = "stopped"
            rec["category"] = d.category
            if d.category == "merged-not-in-pin":
                rec["equivalence"] = self.equivalence(n, d.evidence["merge_commit"])
            raise Stop(d.category, d.reason)
        src = d.source
        rec["decision"] = "carried"
        rec["source_kind"] = src.kind
        rec["source_head"] = src.head
        rec["unreviewed_head"] = src.head != entry.reviewed_head
        commits = self.select_commits(n, meta, src)
        before = gitops.out(self.worktree, "rev-parse", "HEAD")
        for sha in commits:
            proc = gitops.cherry_pick_x(self.worktree, sha)
            if proc.returncode != 0:
                self.conflict(rec, n, sha, proc)
            new = gitops.add_trailer(self.worktree, f"Patch-Source: {src.kind} {n} {src.head}")
            rec["applied_commits"].append({"source": sha, "new": new})
        after = gitops.out(self.worktree, "rev-parse", "HEAD")
        self.select_and_run_tests(index, entry, rec, before, after)

    def select_and_run_tests(self, index, entry, rec, before, after):
        n = entry.number
        added = gitops.changed_files(self.cwd, before, after, "AM")
        tests = [p for p in added if is_test_file(p)]
        rec["non_test_files"] = [p for p in added if p.startswith("tests/") and not is_test_file(p)]
        rec["test_paths"] = tests + [p for p in entry.extra_tests if p not in tests]
        if entry.test_image == "cumulative":
            # S1 does not build the cumulative image; on an unreviewed head it may not be built at all.
            rec["category"] = "cumulative-image-unreviewed" if rec["unreviewed_head"] else "cumulative-image-not-built"
            return
        deps = [p for p in gitops.changed_files(self.cwd, before, after) if p in DEPENDENCY_FILES]
        if deps:
            rec["dependency_files"] = deps
            rec["category"] = "dependency-change"
            return
        if not rec["test_paths"]:
            rec["category"] = "no-tests"
            return
        log_name = f"logs/pr-{n}.log"
        result, duration = self.run_tests(rec["test_paths"], after, f"export-{index + 1}", log_name,
                                          f"patch-build-{self.run_id}-{index + 1}")
        self.record_result(rec, result, duration, log_name)

    def fetch_source(self, n: int, src) -> str:
        local_ref = f"refs/patch-build-src/{self.run_id}/pr-{n}"
        self.src_refs.append(local_ref)
        try:
            gitops.fetch(self.cwd, src.remote, f"+{src.refspec}:{local_ref}")
        except gitops.GitError as exc:
            raise Stop("lookup-failed", f"PR {n}: fetching {src.refspec} from {src.remote} failed: {exc}") from exc
        return gitops.ref_value(self.cwd, local_ref)

    def select_commits(self, n: int, meta, src) -> list[str]:
        """The PR's commits in order: complete, linear, ending at the head, matching the fetched head."""
        fetched = self.fetch_source(n, src)
        if src.kind == "pin-adjusted":
            return self.adjusted_commits(n, src, fetched)
        commits = list(meta.commits)
        if not commits or len(commits) != meta.commits_count:
            raise Stop("commit-list", f"PR {n}: commit list has {len(commits)} of {meta.commits_count} commits")
        for i, c in enumerate(commits):
            if len(c.parents) != 1:
                raise Stop("commit-list", f"PR {n}: commit {c.sha} has {len(c.parents)} parents; "
                                          "a carried PR must be linear")
            if i and c.parents[0] != commits[i - 1].sha:
                raise Stop("commit-list", f"PR {n}: commit {c.sha} does not follow {commits[i - 1].sha}")
        if commits[-1].sha != src.head:
            raise Stop("commit-list", f"PR {n}: the commit list ends at {commits[-1].sha}, not the head {src.head}")
        if fetched != src.head:
            raise Stop("commit-list", f"PR {n}: fetched {src.refspec} is {fetched}, not the head {src.head}")
        local = gitops.out(self.cwd, "rev-list", "--first-parent", f"-n{len(commits)}", fetched).split()
        if list(reversed(local)) != [c.sha for c in commits]:
            raise Stop("commit-list", f"PR {n}: the fetched history does not match the API commit list")
        return [c.sha for c in commits]

    def adjusted_commits(self, n: int, src, fetched: str) -> list[str]:
        """A pin-adjusted branch must start exactly at the pin and be linear."""
        if fetched != src.head:
            raise Stop("commit-list", f"PR {n}: adjusted branch {src.refspec} is {fetched}, "
                                      f"not the recorded head {src.head}")
        pin = self.plist.pin.commit
        chain = gitops.first_parent_chain(self.cwd, fetched, pin)
        if not chain:
            raise Stop("adjusted-not-at-pin", f"PR {n}: adjusted branch {src.refspec} does not start at the pin {pin}")
        previous = pin
        for sha in chain:
            if gitops.parents(self.cwd, sha) != [previous]:
                raise Stop("adjusted-not-at-pin", f"PR {n}: adjusted branch commit {sha} is not a single-parent "
                                                  f"child of {previous}")
            previous = sha
        return chain

    def conflict(self, rec, n: int, sha: str, proc):
        paths = gitops.unmerged_paths(self.worktree)
        log_name = f"logs/pr-{n}.log"
        (self.run_dir / log_name).write_text(
            f"cherry-pick -x {sha} exited {proc.returncode}\n{proc.stdout}{proc.stderr}", encoding="utf-8")
        gitops.cherry_pick_abort(self.worktree)
        rec["log"] = log_name
        if not paths:
            rec["category"] = "cherry-pick-failed"
            raise Stop("cherry-pick-failed", f"PR {n}: cherry-pick of {sha} failed without conflicting paths")
        with_ = self.last_toucher(paths, exclude=n) or "pin"
        rec.update(category="conflict", conflict_paths=paths, conflict_with=with_)
        raise Stop("conflict", f"PR {n} conflicts with {with_} on {', '.join(paths)}")

    def last_toucher(self, paths, exclude: int) -> str | None:
        for prior in reversed(self.data["prs"]):
            if prior["number"] == exclude:
                continue
            for applied in reversed(prior["applied_commits"]):
                touched = gitops.out(self.cwd, "diff-tree", "--no-commit-id", "--name-only", "-r",
                                     "--no-renames", applied["new"]).splitlines()
                if set(touched) & set(paths):
                    return f"PR {prior['number']}"
        return None

    def equivalence(self, number: int, merge_commit: str) -> dict:
        """Information only: the content check of a merged PR's diff against the pin, from a local diff."""
        result = {"ran": False, "argv": None, "exit": None, "output": None}
        proc = gitops.run(self.cwd, "diff", f"{merge_commit}^1", merge_commit, check=False)
        if proc.returncode != 0:
            result["output"] = "not run: the merge commit's diff is not available locally"
            return result
        diff_file = self.run_dir / f"pr-{number}-merged.diff"
        diff_file.write_text(proc.stdout, encoding="utf-8")
        argv = [sys.executable, str(TOOL_ROOT / "scripts" / "pr_patch_equivalence.py"), str(number),
                self.plist.pin.commit, "--source-repo", "NousResearch/hermes-agent", "--diff-file", str(diff_file)]
        try:
            run = subprocess.run(argv, cwd=self.cwd, capture_output=True, text=True, timeout=300)
        except subprocess.TimeoutExpired:
            result.update(ran=True, argv=argv[1:], output="timed out after 300 s")
            return result
        result.update(ran=True, argv=argv[1:], exit=run.returncode,
                      output=(run.stdout + run.stderr)[-4000:])
        return result

    def run_tests(self, paths, rev, export_name, log_name, container_name):
        export = self.run_dir / export_name
        self.exports.append(export)
        gitops.export_tree(self.cwd, rev, export)
        t0 = time.monotonic()
        try:
            result = self.executor.run(export, paths, self.args.test_timeout,
                                       log_path=self.run_dir / log_name, name=container_name)
        finally:
            shutil.rmtree(export, ignore_errors=True)
        return result, round(time.monotonic() - t0, 3)

    def record_result(self, rec, result, duration, log_name):
        rec["duration_s"] = duration
        rec["test_exit"] = result.exit
        rec["timed_out"] = result.timed_out
        rec["category"] = None if result.category == "pass" else result.category
        rec["log"] = log_name

    def final_tests(self, head):
        paths = []
        for rec in self.data["prs"]:
            for p in rec["test_paths"]:
                if p not in paths:
                    paths.append(p)
        ft = {"test_paths": paths, "exit": None, "timed_out": False, "category": "none", "log": None}
        self.data["final_tests"] = ft
        if not paths:
            return
        result, _ = self.run_tests(paths, head, "export-final", "final-tests.log",
                                   f"patch-build-{self.run_id}-final")
        ft.update(exit=result.exit, timed_out=result.timed_out, category=result.category, log="final-tests.log")

    def recheck(self):
        """Re-read every PR; a changed state or head stops the run."""
        for number, first in self.first_reads.items():
            try:
                again = self.provider.read(number)
            except LookupFailed as exc:
                raise Stop("lookup-failed", f"PR {number}: re-read failed: {exc}") from exc
            before = _identity(first)
            after = _identity(again)
            if before != after:
                raise Stop("head-drift", f"PR {number} changed during the run: state/head was {before}, "
                                         f"now {after}; rerun")

    def update_destination(self, new: str):
        dest = self.data["destination"]
        try:
            self.report.write_about_to_update(dest["old"], new)
        except OSError as exc:
            raise Stop("report-unwritable", f"cannot record the update before making it: {exc}") from exc
        ok, readback, stderr = gitops.update_ref_cas(self.cwd, self.args.destination, new, dest["old"])
        dest["readback"] = readback
        if readback == new and ok:
            dest["new"] = new
            return
        if readback == dest["old"]:
            raise Stop("update-failed", f"git update-ref of {self.args.destination} failed and the "
                                        f"destination still holds {readback}: {stderr}")
        raise Stop("destination-moved",
                   f"destination {self.args.destination} holds {readback}, not old {dest['old']} "
                   f"or new {new}; not updated by this run")

    def build(self) -> tuple[str, int]:
        self.load()
        self.check_destination()
        self.check_pin()
        self.write_initial()
        self.apply_all()
        head = gitops.out(self.worktree, "rev-parse", "HEAD")
        cand = f"refs/patch-build/{self.run_id}"
        gitops.run(self.cwd, "update-ref", cand, head)
        self.data["candidate_ref"] = cand
        self.data["tree"] = gitops.tree_of(self.cwd, head)
        carried = [r for r in self.data["prs"] if r["decision"] == "carried"]
        not_pass = [r["number"] for r in carried if r["category"] is not None]
        if not_pass:
            self.data["final_tests"] = {"test_paths": [], "exit": None, "timed_out": False,
                                        "category": "not-run", "log": None}
        else:
            self.final_tests(head)
        self.recheck()
        if not_pass:
            raise Stop("tests-failed", f"PR tests did not pass for PR {', '.join(map(str, not_pass))}; "
                                       "the destination does not move", exit_code=EXIT_TESTS_FAILED,
                       status="tests-failed")
        if self.data["final_tests"]["category"] not in ("pass", "none"):
            raise Stop("tests-failed", "the final run of all carried PRs' tests did not pass",
                       exit_code=EXIT_TESTS_FAILED, status="tests-failed")
        self.update_destination(head)
        if any(r["unreviewed_head"] for r in carried):
            return "succeeded-unreviewed-heads", EXIT_SUCCEEDED
        return "succeeded", EXIT_SUCCEEDED

    # ------------------------------------------------------------ cleanup

    def cleanup(self):
        if self.worktree_added:
            gitops.cherry_pick_abort(self.worktree)
            gitops.worktree_remove(self.cwd, self.worktree)
        shutil.rmtree(self.worktree, ignore_errors=True)
        for e in self.exports:
            shutil.rmtree(e, ignore_errors=True)
        for ref in self.src_refs:
            gitops.run(self.cwd, "update-ref", "-d", ref, check=False)

    def finish(self, status: str, code: int, category=None, message=None):
        self.data.update(status=status, exit_code=code, category=category, message=message, ended=now())
        try:
            self.report.write_final()
        except OSError as exc:
            print(f"patch-build: could not write the final report: {exc}", file=sys.stderr)
        print(f"patch-build {self.run_id}: {status} (exit {code})"
              + (f" {category}: {message}" if category else "") + f" report={self.run_dir}")
        return code


DEPENDENCY_FILES = {"pyproject.toml", "setup.py", "uv.lock", "pm/lock.json", "pm/uv.lock"}


def _identity(meta):
    if meta is None:
        return None
    return (meta.state, meta.merged, meta.head_sha)


def is_test_file(path: str) -> bool:
    parts = path.split("/")
    return parts[0] == "tests" and parts[-1].startswith("test_") and parts[-1].endswith(".py")


def reconcile(report_root: Path, prior: dict, cwd: Path, destination: str) -> dict:
    """The prior run's outcome (TRD "Unknown outcome after a crash"). Never resets anything."""
    prior_id = prior.get("run_id")
    rec = {"run_id": prior_id, "pid": prior.get("pid"), "ref": destination, "old": None, "new": None,
           "current": None, "outcome": None}
    initial = None
    if isinstance(prior_id, str) and prior_id and "/" not in prior_id and prior_id not in (".", ".."):
        try:
            initial = json.loads((report_root / prior_id / "initial.json").read_text())
        except (OSError, ValueError):
            initial = None
    if initial is None:
        rec["current"] = gitops.ref_value(cwd, destination)
        rec["outcome"] = "unknown-no-initial-report"
        return rec
    ref = (initial.get("destination") or {}).get("ref") or destination
    rec["ref"] = ref
    rec["old"] = (initial.get("destination") or {}).get("old")
    try:
        about = json.loads((report_root / prior_id / "about-to-update.json").read_text())
        rec["new"] = about.get("new")
    except (OSError, ValueError):
        pass
    current = gitops.ref_value(cwd, ref)
    rec["current"] = current
    if current == rec["old"]:
        rec["outcome"] = "not-updated"
    elif rec["new"] is not None and current == rec["new"]:
        rec["outcome"] = "updated-report-missing"
    else:
        rec["outcome"] = "moved-by-someone-else"
    return rec


def run_build(args: BuildArgs, provider, executor) -> int:
    try:
        paths = gitops.rev_parse_paths(args.cwd)
    except gitops.GitError as exc:
        print(f"patch-build: not inside a git clone: {exc}", file=sys.stderr)
        return EXIT_USAGE
    # Every later write uses the resolved report root, the same path the guard checks.
    report_root = Path(os.path.realpath(args.report_root))
    args.report_root = report_root
    candidates = [Path(paths["toplevel"]), Path(paths["git_dir"]), Path(paths["common_dir"]),
                  report_root, report_root / "run" / "worktree"]
    hit, guard_record = guard.run_guard(candidates, args.live_install, args.live_root)
    if hit is not None:
        print(f"patch-build: exit {EXIT_USAGE} {hit.message()}")
        return EXIT_USAGE
    report_root.mkdir(parents=True, exist_ok=True)
    run_id = new_run_id()
    run_dir = create_run_dir(report_root, run_id)
    run = Run(args, provider, executor, paths, run_id, run_dir)
    run.data["guard"] = guard_record
    lk = lockmod.acquire(run.common_dir, run_id)
    if isinstance(lk, lockmod.Stale):
        prior = reconcile(report_root, lk.prior, run.cwd, args.destination)
        run.data["prior_run"] = prior
        try:
            write_json(run_dir / "prior-outcome.json", prior)
        except OSError as exc:
            return run.finish("error", EXIT_USAGE, "report-unwritable",
                              f"cannot record the prior run outcome, so the stale lock stays: {exc}")
        lk, renamed = lockmod.break_stale(run.common_dir, run_id, lk.prior)
        if renamed is not None:
            try:
                shutil.move(str(renamed), str(run_dir / "stale-lock.json"))
            except OSError:
                pass
    if isinstance(lk, lockmod.Busy):
        return run.finish("busy", EXIT_BUSY, "busy", f"lock held by run {lk.holder.get('run_id')}")
    try:
        try:
            status, code = run.build()
            prior = run.data.get("prior_run")
            if prior and prior["outcome"] != "not-updated":
                code = EXIT_UNKNOWN  # decision 1: make the operator read the prior outcome
            return run.finish(status, code)
        except Stop as stop:
            return run.finish(stop.status, stop.exit_code, stop.category, stop.message)
        except Exception as exc:  # noqa: BLE001 - any other failure still gets a report
            return run.finish("error", EXIT_USAGE, "internal-error",
                              f"unexpected {type(exc).__name__}: {exc}; check the destination "
                              "readback in this report before rerunning")
        finally:
            run.cleanup()
    finally:
        lockmod.release(lk)
