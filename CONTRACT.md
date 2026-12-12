# Sleep Compute — binding contract

Idle devices compute overnight: work units migrate to sleeping devices,
checkpointed, verified by redundancy, wake-up deadlines honoured.
Simulation in Python stdlib only. Honest limits stated everywhere:
this is a simulation, not a real device fleet; trust model discussed,
not solved.

## Layout

- `sleepcompute/` — core package (Slice A)
- `SPEC.md`, `bench/`, `bin/sleepcompute` — spec, benchmark, CLI (Slice B)
- `web/`, `index.html` — demo page (Slice C)
- `tests/` — unittest; each slice adds its own test files, no slice edits
  another slice's files. Integration (coordinator) owns README final,
  screenshots/GIF, benchmark results regeneration.

## Core API (Slice A must provide exactly this; B and C build against it)

Package `sleepcompute`, module `sleepcompute/core.py`, re-exported from
`sleepcompute/__init__.py`:

- `WorkUnit(unit_id: str, total_work: int, deadline: int, redundancy: int = 2, seed: int = 0)`
  frozen dataclass. `total_work` in abstract steps; `deadline` is a tick.
- `Device(device_id: str, speed: int, sleep_windows: tuple[tuple[int,int],...], reliability: float = 1.0)`
  frozen dataclass. Device computes only inside a sleep window
  `[start, end)`; `end` is the owner's wake-up deadline — work must be
  checkpointed before it. `speed` = work steps per tick.
  `reliability` in [0,1]: probability a finished result is correct
  (1.0 honest; lower = faulty/cheating results possible, seeded RNG).
- `Checkpoint(unit_id, progress, tick, device_id)` frozen dataclass with
  `to_dict()` / `Checkpoint.from_dict(d)` round-trip.
- `compute_hash(seed: int, steps: int) -> str` — deterministic hash-chain
  value after `steps` steps; same seed+steps always same hash, so
  redundancy verification compares hashes, never trusts a device.
- `simulate(units, devices, *, seed=42, cloud_cost_per_work=1.0,
  sleep_cost_per_work=0.1, checkpoint_interval=10, escalate_before=5) -> dict`
  Tick simulation. Rules:
  - A unit is assigned to up to `redundancy` devices (distinct) that are
    inside a sleep window; assignment respects remaining window length
    where possible.
  - Progress checkpoints every `checkpoint_interval` steps of work and
    always before a device's window ends; uncheckpointed progress is
    lost when a device wakes (churn) and counts as wasted work.
  - On wake/churn, unfinished units migrate: resume from latest
    checkpoint on another sleeping device (count migrations).
  - A unit completes when `redundancy` results agree on the final hash
    (quorum = redundancy; with redundancy=1 a single result is accepted
    unverified — stated). Disagreeing results trigger re-execution on
    another device; wrong results count as wasted work.
  - Deadline: if a unit is unfinished at `deadline - escalate_before`
    and sleep capacity cannot plausibly finish it, escalate remaining
    work to cloud (counts cloud cost) so the deadline is honoured;
    units still unfinished at `deadline` count as missed.
  - Returns dict with at least: `completed`, `missed_deadlines`,
    `total_units`, `cost_sleep`, `cost_cloud`, `cost_total`,
    `cloud_only_cost`, `wasted_work`, `useful_work`, `migrations`,
    `checkpoints`, `wrong_results`, `escalations`.
- `make_scenario(seed=42, n_units=60, n_devices=24, horizon=480) -> (units, devices)`
  Deterministic synthetic overnight scenario (labelled synthetic):
  devices with 1–2 sleep windows in the horizon, varied speeds, a
  minority with reliability < 1; units with varied work/deadlines.

Deterministic given seed. No wall-clock, no network, stdlib only.

## CLI (Slice B)

`bin/sleepcompute demo|bench` exit codes 0/2/1. `bench` prints/writes
JSON comparing sleep-compute vs cloud-only across churn levels.
Benchmark results committed only from a real run against merged core
(coordinator regenerates at integration if B ran against a stub).

## Demo (Slice C)

`web/` self-contained, zero external resources, honestly labelled
in-browser simulation mirroring the rules: devices dreaming
computations (sleep windows, work units migrating, checkpoints,
verification ticks, wake-up), loading state first, reduced-motion +
keyboard support, status in words not colour alone. `index.html` at
repo root redirects/serves the demo for GitHub Pages.

## Rules for all slices

- Python 3.10 + 3.12, `python -m unittest discover -s tests`.
- Real PRs/issues only; no backdating. Never read/print/commit credentials.
- GeltraxGT only; never touch Geltrax69.
- PRs merge only after green CI.
