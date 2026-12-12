"""Slice B tests: benchmark structure/determinism and CLI exit codes.

Must pass whether or not the core sleepcompute package is present:
core-dependent assertions skip cleanly, and benchmark logic is exercised
with injected fakes.
"""
import dataclasses
import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent


def load_benchmark():
    spec = importlib.util.spec_from_file_location(
        "sleepcompute_benchmark", REPO / "bench" / "benchmark.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


benchmark = load_benchmark()


@dataclasses.dataclass(frozen=True)
class FakeUnit:
    unit_id: str
    total_work: int
    deadline: int
    redundancy: int = 2
    seed: int = 0


@dataclasses.dataclass(frozen=True)
class FakeDevice:
    device_id: str
    speed: int
    sleep_windows: tuple
    reliability: float = 1.0


def fake_simulate(units, devices, *, seed=42):
    """Deterministic stand-in honouring the CONTRACT result keys."""
    total_work = sum(u.total_work for u in units)
    capacity = sum(
        d.speed * sum(end - start for start, end in d.sleep_windows)
        for d in devices
    )
    completed = min(len(units), capacity // max(1, total_work // len(units)))
    return {
        "completed": completed,
        "missed_deadlines": len(units) - completed,
        "total_units": len(units),
        "cost_sleep": capacity * 0.1,
        "cost_cloud": (len(units) - completed) * 10.0,
        "cost_total": capacity * 0.1 + (len(units) - completed) * 10.0,
        "cloud_only_cost": float(total_work),
        "wasted_work": capacity // 10,
        "useful_work": total_work,
        "migrations": len(devices),
        "checkpoints": total_work // 10,
        "wrong_results": sum(1 for d in devices if d.reliability < 1.0),
        "escalations": len(units) - completed,
    }


def core_available():
    return importlib.util.find_spec("sleepcompute") is not None


class BenchmarkTest(unittest.TestCase):
    def run_fake(self, seed=42):
        return benchmark.run_benchmark(
            seed=seed, simulate_fn=fake_simulate,
            unit_cls=FakeUnit, device_cls=FakeDevice)

    def test_structure(self):
        results = self.run_fake()
        self.assertEqual(results["status"], "real-run")
        self.assertTrue(results["synthetic"])
        self.assertEqual([lvl["churn"] for lvl in results["levels"]],
                         ["low", "medium", "high", "extreme"])
        for level in results["levels"]:
            sleep = level["sleep_compute"]
            cloud = level["cloud_only"]
            for key in ("completed", "missed_deadlines", "total_units",
                        "completion_rate", "cost_sleep", "cost_cloud",
                        "cost_total", "wasted_work", "useful_work",
                        "waste_ratio", "migrations", "checkpoints",
                        "wrong_results", "escalations"):
                self.assertIn(key, sleep)
            self.assertEqual(cloud["missed_deadlines"], 0)
            self.assertEqual(cloud["completed"], cloud["total_units"])
            self.assertIn("saving_vs_cloud_only_pct", level)

    def test_deterministic(self):
        self.assertEqual(self.run_fake(seed=7), self.run_fake(seed=7))

    def test_seed_changes_scenario(self):
        units_a, _ = benchmark.generate_scenario(
            benchmark.CHURN_LEVELS[0], 1, FakeUnit, FakeDevice)
        units_b, _ = benchmark.generate_scenario(
            benchmark.CHURN_LEVELS[0], 2, FakeUnit, FakeDevice)
        self.assertNotEqual(units_a, units_b)

    def test_churn_levels_shrink_windows(self):
        means = []
        for level in benchmark.CHURN_LEVELS:
            _, devices = benchmark.generate_scenario(
                level, 42, FakeUnit, FakeDevice)
            lengths = [end - start for d in devices
                       for start, end in d.sleep_windows]
            means.append(sum(lengths) / len(lengths))
        self.assertEqual(means, sorted(means, reverse=True))

    def test_units_identical_across_churn_levels(self):
        unit_sets = [benchmark.generate_scenario(level, 42, FakeUnit, FakeDevice)[0]
                     for level in benchmark.CHURN_LEVELS]
        for units in unit_sets[1:]:
            self.assertEqual(units, unit_sets[0])

    def test_scenario_invariants(self):
        for level in benchmark.CHURN_LEVELS:
            units, devices = benchmark.generate_scenario(
                level, 42, FakeUnit, FakeDevice)
            self.assertEqual(len(units), benchmark.N_UNITS)
            self.assertEqual(len(devices), benchmark.N_DEVICES)
            for d in devices:
                self.assertTrue(0.0 <= d.reliability <= 1.0)
                for start, end in d.sleep_windows:
                    self.assertLess(start, end)
                    self.assertLessEqual(end, benchmark.HORIZON)
            for u in units:
                self.assertGreater(u.total_work, 0)
                self.assertLess(u.deadline, benchmark.HORIZON)

    def test_results_json_placeholder_or_real(self):
        path = REPO / "bench" / "results.json"
        if not path.exists():
            self.skipTest("results.json not generated yet")
        data = json.loads(path.read_text())
        if data.get("status") == "pending-integration":
            # Placeholder must carry no fabricated numbers.
            self.assertNotIn("levels", data)
        else:
            self.assertEqual(data["status"], "real-run")
            self.assertEqual(len(data["levels"]), len(benchmark.CHURN_LEVELS))

    @unittest.skipUnless(core_available(), "core sleepcompute not present")
    def test_real_core_benchmark(self):
        results = benchmark.run_benchmark(seed=42)
        self.assertEqual(len(results["levels"]), 4)
        again = benchmark.run_benchmark(seed=42)
        self.assertEqual(results, again)


class CliTest(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(REPO / "bin" / "sleepcompute"), *args],
            capture_output=True, text=True, cwd=REPO, timeout=120)

    def test_no_args_is_usage_error(self):
        self.assertEqual(self.run_cli().returncode, 2)

    def test_unknown_command_is_usage_error(self):
        self.assertEqual(self.run_cli("frobnicate").returncode, 2)

    def test_bad_option_is_usage_error(self):
        self.assertEqual(self.run_cli("demo", "--bogus", "1").returncode, 2)

    def test_bad_seed_is_usage_error(self):
        self.assertEqual(self.run_cli("demo", "--seed", "abc").returncode, 2)

    def test_help_ok(self):
        proc = self.run_cli("--help")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("demo", proc.stdout)

    def test_demo_exit_code_matches_core_presence(self):
        proc = self.run_cli("demo", "--seed", "42")
        if core_available():
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("completed", proc.stdout)
        else:
            self.assertEqual(proc.returncode, 1)
            self.assertIn("unavailable", proc.stderr)

    def test_bench_exit_code_matches_core_presence(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp) / "results.json"
            proc = self.run_cli("bench", "--seed", "42", "--out", str(out))
            if core_available():
                self.assertEqual(proc.returncode, 0, proc.stderr)
                data = json.loads(out.read_text())
                self.assertEqual(data["status"], "real-run")
                self.assertEqual(len(data["levels"]), 4)
            else:
                self.assertEqual(proc.returncode, 1)
                self.assertFalse(out.exists())


class SpecTest(unittest.TestCase):
    def test_spec_exists_and_is_honest(self):
        text = (REPO / "SPEC.md").read_text()
        self.assertIn("NOT an IETF", text)
        for topic in ("Work unit", "Checkpoint", "quorum", "escalat",
                      "migration", "Cost model", "Sybil", "Privacy",
                      "not a real"):
            self.assertIn(topic.lower(), text.lower())


if __name__ == "__main__":
    unittest.main()
