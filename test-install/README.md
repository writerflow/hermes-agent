# test-install harness (`hti`)

`hti` starts a copy of the pinned Hermes release (v0.23.6) in Docker, away from the live install, drives it, injects owner outages and slow disk, records what happens and decides U1 and U2 from that record. It pauses itself when the live install suffers. Linear WRI-2750 delivers the harness; the deciding run and the switch report are WRI-2748.

## What it is not

- It does not install, switch or change anything in the live install (`~/.hermes`, `/mnt/ssd/hermes`, systemd units, boards, Hermes Office). It has no code path that writes Linear, cards or reports.
- It reads live state in four places, all read-only: the live-health guard, `hti baseline`, profile seeding (allowlisted keys from `config.yaml`; never `.env` or `auth.json`) and the board-copy check, which copies a live board only when called with `live_source_ok="WRI-2748"` (there is no CLI command for it yet).
- It does not use real models. The fake model server needs no key.

## Run root

Test data and disk load go to the run root, not the live SSD. The default is `/mnt/scratch/hermes-test-install` (on `sdd1`). Seth creates it once:

```bash
sudo install -d -o macpro -m 700 /mnt/scratch/hermes-test-install
```

The harness never creates the run root and refuses a root that is missing, not owned by you, under a live root, or on the same device as an existing live root. Bind mounts use `--mount type=bind`, which fails on a missing source instead of creating it. The fallback root `/home/macpro/hermes-test-install` (on `sdb2`) is used only when the coordinator says so.

Images and the `hti-builder` cache still live under `/var/lib/docker` on the live SSD (`sda1`), so they are budgeted there.

## Config (schema 1)

```toml
schema = 1
root = "/mnt/scratch/hermes-test-install"
live_roots = []                     # added to /home/macpro/.hermes and /mnt/ssd/hermes, which are always kept
gateway_log = "/home/macpro/.hermes/logs/gateway.log"   # read by the guard (this is the default)
memory_limit = "6g"
cpus = 4.0
require_io_weight = true            # stays true until Adrian records D-1
# io_weight_decision = "EC-14 DECISION by Adrian, D-1, <link>"   # needed when require_io_weight = false
thresholds_file = "thresholds.toml"  # written by hti baseline, under the run root
# stacks_image = "hti-pyspy@sha256:..."   # observer/Dockerfile, pinned by digest

[io_caps.run_root]       # caps on the run root's disk (bytes/s and IOPS)
rbps = 52428800
wbps = 20971520
riops = 400
wiops = 200
[io_caps.docker_root]    # backstop caps on the Docker root's disk
rbps = 104857600
wbps = 52428800
riops = 1000
wiops = 500

[budget_bytes]
images = 8589934592      # estimate until the first build is measured (image-sizes.json)
root = 53687091200
copies = 1073741824

[disk_limits.docker_root]   # 83/84 is the default and the ceiling while the Docker root shares a disk with a live root
start = 83
abort = 84
[disk_limits.run_root]
start = 90
abort = 95
```

The numbers above are an example, not measured values.

## Commands

Run from `test-install/` (or with `test-install` on `PYTHONPATH`). Exit codes: 0 ok, 2 refused by a guard, 3 usage, 4 probe failed, 5 disk abort.

| Step | Command |
|---|---|
| Check every start guard at once | `python -m hti preflight --config run.toml` |
| Sample live gateway I/O pressure, write thresholds | `python -m hti baseline --config run.toml --duration 600 --rule interim` |
| Build the pin image (run-root guard, then disk-gated; the build context under `<root>/build` is removed afterwards) | `python -m hti image build-pin --config run.toml --pin-clone <read-only clone with v0.23.6>` |
| Build a control image | `python -m hti image build-control --config run.toml --pin-clone <clone> --which u1` |
| Build the py-spy stack sampler (prints the image ID for `stacks_image`) | `python -m hti image build-sampler --config run.toml` |
| Start the gateway container | `python -m hti launch --config run.toml --run-id R --image hti-pin:v0.23.6` |
| Run a deciding window (WRI-2748): launch, drive, inject, record, then `hti stop` (80 h is an example; paused time does not count) | `python -m hti window --config run.toml --run-id R --image hti-pin:v0.23.6 --hours 80` |
| List anything the harness made | `python -m hti status` |
| Stop, and remove everything | `python -m hti stop --config run.toml --run-id R --purge` |
| Decide from a record | `python -m hti decide --record <root>/R/record --mode deciding --controls controls.json` |

### Preflight and per-mount budgets

`preflight` and `launch` also check that the config's `docker_root` is the daemon's own `DockerRootDir` (`docker info`), so the Docker-root budget is measured on the right disk. `preflight` and `launch` check each mount on its own: the images estimate (or the measured size) against the Docker root's mount, the root and copies budgets against the run root's mount. Start refuses when current use plus the budget reaches the mount's `start` limit. During builds a watcher polls every 5 s (starting value) and at the `abort` limit kills the build, prunes `hti-builder` and removes the partial tag.

### Baseline and thresholds

`hti baseline` reads the live gateway's cgroup `io.pressure` and `/proc/pressure/io` every 10 s, read-only, and writes `thresholds.toml` under the run root. Starting rules, to be re-measured:

- deciding threshold from a day baseline (WRI-2748): `max(2 × p99, p99 + 5.0)` of "some avg60";
- interim threshold for host tests from 10 minutes: `max(2 × p95, 5.0)`; host tests do not start when that p95 is above 5.0;
- if the gateway's cgroup pressure cannot be read, slow-disk phases wait for a 15-minute calibration that keeps host "full avg60" under 10. That is a host-wide proxy, not the gateway's own latency.

### Guard: pause, resume, abort

The guard reads the live gateway log, `systemctl --user show hermes-gateway.service` (MainPID, NRestarts, ControlGroup), the gateway cgroup's `io.pressure`, `/proc/pressure/io` and statvfs of each watched mount (TRD r3 values):

- a watchdog kill line, a MainPID change or an NRestarts increase pauses at once; 60 quiet minutes resume; a second strike aborts;
- gateway "some avg60" above the threshold for 5 minutes pauses; 10 minutes below resumes;
- a watched mount at its abort limit aborts and purges;
- any read failure pauses; 10 minutes after the last failed read it may resume (starting value).

`RunControl` turns a pause or abort into: stop scheduling, stop the slow-disk load, send CONT to a stopped owner, then write the record. Paused time does not count toward the window. A quiet-owner outage that is still waiting for a turn in flight is cancelled by the pause or abort and sends no STOP later; the window also reports "not ready" while paused.

Who tears down after an abort: every abort asks for `hti stop` of the run. A guard abort that asks for a purge (a disk at its abort limit) runs `hti stop --purge`; any other abort (a second strike, a failed event handler, an error or interrupt in the loop) runs `hti stop` and keeps the record.

- In `hti window`, `hti.window.WindowRun` does it: the guard runs on its own thread, its events drive the window's `RunControl`, and the loop ends and runs `hti stop` once the guard has aborted. `hti window` runs `hti preflight` and builds the guard before it launches anything.
- The liveness probe and each driver tick run on their own threads, so a blocking driver does not delay liveness samples. Limit: each liveness sample is one `docker exec` round trip; its own cost on the host is not measured yet (to measure in the WRI-2748 host run).
- In host tests, the session guard drives a `RunControl` through the host gate. Host tests register their `LoadGen`, `QuietOwner` and the `hti stop` of each run (`PinRun` does this) with `host_gate.register(...)`; on any abort the gate runs every registered stop, with `--purge` when the abort asks for a purge. `PinRun` checks the gate before it launches. The gate refuses new registrations while the guard is paused or after it aborted, and any pause or abort during a test fails that test.

If an event handler raises, the guard records the error and aborts instead of stopping.

Limit: a watchdog strike that does not kill leaves no log line and no unit change, so the guard cannot see it.

### Controls and `--control`

Control images (`hti-control-u1:v0.23.6`, `hti-control-u2:v0.23.6`) carry `hti.role=control`. They are built locally and never pushed. `launch` refuses them without `--control`, and `decide --mode deciding` accepts only records whose image role is `pin` or `deciding`.

- u1 adds a delay inside the on-loop profile config read of the hosted-RPC create path, set with `--env HTI_U1_DELAY_S=<s>`: twice the stall threshold must fire, half must not (`hti.controls.launch_env`).
- u2 lowers `OWNER_WAIT_S` from 180 s to 30 s, below the 60 s quiet-owner outage.

### The record

`<root>/<run-id>/record/` is the contract between the run and `hti decide`:

| File | Written by (in this PR) |
|---|---|
| `meta.json` (image ID, tag, role, caps, probe results) | `launch` |
| `liveness.csv` | `observer.LivenessProbe` |
| `outages.jsonl` | `inject.QuietOwner` and `inject.StopRestart` through `observer.JsonlRecord` |
| `slowdisk.csv` | `slowdisk.ProbeLoop` |
| `stacks/` (py-spy dumps plus `index.jsonl`) | `stacks.sample` |
| `runs.jsonl` (one row per finished Kanban run, `hti.runs.RunTracker`), `hits.json`, `watchdog.jsonl` (watchdog kill lines of the test gateway), `window.json` (paused and unpaused time, completed turns, abort reason), `slowdisk.json`, `guard.jsonl` | `hti.window.WindowRun` |
| `decision.json` (per-budget U2 table: budget, eligible n, counted, result, bound) | `decide` |

## The host binding (`hti.pin`)

A `PinRun` launches the pin (or a control) image with every launch guard, then adds, on the run's internal network:

- the test install's own home under `<root>/<run-id>/data`: profile configs seeded from allowlisted live `config.yaml` keys, with an overlay that points every profile at the fake model, and a `.env` per profile with a random API key (mode 600). The key is passed to calls on stdin, not in an argv or the launch env;
- the fake model server and a driver container (read-only, user nobody, no mounts) that makes the HTTP calls.

Clients: API-server turns, Kanban cards on the run's own board, cron jobs, and WebSocket RPCs through the pin's own client. The deciding window's starting rates are in `hti.window.DECIDING_RATES`; they meet the TRD floors on paper (`tests/test_window.py`), not yet on the host.

Open points the host tests decide:
- whether the `hosted_rpc` site (`session.create` over the WebSocket) reaches the hosted-RPC create path the u1 control delays (`test_u1_positive_control_fires`);
- whether an API-server turn on the pin runs in a managed worker whose control-pipe holder is the owner (`test_owner_found_in_live_container`).

Not built: the `api_turn_recovery` site counts only when the observer confirms a recovery, and no code in `hti` calls `HitCounter.confirm` yet, so a deciding window misses that U1 floor. `runs.jsonl` cannot yet tell an intended park or an adoptable run; both are recorded as false. Tracked separately in WRI-2753, which blocks WRI-2748.

## U2 per budget (D-2)

Each worker-ending budget at the pin (`budgets/v0.23.6.toml`: 30 s finish wait, 75 s RPC reply, 180 s receipt recovery, 180 s owner silence) is judged on the quiet-owner outages shorter than it, with its own 20-outage floor and a zero-result bound of about 3/n. If any budget misses its floor, U2 is "not decided" and the decision names that budget. With outages rotated 10/60/150 s, the 30 s budget only sees the 10 s outages, so WRI-2748 needs about 60 outages for it to reach 20.

## Decisions (EC-14 record pending, Adrian)

- **D-1:** caps (`io.max`, `cpu.max`, `memory.max`) plus the pressure guard protect the live install; I/O weights are not expected to act here (mq-deadline, no iocost; kernel documentation, not measured). Until recorded, `require_io_weight` stays true and `launch` refuses on this host.
- **D-2:** U2 duration clause, eligible n, precondition and bound per budget.
- **D-3:** stack evidence from a py-spy sidecar sharing only the gateway container's PID namespace (`--network none`, `--cap-drop ALL --cap-add SYS_PTRACE`, `--read-only`, image by digest).

## Tests

```bash
bash ci.sh                                   # T-L1 then T-L2 (needs Docker); fails if either collects zero tests
HTI_HOST_TESTS=1 HTI_RUN_CONFIG=run.toml \
  python -m pytest tests -m host -q          # T-HOST: this host only, behind preflight and the guard
```

Without `HTI_HOST_TESTS=1` host tests are skipped. With it, every host test fails unless `hti preflight` passes, and a guard pause during a host test fails that test. Pin-source checks (`tests/test_budgets.py`, `tests/test_controls.py`) read pin files from `HTI_PIN_SOURCE_DIR` or from GitHub at the pinned commit.

## Limits

- The run root is a rotational disk: baseline and slow-phase latency are not the live SSD's.
- The fallback calibration uses host-wide pressure, not the gateway's own latency.
- Non-killing watchdog strikes are not observable by the guard.
- The container runs the gateway under s6, the live install under systemd (`KillMode=mixed`); worker start, kill and scope behaviour can differ.
- Owner outages and slow disk are injected; the model is fake.
- Thread safety of `HitCounter` counts and `Scheduler.errors`, which driver threads update without a lock, relies on the GIL of a standard CPython build (3.12 in CI, 3.11 in the local `.venv`). A free-threaded build is not supported.
