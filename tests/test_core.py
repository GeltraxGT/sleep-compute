"""Tests for sleepcompute.core (Slice A, issue #1).

Covers: checkpoint/resume round-trip + resume correctness, quorum
verification (wrong result rejected / re-executed), migration on wake,
deadline escalation + missed deadline, determinism, the redundancy=1
unverified path, and cost accounting vs cloud-only.
"""

import dataclasses
import json
import unittest

from sleepcompute import (
    Checkpoint,
    Device,
    WorkUnit,
    compute_hash,
    make_scenario,
    simulate,
)
from sleepcompute.core import _wrong_hash


def honest(device_id, speed=10, windows=((0, 100),), reliability=1.0):
    return Device(device_id, speed, windows, reliability)


class HashTest(unittest.TestCase):
    def test_same_seed_and_steps_same_hash(self):
        self.assertEqual(compute_hash(7, 50), compute_hash(7, 50))

    def test_different_seed_different_hash(self):
        self.assertNotEqual(compute_hash(7, 50), compute_hash(8, 50))

    def test_different_steps_different_hash(self):
        self.assertNotEqual(compute_hash(7, 50), compute_hash(7, 51))

    def test_zero_steps_is_initial_value(self):
        self.assertEqual(compute_hash(7, 0), compute_hash(7, 0))
        self.assertNotEqual(compute_hash(7, 0), compute_hash(7, 1))

    def test_hash_is_hex_string(self):
        h = compute_hash(1, 10)
        self.assertIsInstance(h, str)
        int(h, 16)  # parses as hex

    def test_negative_steps_rejected(self):
        with self.assertRaises(ValueError):
            compute_hash(1, -1)

    def test_wrong_hash_differs_from_correct_and_other_wrong(self):
        unit = WorkUnit("u", 20, 50, redundancy=2, seed=3)
        correct = compute_hash(unit.seed, unit.total_work)
        wrong_a = _wrong_hash(unit, "dev-a", 1, correct)
        wrong_b = _wrong_hash(unit, "dev-b", 2, correct)
        self.assertNotEqual(wrong_a, correct)
        self.assertNotEqual(wrong_a, wrong_b)


class DataTypeTest(unittest.TestCase):
    def test_work_unit_defaults(self):
        unit = WorkUnit("u", 100, 50)
        self.assertEqual(unit.redundancy, 2)
        self.assertEqual(unit.seed, 0)

    def test_device_default_reliability_honest(self):
        self.assertEqual(Device("d", 10, ((0, 10),)).reliability, 1.0)

    def test_frozen_dataclasses(self):
        unit = WorkUnit("u", 100, 50)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            unit.total_work = 5  # type: ignore[misc]
        device = honest("d")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            device.speed = 5  # type: ignore[misc]

    def test_device_windows_normalised_to_tuple_of_tuples(self):
        device = Device("d", 10, [[0, 10], [20, 30]])
        self.assertEqual(device.sleep_windows, ((0, 10), (20, 30)))

    def test_invalid_redundancy_rejected(self):
        with self.assertRaises(ValueError):
            WorkUnit("u", 100, 50, redundancy=0)

    def test_negative_work_and_deadline_rejected(self):
        with self.assertRaises(ValueError):
            WorkUnit("u", -1, 50)
        with self.assertRaises(ValueError):
            WorkUnit("u", 100, -1)

    def test_invalid_reliability_rejected(self):
        with self.assertRaises(ValueError):
            Device("d", 10, ((0, 10),), reliability=1.5)
        with self.assertRaises(ValueError):
            Device("d", 10, ((0, 10),), reliability=-0.1)

    def test_invalid_window_rejected(self):
        with self.assertRaises(ValueError):
            Device("d", 10, ((10, 10),))
        with self.assertRaises(ValueError):
            Device("d", 10, ((10, 5),))


class CheckpointTest(unittest.TestCase):
    def test_round_trip(self):
        checkpoint = Checkpoint("unit-1", 40, 12, "device-3")
        self.assertEqual(Checkpoint.from_dict(checkpoint.to_dict()), checkpoint)

    def test_to_dict_contents(self):
        self.assertEqual(
            Checkpoint("u", 40, 12, "d").to_dict(),
            {"unit_id": "u", "progress": 40, "tick": 12, "device_id": "d"},
        )

    def test_round_trip_through_json(self):
        checkpoint = Checkpoint("u", 7, 3, "d")
        restored = Checkpoint.from_dict(json.loads(json.dumps(checkpoint.to_dict())))
        self.assertEqual(restored, checkpoint)

    def test_from_dict_invalid_rejected(self):
        with self.assertRaises(ValueError):
            Checkpoint.from_dict({"unit_id": "u"})
        with self.assertRaises(ValueError):
            Checkpoint.from_dict({"unit_id": "u", "progress": -1, "tick": 0,
                                  "device_id": "d"})

    def test_checkpoint_interval_count(self):
        # progress 10, 20, 30 checkpoint; finishing at 35 is a result,
        # not a checkpoint.
        result = simulate(
            [WorkUnit("u", 35, 50, redundancy=1)],
            [honest("d")],
            checkpoint_interval=10,
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["checkpoints"], 3)


class ResumeAndMigrationTest(unittest.TestCase):
    def test_resume_from_checkpoint_after_wake(self):
        # Device a: ticks 0-1, progress 15 then 30 (both checkpointed).
        # Device b resumes at 30: 45, then 60 done at tick 4.  If resume
        # restarted from 0 it would finish at tick 6 and do 90 sleep
        # steps instead of 60.
        result = simulate(
            [WorkUnit("u", 60, 50, redundancy=1)],
            [honest("a", speed=15, windows=((0, 2),)),
             honest("b", speed=15, windows=((2, 10),))],
            checkpoint_interval=10,
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["migrations"], 1)
        self.assertEqual(result["wasted_work"], 0)
        self.assertEqual(result["sleep_work"], 60)
        self.assertEqual(result["completion_ticks"]["u"], 4)

    def test_uncheckpointed_progress_lost_on_wake(self):
        # Interval 100: 30 steps on device a never checkpoint, wake
        # loses all 30, device b redoes the whole unit.
        result = simulate(
            [WorkUnit("u", 100, 100, redundancy=1)],
            [honest("a", windows=((0, 3),)), honest("b", windows=((3, 30),))],
            checkpoint_interval=100,
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["migrations"], 1)
        self.assertEqual(result["wasted_work"], 30)
        self.assertEqual(result["sleep_work"], 130)

    def test_partial_remainder_lost_on_wake(self):
        # Speed 7, interval 10: progress 7, 14 (checkpoint), 21; wake
        # loses the uncheckpointed 7, resume from 14.
        result = simulate(
            [WorkUnit("u", 28, 50, redundancy=1)],
            [honest("a", speed=7, windows=((0, 3),)),
             honest("b", speed=7, windows=((3, 10),))],
            checkpoint_interval=10,
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["migrations"], 1)
        self.assertEqual(result["wasted_work"], 7)
        self.assertEqual(result["sleep_work"], 35)  # 21 + 14 resumed

    def test_no_migration_when_window_suffices(self):
        result = simulate(
            [WorkUnit("u", 50, 50, redundancy=1)],
            [honest("a")],
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["migrations"], 0)
        self.assertEqual(result["wasted_work"], 0)

    def test_assignment_prefers_window_that_can_finish(self):
        # "a-short" sorts first but cannot finish before waking;
        # assignment must respect remaining window length and pick
        # "b-long", so there is no migration and no waste.
        result = simulate(
            [WorkUnit("u", 50, 50, redundancy=1)],
            [honest("a-short", windows=((0, 2),)),
             honest("b-long", windows=((0, 100),))],
            checkpoint_interval=10,
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["migrations"], 0)
        self.assertEqual(result["wasted_work"], 0)
        self.assertEqual(result["sleep_work"], 50)

    def test_resume_on_same_device_later_window_is_not_migration(self):
        result = simulate(
            [WorkUnit("u", 60, 50, redundancy=1)],
            [honest("a", speed=15, windows=((0, 2), (5, 10)))],
            checkpoint_interval=10,
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["migrations"], 0)
        self.assertEqual(result["wasted_work"], 0)

    def test_device_only_computes_inside_window(self):
        # Window starts at tick 10; 20 work at speed 10 finishes tick 12.
        result = simulate(
            [WorkUnit("u", 20, 50, redundancy=1)],
            [honest("a", windows=((10, 20),))],
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["completion_ticks"]["u"], 12)


class VerificationTest(unittest.TestCase):
    def test_quorum_of_two_honest_devices(self):
        result = simulate(
            [WorkUnit("u", 20, 50, redundancy=2)],
            [honest("a"), honest("b")],
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["wrong_results"], 0)
        self.assertEqual(result["sleep_work"], 40)
        self.assertEqual(result["unverified_completions"], 0)

    def test_quorum_of_three(self):
        result = simulate(
            [WorkUnit("u", 20, 50, redundancy=3)],
            [honest("a"), honest("b"), honest("c")],
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["sleep_work"], 60)

    def test_wrong_result_rejected_and_reexecuted(self):
        # a honest + b faulty finish first (correct vs wrong: no
        # quorum); re-execution on c agrees with a and completes.
        result = simulate(
            [WorkUnit("u", 20, 50, redundancy=2, seed=5)],
            [honest("a"), honest("b", reliability=0.0), honest("c")],
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["wrong_results"], 1)
        self.assertEqual(result["wasted_work"], 20)  # the wrong replica
        self.assertEqual(result["sleep_work"], 60)  # three executions
        self.assertEqual(result["escalations"], 0)

    def test_two_wrong_results_do_not_form_quorum(self):
        # Independent corruption: two faulty devices disagree with each
        # other, so honest re-executions are still required.
        result = simulate(
            [WorkUnit("u", 20, 50, redundancy=2, seed=5)],
            [honest("a", reliability=0.0), honest("b", reliability=0.0),
             honest("c"), honest("d")],
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["wrong_results"], 2)
        self.assertEqual(result["sleep_work"], 80)

    def test_reexecution_starts_from_scratch(self):
        # The verifying execution must not resume from a checkpoint of
        # the execution it checks: total sleep work is 3 full runs.
        result = simulate(
            [WorkUnit("u", 30, 50, redundancy=2, seed=5)],
            [honest("a"), honest("b", reliability=0.0), honest("c")],
            checkpoint_interval=10,
        )
        self.assertEqual(result["sleep_work"], 90)

    def test_redundancy_one_accepts_unverified(self):
        result = simulate(
            [WorkUnit("u", 20, 50, redundancy=1)],
            [honest("a")],
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["unverified_completions"], 1)
        self.assertEqual(result["sleep_work"], 20)

    def test_redundancy_one_wrong_result_accepted_but_counted(self):
        # Ground truth: the system accepts it (unverified), the metrics
        # still surface that it was wrong.
        result = simulate(
            [WorkUnit("u", 20, 50, redundancy=1, seed=5)],
            [honest("a", reliability=0.0)],
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["unverified_completions"], 1)
        self.assertEqual(result["wrong_results"], 1)
        self.assertEqual(result["wasted_work"], 20)

    def test_distinct_devices_required_for_quorum(self):
        # One device cannot supply both replicas; with escalation
        # disabled the unit misses rather than self-verifying.
        result = simulate(
            [WorkUnit("u", 20, 30, redundancy=2)],
            [honest("only")],
            escalate_before=0,
        )
        self.assertEqual(result["completed"], 0)
        self.assertEqual(result["missed_deadlines"], 1)

    def test_honest_devices_never_wrong(self):
        units, devices = make_scenario(seed=3, n_units=20, n_devices=10)
        honest_devices = [
            Device(d.device_id, d.speed, d.sleep_windows, 1.0) for d in devices
        ]
        result = simulate(units, honest_devices, seed=3)
        self.assertEqual(result["wrong_results"], 0)


class DeadlineTest(unittest.TestCase):
    def test_escalation_to_cloud_without_devices(self):
        # No sleep capacity: at deadline-5 the unit escalates; cloud
        # supplies both replicas (2 x 50) and honours the deadline.
        result = simulate(
            [WorkUnit("u", 50, 20, redundancy=2)],
            [],
            escalate_before=5,
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["missed_deadlines"], 0)
        self.assertEqual(result["escalations"], 1)
        self.assertEqual(result["cloud_work"], 100)
        self.assertEqual(result["cost_cloud"], 100.0)
        self.assertEqual(result["cost_sleep"], 0.0)
        self.assertEqual(result["escalated_units"], ["u"])

    def test_escalation_resumes_from_checkpoint(self):
        # 50 of 100 done and checkpointed on sleep, then no devices:
        # cloud only pays for the remaining 50.
        result = simulate(
            [WorkUnit("u", 100, 20, redundancy=1)],
            [honest("a", windows=((0, 5),))],
            checkpoint_interval=10,
            escalate_before=5,
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["escalations"], 1)
        self.assertEqual(result["cloud_work"], 50)
        self.assertAlmostEqual(result["cost_sleep"], 5.0)
        self.assertAlmostEqual(result["cost_total"], 55.0)
        self.assertAlmostEqual(result["cloud_only_cost"], 100.0)

    def test_no_escalation_when_sleep_can_finish(self):
        result = simulate(
            [WorkUnit("u", 50, 20, redundancy=2)],
            [honest("a"), honest("b")],
            escalate_before=5,
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["escalations"], 0)
        self.assertEqual(result["cost_cloud"], 0.0)

    def test_missed_deadline_without_escalation(self):
        result = simulate(
            [WorkUnit("u", 50, 10, redundancy=1)],
            [],
            escalate_before=0,
        )
        self.assertEqual(result["completed"], 0)
        self.assertEqual(result["missed_deadlines"], 1)
        self.assertEqual(result["missed_units"], ["u"])
        self.assertEqual(result["escalations"], 0)

    def test_missed_deadline_zero(self):
        result = simulate([WorkUnit("u", 10, 0, redundancy=1)], [honest("a")])
        self.assertEqual(result["completed"], 0)
        self.assertEqual(result["missed_deadlines"], 1)

    def test_completion_exactly_at_deadline_counts(self):
        result = simulate(
            [WorkUnit("u", 20, 2, redundancy=1)],
            [honest("a")],
            escalate_before=0,
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["completion_ticks"]["u"], 2)

    def test_too_slow_misses_deadline(self):
        result = simulate(
            [WorkUnit("u", 20, 1, redundancy=1)],
            [honest("a")],
            escalate_before=0,
        )
        self.assertEqual(result["completed"], 0)
        self.assertEqual(result["missed_deadlines"], 1)

    def test_plausible_but_wrong_result_still_misses(self):
        # At the decision tick (5) capacity looks sufficient, so no
        # escalation; a wrong result then forces a re-execution that
        # cannot finish by the deadline.  Plausibility is optimistic
        # and does not foresee wrong results.
        result = simulate(
            [WorkUnit("u", 20, 10, redundancy=2, seed=5)],
            [honest("a", speed=5, windows=((5, 15),)),
             honest("b", speed=5, windows=((5, 15),), reliability=0.0),
             honest("c", speed=5, windows=((5, 15),))],
            escalate_before=5,
        )
        self.assertEqual(result["escalations"], 0)
        self.assertEqual(result["wrong_results"], 1)
        self.assertEqual(result["completed"], 0)
        self.assertEqual(result["missed_deadlines"], 1)

    def test_escalation_when_decision_point_before_start(self):
        # deadline < escalate_before: decide at tick 0 and escalate.
        result = simulate(
            [WorkUnit("u", 10, 3, redundancy=1)],
            [],
            escalate_before=5,
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["escalations"], 1)

    def test_single_device_shortfall_escalates(self):
        # One honest result submitted; the second replica has no
        # distinct device, so cloud supplies it.
        result = simulate(
            [WorkUnit("u", 20, 30, redundancy=2)],
            [honest("only")],
            escalate_before=5,
        )
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["escalations"], 1)
        self.assertEqual(result["cloud_work"], 20)


class CostTest(unittest.TestCase):
    def test_sleep_cost_vs_cloud_only(self):
        result = simulate(
            [WorkUnit("u", 100, 50, redundancy=1)],
            [honest("a")],
        )
        self.assertAlmostEqual(result["cost_sleep"], 10.0)
        self.assertAlmostEqual(result["cost_cloud"], 0.0)
        self.assertAlmostEqual(result["cost_total"], 10.0)
        self.assertAlmostEqual(result["cloud_only_cost"], 100.0)
        self.assertEqual(result["useful_work"], 100)
        self.assertEqual(result["wasted_work"], 0)

    def test_redundancy_costs_extra_sleep_work(self):
        # Cloud-only baseline is one trusted execution (no redundancy);
        # sleep pays for both replicas and is still cheaper here.
        result = simulate(
            [WorkUnit("u", 100, 50, redundancy=2)],
            [honest("a"), honest("b")],
        )
        self.assertAlmostEqual(result["cost_sleep"], 20.0)
        self.assertAlmostEqual(result["cloud_only_cost"], 100.0)
        self.assertLess(result["cost_total"], result["cloud_only_cost"])

    def test_custom_rates(self):
        result = simulate(
            [WorkUnit("u", 100, 50, redundancy=1)],
            [honest("a")],
            cloud_cost_per_work=2.0,
            sleep_cost_per_work=0.5,
        )
        self.assertAlmostEqual(result["cost_sleep"], 50.0)
        self.assertAlmostEqual(result["cloud_only_cost"], 200.0)

    def test_wasted_work_is_billed(self):
        # Lost uncheckpointed work still consumed device steps.
        result = simulate(
            [WorkUnit("u", 100, 100, redundancy=1)],
            [honest("a", windows=((0, 3),)), honest("b", windows=((3, 30),))],
            checkpoint_interval=100,
        )
        self.assertAlmostEqual(result["cost_sleep"], 13.0)  # 130 steps

    def test_cost_total_is_sleep_plus_cloud(self):
        units, devices = make_scenario(seed=11)
        result = simulate(units, devices, seed=11)
        self.assertAlmostEqual(
            result["cost_total"], result["cost_sleep"] + result["cost_cloud"]
        )

    def test_scenario_cheaper_than_cloud_only(self):
        units, devices = make_scenario()
        result = simulate(units, devices)
        self.assertLess(result["cost_total"], result["cloud_only_cost"])


class DeterminismAndScenarioTest(unittest.TestCase):
    def test_simulate_deterministic_given_seed(self):
        units, devices = make_scenario(seed=42)
        first = simulate(units, devices, seed=42)
        second = simulate(units, devices, seed=42)
        self.assertEqual(first, second)

    def test_make_scenario_deterministic(self):
        self.assertEqual(make_scenario(seed=42), make_scenario(seed=42))

    def test_make_scenario_seed_changes_scenario(self):
        self.assertNotEqual(make_scenario(seed=42), make_scenario(seed=43))

    def test_make_scenario_shape(self):
        units, devices = make_scenario()
        self.assertEqual(len(units), 60)
        self.assertEqual(len(devices), 24)

    def test_make_scenario_windows_inside_horizon(self):
        _, devices = make_scenario(seed=42, horizon=480)
        for device in devices:
            self.assertTrue(1 <= len(device.sleep_windows) <= 2)
            for start, end in device.sleep_windows:
                self.assertTrue(0 <= start < end <= 480)

    def test_make_scenario_minority_faulty(self):
        _, devices = make_scenario()
        faulty = [d for d in devices if d.reliability < 1.0]
        self.assertGreater(len(faulty), 0)
        self.assertLess(len(faulty), len(devices) // 2)

    def test_make_scenario_units_varied(self):
        units, _ = make_scenario()
        self.assertTrue(all(0 < u.deadline <= 480 for u in units))
        self.assertTrue(all(u.total_work > 0 for u in units))
        self.assertTrue(all(u.redundancy in (1, 2, 3) for u in units))
        self.assertGreater(len({u.total_work for u in units}), 10)

    def test_scenario_completes_most_units(self):
        units, devices = make_scenario()
        result = simulate(units, devices)
        self.assertEqual(result["completed"] + result["missed_deadlines"], 60)
        self.assertGreaterEqual(result["completed"], 55)

    def test_result_is_json_serialisable(self):
        units, devices = make_scenario(seed=5, n_units=10, n_devices=6)
        json.dumps(simulate(units, devices, seed=5))

    def test_contract_keys_present(self):
        result = simulate([WorkUnit("u", 10, 10, redundancy=1)], [honest("a")])
        for key in (
            "completed", "missed_deadlines", "total_units", "cost_sleep",
            "cost_cloud", "cost_total", "cloud_only_cost", "wasted_work",
            "useful_work", "migrations", "checkpoints", "wrong_results",
            "escalations",
        ):
            self.assertIn(key, result)


class EdgeCaseTest(unittest.TestCase):
    def test_no_units(self):
        result = simulate([], [honest("a")])
        self.assertEqual(result["total_units"], 0)
        self.assertEqual(result["completed"], 0)
        self.assertEqual(result["cost_total"], 0.0)
        self.assertEqual(result["cloud_only_cost"], 0.0)

    def test_zero_work_unit_completes_without_device(self):
        result = simulate([WorkUnit("u", 0, 10, redundancy=2)], [])
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["useful_work"], 0)
        self.assertEqual(result["escalations"], 0)

    def test_duplicate_ids_rejected(self):
        with self.assertRaises(ValueError):
            simulate([WorkUnit("u", 10, 10), WorkUnit("u", 10, 10)], [])
        with self.assertRaises(ValueError):
            simulate([], [honest("a"), honest("a")])

    def test_invalid_simulate_parameters_rejected(self):
        with self.assertRaises(ValueError):
            simulate([], [], checkpoint_interval=0)
        with self.assertRaises(ValueError):
            simulate([], [], escalate_before=-1)
        with self.assertRaises(ValueError):
            simulate([], [], sleep_cost_per_work=-1.0)

    def test_zero_speed_device_never_assigned(self):
        result = simulate(
            [WorkUnit("u", 10, 10, redundancy=1)],
            [honest("stuck", speed=0)],
            escalate_before=0,
        )
        self.assertEqual(result["completed"], 0)
        self.assertEqual(result["missed_deadlines"], 1)
        self.assertEqual(result["sleep_work"], 0)

    def test_earliest_deadline_first(self):
        # One device, two units: the urgent one must go first and both
        # complete; EDF order makes that happen.
        result = simulate(
            [WorkUnit("later", 20, 10, redundancy=1),
             WorkUnit("urgent", 20, 2, redundancy=1)],
            [honest("a")],
            escalate_before=0,
        )
        self.assertEqual(result["completed"], 2)
        self.assertEqual(result["completion_ticks"]["urgent"], 2)


if __name__ == "__main__":
    unittest.main()
