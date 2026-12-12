#!/usr/bin/env python3
"""Sleep Compute benchmark: sleep fleet vs cloud-only across churn levels.

Deterministic (seeded) synthetic scenarios. This is a simulation, not a
real device fleet; see SPEC.md section 9 for honest limits.

Churn levels vary sleep-window length, windows per device, and the share
of unreliable devices. Unit count, device count, horizon and seed are
held fixed so levels are comparable.

Usage:
    python3 bench/benchmark.py [--seed N] [--out PATH]

Writes JSON (default: bench/results.json next to this file) and prints a
summary table. Results must only be committed from a real run against
the merged core implementation.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import random
import sys

HORIZON = 480
N_UNITS = 60
N_DEVICES = 24

# name, window length range, windows per device range,
# fraction of devices with reliability < 1, reliability range for those.
CHURN_LEVELS = (
    {
        "name": "low",
        "window_len": (240, 420),
        "windows_per_device": (1, 1),
        "unreliable_fraction": 0.05,
        "unreliable_reliability": (0.7, 0.9),
    },
    {
        "name": "medium",
        "window_len": (120, 240),
        "windows_per_device": (1, 2),
        "unreliable_fraction": 0.15,
        "unreliable_reliability": (0.6, 0.9),
    },
    {
        "name": "high",
        "window_len": (45, 120),
        "windows_per_device": (2, 3),
        "unreliable_fraction": 0.25,
        "unreliable_reliability": (0.5, 0.9),
    },
    {
        "name": "extreme",
        "window_len": (15, 45),
        "windows_per_device": (3, 5),
        "unreliable_fraction": 0.35,
        "unreliable_reliability": (0.5, 0.8),
    },
)


def generate_scenario(level, seed, unit_cls, device_cls,
                      n_units=N_UNITS, n_devices=N_DEVICES, horizon=HORIZON):
    """Deterministic synthetic (units, devices) for one churn level.

    Constructors are injected so tests can exercise scenario generation
    without the core package; production passes sleepcompute's classes.
    """
    # Separate RNGs: the unit set is identical across churn levels for a
    # given seed, so only device churn varies between levels.
    rng = random.Random(f"sleep-compute-bench-devices:{seed}:{level['name']}")
    unit_rng = random.Random(f"sleep-compute-bench-units:{seed}")

    devices = []
    for i in range(n_devices):
        windows = []
        cursor = 0
        n_windows = rng.randint(*level["windows_per_device"])
        for _ in range(n_windows):
            length = rng.randint(*level["window_len"])
            # Leave a wake gap before each window after the first.
            start = cursor + (rng.randint(10, 60) if windows else rng.randint(0, 30))
            end = min(start + length, horizon)
            if end <= start:
                break
            windows.append((start, end))
            cursor = end
            if cursor >= horizon:
                break
        if not windows:
            windows = [(0, min(level["window_len"][0], horizon))]
        if rng.random() < level["unreliable_fraction"]:
            reliability = round(rng.uniform(*level["unreliable_reliability"]), 3)
        else:
            reliability = 1.0
        devices.append(device_cls(
            device_id=f"device-{i:02d}",
            speed=rng.randint(2, 8),
            sleep_windows=tuple(windows),
            reliability=reliability,
        ))

    units = []
    for i in range(n_units):
        units.append(unit_cls(
            unit_id=f"unit-{i:02d}",
            total_work=unit_rng.randint(100, 500),
            deadline=unit_rng.randint(300, horizon - 10),
            redundancy=2,
            seed=unit_rng.randint(0, 10 ** 6),
        ))
    return units, devices


def _summarise(level, result):
    total = result["total_units"]
    cloud_only = result["cloud_only_cost"]
    wasted = result["wasted_work"]
    useful = result["useful_work"]
    return {
        "churn": level["name"],
        "window_len": list(level["window_len"]),
        "windows_per_device": list(level["windows_per_device"]),
        "unreliable_fraction": level["unreliable_fraction"],
        "sleep_compute": {
            "completed": result["completed"],
            "missed_deadlines": result["missed_deadlines"],
            "total_units": total,
            "completion_rate": round(result["completed"] / total, 4) if total else 0.0,
            "cost_sleep": round(result["cost_sleep"], 4),
            "cost_cloud": round(result["cost_cloud"], 4),
            "cost_total": round(result["cost_total"], 4),
            "wasted_work": wasted,
            "useful_work": useful,
            "waste_ratio": round(wasted / (wasted + useful), 4) if (wasted + useful) else 0.0,
            "migrations": result["migrations"],
            "checkpoints": result["checkpoints"],
            "wrong_results": result["wrong_results"],
            "escalations": result["escalations"],
        },
        "cloud_only": {
            # Baseline assumption, stated: cloud executes each unit once
            # and meets every deadline. See SPEC.md section 7.
            "completed": total,
            "missed_deadlines": 0,
            "total_units": total,
            "cost_total": round(cloud_only, 4),
            "wasted_work": 0,
        },
        "saving_vs_cloud_only_pct": (
            round(100.0 * (cloud_only - result["cost_total"]) / cloud_only, 2)
            if cloud_only else 0.0
        ),
    }


def run_benchmark(seed=42, simulate_fn=None, unit_cls=None, device_cls=None):
    """Run all churn levels. Imports core sleepcompute unless injected."""
    if simulate_fn is None or unit_cls is None or device_cls is None:
        import sleepcompute
        simulate_fn = simulate_fn or sleepcompute.simulate
        unit_cls = unit_cls or sleepcompute.WorkUnit
        device_cls = device_cls or sleepcompute.Device

    levels = []
    for level in CHURN_LEVELS:
        units, devices = generate_scenario(level, seed, unit_cls, device_cls)
        result = simulate_fn(units, devices, seed=seed)
        levels.append(_summarise(level, result))

    return {
        "schema_version": 1,
        "status": "real-run",
        "synthetic": True,
        "note": ("Deterministic simulation with synthetic scenarios, not a "
                 "real device fleet. Cloud-only baseline assumes every "
                 "deadline is met. See SPEC.md sections 7, 9, 10."),
        "seed": seed,
        "params": {
            "n_units": N_UNITS,
            "n_devices": N_DEVICES,
            "horizon": HORIZON,
            "redundancy": 2,
        },
        "levels": levels,
    }


def format_table(results):
    lines = [
        f"{'churn':<8} {'done':>7} {'missed':>6} {'cost':>10} "
        f"{'cloud-only':>10} {'saving%':>8} {'wasted':>7} {'migr':>5} {'escal':>5}",
    ]
    for level in results["levels"]:
        s = level["sleep_compute"]
        c = level["cloud_only"]
        lines.append(
            f"{level['churn']:<8} {s['completed']:>3}/{s['total_units']:<3} "
            f"{s['missed_deadlines']:>6} {s['cost_total']:>10.2f} "
            f"{c['cost_total']:>10.2f} {level['saving_vs_cloud_only_pct']:>8.2f} "
            f"{s['wasted_work']:>7} {s['migrations']:>5} {s['escalations']:>5}"
        )
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--out",
        default=str(pathlib.Path(__file__).resolve().parent / "results.json"),
        help="where to write JSON results (default: bench/results.json)",
    )
    args = parser.parse_args(argv)

    # Allow running from the repo root or from bench/.
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    try:
        results = run_benchmark(seed=args.seed)
    except ImportError as exc:
        print(f"error: core sleepcompute package unavailable ({exc}); "
              "benchmark needs the merged core", file=sys.stderr)
        return 1

    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, indent=2, sort_keys=True) + "\n")
    print(format_table(results))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
