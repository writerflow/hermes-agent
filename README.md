# patch-tools

This branch holds the tools that build Writerflow's patched Hermes branch: the pinned upstream
NousResearch/hermes-agent release plus a short list of upstream PRs we carry until they merge.
It shares no history with the fork's `main`. Linear: WRI-2709 (project P-WRI-220).

What is here:

| Path | What it is |
|---|---|
| `patches.yaml` | The list: the pin, Seth's pin decision, and the PRs to carry, in apply order |
| `scripts/build_patch_branch.py` | The builder: `build` and `verify` |
| `patch_builder/` | The builder's code |
| `docker/pin-test.Dockerfile`, `scripts/build_pin_test_image.sh` | The per-PR test image, built from the pin alone |
| `scripts/pr_patch_equivalence.py` | Content check of a PR at a ref (moved here from fork `main`; used as information for merged PRs) |
| `tests/` | The builder's tests (`tests/docker/` needs Docker and the pin test image) |

The builder does not push, does not open upstream PRs, and refuses to write under `~/.hermes`.

## Setup

1. Make a standalone clone. Do not use `git worktree add` from another folder: some
   `~/code/hermes-agent-*` folders are worktrees of the live install's git directory, and a
   fetch there writes into the live install.

   ```text
   git clone https://github.com/writerflow/hermes-agent.git ~/code/hermes-agent-patch-tools
   cd ~/code/hermes-agent-patch-tools
   git rev-parse --git-common-dir      # must print .git (inside this clone)
   git switch patch-tools
   git remote add upstream https://github.com/NousResearch/hermes-agent.git
   ```

2. Make the tool environment (Python 3.11; `.venv` is git-ignored):

   ```text
   uv venv --python 3.11 .venv
   uv pip install --python .venv/bin/python -r requirements-dev.txt
   ```

3. Build the pin test image once per pin. Check the disk first: stop if `/var/lib/docker` is at
   or above 83 %.

   ```text
   df --output=pcent /var/lib/docker
   git fetch upstream refs/tags/v0.23.6:refs/tags/v0.23.6
   scripts/build_pin_test_image.sh . a6d60eda2aa6d0bf59189a79647ca8e35600a141
   ```

   The image is `hermes-pin-test:<pin-commit>`. It is the pin's own `runtime_base` stage plus
   the pin's `dev` and `test` dependency groups in `/opt/pin-venv`. Network is used while the
   image is built, before any PR code exists. The pin's source is bind-mounted for that one
   build step, so it is in no image layer.

4. Run the tests: `.venv/bin/python -m pytest -q -m "not docker" tests`, and with the image
   present `.venv/bin/python -m pytest -q -m docker tests/docker`.

## Building

```text
.venv/bin/python scripts/build_patch_branch.py build --list patches.yaml \
  --destination refs/heads/patched/v0.23.6 --report-root ~/.cache/hermes-patch-builds
```

Run it from the clone. Options: `--report-root` (default `~/.cache/hermes-patch-builds`),
`--test-timeout` seconds per PR (default 1800), and `--live-install` / `--live-root`, the
paths the builder refuses to write under. Their defaults are `<home>/.hermes/hermes-agent` and
`<home>/.hermes`, with home read from the password database, not `$HOME`. The check compares
device and inode numbers of the clone's folders, the report root and each of their parent
folders with the live paths, so a bind-mount alias of `~/.hermes` and a worktree that shares
the live git directory are refused as well. It runs before the lock and before any file is
written.

What a build does, in order: takes the lock `<git common dir>/patch-build.lock`; checks the
list and Seth's pin record; fetches the pin tag and checks it peels to `pin.commit` locally and
on upstream; writes `initial.json`; then for each PR reads its state from GitHub (`gh api`,
read only), decides carry, skip or stop, cherry-picks with `-x` plus a `Patch-Source:` trailer,
and runs the PR's tests in the pin image. It then writes the candidate ref
`refs/patch-build/<run-id>`, runs every carried PR's tests on the final tree, re-reads every
PR, records `about-to-update.json`, moves the destination with a compare-and-swap, reads it
back, and writes `report.json` and `report.md`.

A PR's tests are the `tests/**/test_*.py` files it adds or modifies, plus `extra_tests`. Other
changed files under `tests/` are listed, not run. A PR that changes `pyproject.toml`,
`setup.py`, `uv.lock`, `pm/lock.json` or `pm/uv.lock` is reported `dependency-change` and its
tests are not run in the pin image.

Exit codes (schema 1):

| Exit | Meaning |
|---|---|
| 0 | Succeeded: the destination moved. Status `succeeded-unreviewed-heads` means a carried head differs from its `reviewed_head`; do not use that build until a delta review updates the list |
| 1 | Stopped: the destination did not move by this run; the report names the PR and the category (for example `conflict`, `lookup-failed`, `destination-moved`, `update-failed`) |
| 2 | Tests failed: the candidate ref exists, the destination did not move |
| 3 | Error: bad list or arguments, a write root under a live path (`live-path`), or an unexpected internal error (`internal-error`, with the report still written). A GitHub lookup failure during `build` is a stop (exit 1, `lookup-failed`); for `verify` it is exit 3 |
| 4 | This run succeeded, but it found a stale lock and the prior run's outcome was not "not updated": read `prior_run` in the report before using the branch |
| 5 | Busy: another live run holds the lock |

Reports live in `<report-root>/<run-id>/`: `initial.json`, `about-to-update.json` (only when
an update was attempted), `report.json`, `report.md`, `logs/pr-<N>.log`, `final-tests.log`.

## Verifying

```text
.venv/bin/python scripts/build_patch_branch.py verify --list patches.yaml --ref refs/heads/patched/v0.23.6
```

`verify` walks the commits above the pin. Each must have one parent and exactly one
`Patch-Source:` trailer naming a PR on the list, with a source kind that matches the entry.
The source commit must still be in the PR's current commit list (open), in `last_head`'s
history (kept closed), or on the adjusted branch (pin adjusted). It then cherry-picks the
source onto the commit's parent in a temporary worktree and requires the same tree. Exit 0
pass, 1 refused (the commit is named), 3 usage or lookup error. A PR that moved after the build
fails with "source not in current PR"; rebuild.

## patches.yaml

```text
schema: 1
upstream: NousResearch/hermes-agent
pin: {tag: v0.23.6, commit: <40 hex>, decided_by: Seth, decided_on: 2026-12-05, reference: "<where Seth decided>"}
prs:
  - number: 12345              # upstream PR, in apply order
    reviewed_head: <40 hex>    # the head that passed our internal exact-head review
    extra_tests: [tests/foo/test_bar.py]   # optional; relative, under tests/, no '..' or leading '-'
    test_image: pin            # optional; pin (default) or cumulative (see Limits)
    note: "why we carry it"    # optional
    pin_adjusted:              # optional: our version of the PR rebased onto the pin
      branch: pin-adjusted/v0.23.6/pr-12345   # on the fork; must start exactly at the pin
      head: <40 hex>
      based_on_head: <40 hex>  # the PR head it was adjusted from; a moved PR head stops the build
      reason: "conflicts with the pin"
      review: "<reviewer and verdict reference>"
    kept_closed:               # optional: Seth keeps carrying a PR closed without merge
      decided_by: Seth
      date: 2026-12-05
      reference: "<where Seth decided>"
      last_head: <40 hex>      # must equal the PR's head on GitHub
```

Unknown keys, duplicate PR numbers and short commit IDs are refused with the field named. An
empty `prs: []` builds the pin itself. Per PR the builder decides: merged and contained in the
pin, skip; merged but not in the pin, stop (raise the pin, or drop the entry); closed without a
`kept_closed` record, stop; open, carry its commits at the head (or its `pin_adjusted` branch).

## Raising the pin

The pin is Seth's decision. Record it first; the builder refuses a list whose `pin` lacks
`decided_by: Seth` or a `reference`. Then make one list PR that changes `tag`, `commit` and
the decision record together, and rebuild from it.

```sh
# 1. Fetch the new tag and read the commit it peels to.
git fetch upstream refs/tags/<new-tag>:refs/tags/<new-tag>
git rev-parse '<new-tag>^{commit}'
```

2. Edit `pin` in `patches.yaml`, all fields together, in one list PR. The list PR's reviewer
   checks that `reference` names Seth's decision.

```yaml
pin:
  tag: <new-tag>
  commit: <the commit printed above>
  decided_by: Seth
  decided_on: <date of Seth's decision>
  reference: "<where Seth decided, for example a card and comment>"
```

```sh
# 3. Build the pin image for the new commit (see Setup), then rebuild and read the report.
.venv/bin/python scripts/build_patch_branch.py build --list patches.yaml --destination refs/heads/patched/<new-tag> --report-root ~/.cache/hermes-patch-builds
# 4. Verify the built branch.
.venv/bin/python scripts/build_patch_branch.py verify --list patches.yaml --ref refs/heads/patched/<new-tag>
```

Read the report: carried PRs that now conflict need a pin-adjusted version with its own
review; PRs the new pin contains are skipped and can leave the list in a later list PR.
Switching the live install to the new branch is a separate Seth decision.

## Publishing a built branch

`build` does not push. Publishing is a separate, explicit step that pushes the destination to
the fork as `patched/<tag>`, with a lease against the last published head:

```text
git push --force-with-lease=refs/heads/patched/<tag>:<last published head> origin <destination>:refs/heads/patched/<tag>
```

If the lease fails, someone else published and git pushes nothing. Read the fork's branch and
the reports before retrying.

## Cleanup

The builder does not prune. Keep the newest 20 candidate refs and report folders:

```text
git for-each-ref --sort=-refname --format='%(refname)' refs/patch-build/ | tail -n +21 | xargs -r -n1 git update-ref -d
ls -1d ~/.cache/hermes-patch-builds/*/ | sort | head -n -20 | xargs -r rm -rf
```

## Limits

- The per-PR container runs with `--network none`, `--cap-drop ALL`, `no-new-privileges`, the
  invoking non-root user, a throwaway home on tmpfs and one bind mount (the export at `/work`,
  with no `.git`). The Docker probes in `tests/docker` show this on the host and CI runner
  that run them; they do not show safety against a kernel escape.
- `test_image: cumulative` is not built yet. Such an entry ends the build as tests-failed with
  `cumulative-image-not-built`, or `cumulative-image-unreviewed` when the carried head is not
  the reviewed head (no image may be built from an unreviewed head). When a real list entry
  first needs it, ask Adrian for a Linear follow-up.
- The builder's tests use fixture repositories and a fake GitHub. The first real build checks
  the assumption that a merged PR's `merge_commit_sha` is on upstream's main, and the first
  kept-closed PR checks that `pull/<N>/head` stays fetchable after closing.
