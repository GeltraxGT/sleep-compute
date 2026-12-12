"""Sleep Compute core simulation (Slice A).

Idle devices compute overnight: work units are assigned to sleeping
devices, checkpointed, verified by redundancy, and escalated to cloud
before their deadline when sleep capacity cannot plausibly finish them.

Honest limits (stated in CONTRACT.md and repeated here): this is a
*simulation*, not a real device fleet.  There is no networking, no real
device, and no solved trust model.  In particular:

* ``reliability`` is simulator ground truth.  The scheduler never reads
  it: assignment cannot tell an honest device from a faulty/cheating
  one, exactly as in a real fleet.  It is used only to decide, with a
  seeded RNG, whether a finished result is correct.
* Wrong results are modelled as *independent* corruption: each wrong
  result carries a hash unique to (unit, device, attempt), so two wrong
  results never agree with each other.  Colluding devices returning an
  identical wrong hash could form a quorum in reality; that attack is
  not modelled and the trust problem is discussed, not solved.
* A migrated execution resumes from a checkpoint written by another
  device, so it trusts that checkpoint's progress.  Verification
  independence is therefore weaker than "redundancy fully independent
  executions" whenever migration happens.
* ``wrong_results`` / ``wasted_work`` are simulator ground truth.  With
  ``redundancy=1`` a wrong result is accepted unverified (the system
  cannot know), yet it is still counted in ``wrong_results`` so a
  benchmark cannot hide it.
* Cloud is trusted: an escalated unit is completed by cloud execution
  (possibly several replica executions, waiving the distinct-device
  rule) in time for its deadline.  Cloud duration inside the
  ``escalate_before`` buffer is not modelled tick by tick.
* All units are available at tick 0; there are no arrival times.

Checkpoint / wake semantics: progress checkpoints every
``checkpoint_interval`` steps of work.  Checkpoints can only be written
inside a sleep window, i.e. always before the window ends; progress
made since the last checkpoint is *uncheckpointed* and is lost when the
device wakes (churn), counting as wasted work.  The execution then
migrates and resumes from its latest checkpoint on another sleeping
device.  (A planned-wake checkpoint that saved everything would make
wasted-on-wake identically zero and would not model churn at all, so
the remainder-loss model is the one implemented; see the PR notes.)

Cost model: every step actually performed on a sleep device is billed
at ``sleep_cost_per_work`` -- including replicas, wrong results, and
uncheckpointed progress later lost.  Cloud steps are billed at
``cloud_cost_per_work``.  ``cloud_only_cost`` is the honest baseline of
one trusted cloud execution per unit
(``sum(total_work) * cloud_cost_per_work``), *without* redundancy,
because a trusted cloud does not need replica verification.

Deterministic given ``seed``: no wall-clock, no network, no
``hash()`` (which is salted per process), stdlib only.
"""

from __future__ import annotations

import hashlib
import random
from collections import Counter
from dataclasses import dataclass, field

__all__ = [
    "WorkUnit",
    "Device",
    "Checkpoint",
    "compute_hash",
    "simulate",
    "make_scenario",
]


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkUnit:
    """A unit of work.  ``total_work`` is in abstract steps and
    ``deadline`` is a tick: the unit must complete by that tick."""

    unit_id: str
    total_work: int
    deadline: int
    redundancy: int = 2
    seed: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.unit_id, str) or not self.unit_id:
            raise ValueError("unit_id must be a non-empty string")
        if self.total_work < 0:
            raise ValueError("total_work must be >= 0")
        if self.deadline < 0:
            raise ValueError("deadline must be >= 0")
        if self.redundancy < 1:
            raise ValueError("redundancy must be >= 1")


@dataclass(frozen=True)
class Device:
    """A device that computes only inside a sleep window ``[start, end)``.

    ``end`` is the owner's wake-up deadline: work must be checkpointed
    before it, and uncheckpointed progress is lost at wake.
    ``speed`` is work steps per tick.  ``reliability`` in [0, 1] is the
    probability a finished result is correct (1.0 honest; lower means
    faulty/cheating results are possible, decided by seeded RNG).
    """

    device_id: str
    speed: int
    sleep_windows: tuple[tuple[int, int], ...]
    reliability: float = 1.0

    def __post_init__(self) -> None:
        if not isinstance(self.device_id, str) or not self.device_id:
            raise ValueError("device_id must be a non-empty string")
        if self.speed < 0:
            raise ValueError("speed must be >= 0")
        windows = tuple((int(start), int(end)) for start, end in self.sleep_windows)
        for start, end in windows:
            if start < 0:
                raise ValueError("sleep window start must be >= 0")
            if end <= start:
                raise ValueError("sleep window end must be > start")
        object.__setattr__(self, "sleep_windows", windows)
        if not 0.0 <= self.reliability <= 1.0:
            raise ValueError("reliability must be in [0, 1]")
        object.__setattr__(self, "reliability", float(self.reliability))


@dataclass(frozen=True)
class Checkpoint:
    """Checkpointed progress of one execution of a unit."""

    unit_id: str
    progress: int
    tick: int
    device_id: str

    def __post_init__(self) -> None:
        if self.progress < 0:
            raise ValueError("progress must be >= 0")
        if self.tick < 0:
            raise ValueError("tick must be >= 0")

    def to_dict(self) -> dict:
        return {
            "unit_id": self.unit_id,
            "progress": self.progress,
            "tick": self.tick,
            "device_id": self.device_id,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Checkpoint":
        try:
            return cls(
                unit_id=str(d["unit_id"]),
                progress=int(d["progress"]),
                tick=int(d["tick"]),
                device_id=str(d["device_id"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid checkpoint dict: {d!r}") from exc


# ---------------------------------------------------------------------------
# Hash chain
# ---------------------------------------------------------------------------


def compute_hash(seed: int, steps: int) -> str:
    """Deterministic hash-chain value after ``steps`` steps from ``seed``.

    Same seed + steps always yields the same hash, on any run or
    machine, so redundancy verification compares hashes and never has
    to trust a device's word.  ``steps=0`` is the initial value.
    """
    if steps < 0:
        raise ValueError("steps must be >= 0")
    state = hashlib.sha256(f"sleepcompute:{seed}".encode("utf-8")).digest()
    for i in range(steps):
        state = hashlib.sha256(state + i.to_bytes(8, "little")).digest()
    return state.hex()


def _wrong_hash(unit: WorkUnit, device_id: str, attempt: int, correct: str) -> str:
    """A wrong result hash, unique to (unit, device, attempt).

    Independent corruption: two wrong results do not agree with each
    other, so they cannot form a quorum among themselves.
    """
    digest = hashlib.sha256(
        f"sleepcompute-wrong:{unit.unit_id}:{device_id}:{attempt}".encode("utf-8")
    ).digest()
    corrupted_seed = unit.seed ^ int.from_bytes(digest[:8], "little")
    result = compute_hash(corrupted_seed, unit.total_work)
    if result == correct:  # astronomically unlikely; keep the invariant
        result = compute_hash(corrupted_seed ^ 1, unit.total_work)
    return result


# ---------------------------------------------------------------------------
# Internal simulation state
# ---------------------------------------------------------------------------


@dataclass
class _Execution:
    """One replica execution of a unit (may migrate between devices)."""

    attempt: int
    progress: int = 0
    checkpointed: int = 0
    device_id: str | None = None
    last_device_id: str | None = None
    checkpoint: Checkpoint | None = None


@dataclass
class _UnitState:
    unit: WorkUnit
    status: str = "pending"  # pending | completed | missed
    active: list[_Execution] = field(default_factory=list)
    hash_counts: Counter = field(default_factory=Counter)
    submitted_device_ids: set = field(default_factory=set)
    correct_count: int = 0
    attempts: int = 0
    escalated: bool = False
    unverified: bool = False
    completion_tick: int | None = None

    @property
    def desired_active(self) -> int:
        """Executions that should be running concurrently.

        Quorum is ``redundancy`` agreeing hashes, so once the leading
        hash has ``k`` votes only ``redundancy - k`` more executions
        are needed.  After a disagreement (e.g. one correct, one
        wrong, redundancy 2) this asks for exactly one re-execution.
        """
        leading = max(self.hash_counts.values(), default=0)
        return max(0, self.unit.redundancy - leading)


def _in_window(device: Device, tick: int) -> bool:
    return any(start <= tick < end for start, end in device.sleep_windows)


def _remaining_window_ticks(device: Device, tick: int, cap_tick: int) -> int:
    """Ticks from ``tick`` until the current window ends (capped)."""
    ends = [end for start, end in device.sleep_windows if start <= tick < end]
    if not ends:
        return 0
    return max(0, min(max(ends), cap_tick) - tick)


def _window_overlap_ticks(device: Device, lo: int, hi: int) -> int:
    """Ticks of ``[lo, hi)`` covered by the device's windows (merged)."""
    total = 0
    merged_lo: int | None = None
    merged_hi: int | None = None
    for start, end in sorted(device.sleep_windows):
        start, end = max(start, lo), min(end, hi)
        if end <= start:
            continue
        if merged_lo is None:
            merged_lo, merged_hi = start, end
        elif start <= merged_hi:  # type: ignore[operator]
            merged_hi = max(merged_hi, end)  # type: ignore[arg-type]
        else:
            total += merged_hi - merged_lo  # type: ignore[operator]
            merged_lo, merged_hi = start, end
    if merged_lo is not None:
        total += merged_hi - merged_lo  # type: ignore[operator]
    return total


def _checkpointable_progress(
    execution: _Execution, device: Device, ticks: int, total_work: int, interval: int
) -> int:
    """Checkpointed progress reachable if assigned to ``device`` now.

    Used only to rank candidate devices: a device that will wake before
    the next checkpoint would waste all the work it does, so prefer one
    that can at least reach a checkpoint (or finish).
    """
    progress = execution.progress
    checkpointed = execution.checkpointed
    # Windows are normally a few hundred ticks; cap the exact walk and
    # fall back to an optimistic estimate for absurd horizons.
    for _ in range(min(ticks, 2000)):
        if progress >= total_work:
            break
        progress += min(device.speed, total_work - progress)
        if progress - checkpointed >= interval:
            checkpointed = progress
    if ticks > 2000 and progress < total_work:
        checkpointed = max(checkpointed, progress)
    return checkpointed


# ---------------------------------------------------------------------------
# Simulation
# ---------------------------------------------------------------------------


def simulate(
    units,
    devices,
    *,
    seed: int = 42,
    cloud_cost_per_work: float = 1.0,
    sleep_cost_per_work: float = 0.1,
    checkpoint_interval: int = 10,
    escalate_before: int = 5,
) -> dict:
    """Tick simulation of sleep compute.  See module docstring for the
    model, cost accounting, and honest limits.

    Rules implemented (CONTRACT.md):
    * A unit is assigned to up to ``redundancy`` distinct devices that
      are inside a sleep window; assignment prefers a device whose
      remaining window can finish the execution (best fit), otherwise
      the device that can reach the furthest checkpoint.
    * Progress checkpoints every ``checkpoint_interval`` steps;
      uncheckpointed progress is lost on wake and counts as wasted.
    * On wake, unfinished executions migrate and resume from their
      latest checkpoint on another sleeping device (counted).
    * A unit completes when ``redundancy`` results agree on the final
      hash (quorum = redundancy; redundancy=1 accepts a single result
      unverified).  Disagreement triggers re-execution from scratch on
      another device -- a verifying execution must not resume from a
      checkpoint it is meant to check.  Wrong results count as wasted.
    * At tick ``deadline - escalate_before`` (tick 0 if that is in the
      past; never if ``escalate_before == 0``), a unit that sleep
      capacity cannot plausibly finish is escalated to cloud, which
      completes it by its deadline at cloud cost.  Plausibility is an
      optimistic upper bound: aggregate remaining window capacity and
      the best single-device chain, ignoring contention with other
      units and future wrong results.  A unit judged plausible that
      then fails (churn, wrong results, contention) misses its
      deadline -- that is what ``missed_deadlines`` measures.
    * Units still unfinished at ``deadline`` count as missed.

    Returns a JSON-serialisable dict with at least ``completed``,
    ``missed_deadlines``, ``total_units``, ``cost_sleep``,
    ``cost_cloud``, ``cost_total``, ``cloud_only_cost``,
    ``wasted_work``, ``useful_work``, ``migrations``, ``checkpoints``,
    ``wrong_results`` and ``escalations``, plus per-unit detail lists.
    ``useful_work`` is the unique work of completed units
    (``sum(total_work)`` over completed units, replicas not counted).
    """
    units = list(units)
    devices = list(devices)
    if checkpoint_interval < 1:
        raise ValueError("checkpoint_interval must be >= 1")
    if escalate_before < 0:
        raise ValueError("escalate_before must be >= 0")
    if cloud_cost_per_work < 0 or sleep_cost_per_work < 0:
        raise ValueError("costs must be >= 0")
    if len({u.unit_id for u in units}) != len(units):
        raise ValueError("duplicate unit_id")
    if len({d.device_id for d in devices}) != len(devices):
        raise ValueError("duplicate device_id")

    rng = random.Random(seed)
    device_by_id = {d.device_id: d for d in devices}
    states = [_UnitState(unit=u) for u in units]
    # Earliest-deadline-first scheduling, unit_id tie-break: fully
    # deterministic regardless of input order.
    states.sort(key=lambda s: (s.unit.deadline, s.unit.unit_id))

    sleep_steps = 0
    cloud_steps = 0
    wasted_work = 0
    migrations = 0
    checkpoints = 0
    wrong_results = 0
    escalations = 0

    # Zero-work units need no device and no verification.
    for state in states:
        if state.unit.total_work == 0:
            state.status = "completed"
            state.completion_tick = 0

    def plausibly_finishable(state: _UnitState, tick: int) -> bool:
        unit = state.unit
        needed_new = max(0, state.desired_active - len(state.active))
        remaining = [unit.total_work - ex.checkpointed for ex in state.active]
        remaining += [unit.total_work] * needed_new
        if not remaining:
            return True
        # Devices that already submitted a result for this unit cannot
        # supply another replica (distinct-device rule).
        eligible = [
            d
            for d in devices
            if d.speed > 0 and d.device_id not in state.submitted_device_ids
        ]
        total_capacity = sum(
            d.speed * _window_overlap_ticks(d, tick, unit.deadline) for d in eligible
        )
        if sum(remaining) > total_capacity:
            return False
        # A single execution is sequential: it cannot use parallel
        # devices, only the best chain of windows over time.
        span = unit.deadline - tick
        if span > 5000:
            best_chain = max((d.speed for d in eligible), default=0) * span
        else:
            best_chain = sum(
                max((d.speed for d in eligible if _in_window(d, t)), default=0)
                for t in range(tick, unit.deadline)
            )
        if any(r > best_chain for r in remaining):
            return False
        # New executions need distinct devices that have not submitted
        # a result and are not already running this unit.
        if needed_new:
            busy_with_unit = {
                ex.device_id for ex in state.active if ex.device_id is not None
            }
            fresh = [
                d
                for d in eligible
                if d.device_id not in busy_with_unit
                and _window_overlap_ticks(d, tick, unit.deadline) > 0
            ]
            if len(fresh) < needed_new:
                return False
        return True

    def escalate(state: _UnitState) -> None:
        nonlocal cloud_steps, escalations, checkpoints
        unit = state.unit
        # Cloud is trusted, so it must supply enough correct results to
        # reach quorum given the correct results already submitted.
        # It resumes active executions from a graceful handoff
        # checkpoint (planned, so no uncheckpointed progress is lost),
        # cheapest first, and executes any remainder from scratch.
        needed = unit.redundancy - state.correct_count
        active_by_remaining = sorted(
            state.active, key=lambda ex: unit.total_work - ex.progress
        )
        for ex in state.active:
            if ex.progress > ex.checkpointed:
                ex.checkpointed = ex.progress
                ex.checkpoint = Checkpoint(
                    unit.unit_id, ex.progress, unit.deadline, ex.device_id or "cloud"
                )
                checkpoints += 1
        for i in range(max(0, needed)):
            if i < len(active_by_remaining):
                cloud_steps += unit.total_work - active_by_remaining[i].progress
            else:
                cloud_steps += unit.total_work
        state.active = []
        state.status = "completed"
        state.escalated = True
        state.completion_tick = unit.deadline
        escalations += 1

    max_deadline = max((u.deadline for u in units), default=0)
    for tick in range(max_deadline + 1):
        if all(s.status != "pending" for s in states):
            break

        # 1. Deadline escalation decision point.
        if escalate_before > 0:
            for state in states:
                if state.status != "pending" or state.unit.deadline == 0:
                    continue
                decision_tick = max(0, state.unit.deadline - escalate_before)
                if tick == decision_tick and not plausibly_finishable(state, tick):
                    escalate(state)

        # 2. Missed deadlines: unfinished at the deadline tick.
        for state in states:
            if state.status == "pending" and state.unit.deadline == tick:
                for ex in state.active:
                    wasted_work += ex.progress - ex.checkpointed
                state.active = []
                state.status = "missed"

        if all(s.status != "pending" for s in states):
            break

        # 3. Detach executions whose device has woken (window ended).
        for state in states:
            if state.status != "pending":
                continue
            for ex in state.active:
                if ex.device_id is not None and not _in_window(
                    device_by_id[ex.device_id], tick
                ):
                    wasted_work += ex.progress - ex.checkpointed
                    ex.progress = ex.checkpointed
                    ex.last_device_id = ex.device_id
                    ex.device_id = None

        # 4. Create executions up to the desired concurrency, then
        #    assign unassigned executions to sleeping devices.
        busy: set[str] = {
            ex.device_id
            for s in states
            if s.status == "pending"
            for ex in s.active
            if ex.device_id is not None
        }
        for state in states:
            if state.status != "pending":
                continue
            while len(state.active) < state.desired_active:
                state.attempts += 1
                state.active.append(_Execution(attempt=state.attempts))
            unit = state.unit
            for ex in sorted(state.active, key=lambda e: e.attempt):
                if ex.device_id is not None:
                    continue
                used_by_unit = {
                    e.device_id for e in state.active if e.device_id is not None
                }
                candidates = []
                for device in devices:
                    if (
                        device.speed == 0
                        or device.device_id in busy
                        or device.device_id in used_by_unit
                        or device.device_id in state.submitted_device_ids
                        or not _in_window(device, tick)
                    ):
                        continue
                    ticks_left = _remaining_window_ticks(device, tick, unit.deadline)
                    capacity = device.speed * ticks_left
                    candidates.append((device, ticks_left, capacity))
                if not candidates:
                    continue
                remaining_work = unit.total_work - ex.progress
                sufficient = [c for c in candidates if c[2] >= remaining_work]
                if sufficient:
                    # Best fit: smallest sufficient remaining window,
                    # preserving long-window devices for bigger units.
                    device, _, _ = min(
                        sufficient, key=lambda c: (c[2], c[0].device_id)
                    )
                else:
                    # Cannot finish in any window: maximise the
                    # checkpointed progress reachable before wake.
                    # Sorting by device_id first makes max() break
                    # exact ties deterministically (first maximal).
                    candidates.sort(key=lambda c: c[0].device_id)
                    device, _, _ = max(
                        candidates,
                        key=lambda c: (
                            _checkpointable_progress(
                                ex, c[0], c[1], unit.total_work, checkpoint_interval
                            ),
                            c[2],
                            c[0].speed,
                        ),
                    )
                if ex.last_device_id is not None and ex.last_device_id != device.device_id:
                    migrations += 1
                ex.device_id = device.device_id
                busy.add(device.device_id)

        # 5. Work for one tick.  Submissions are collected and applied
        #    after every assigned execution has worked, so replicas
        #    finishing in the same tick all count.
        submissions: list[tuple[_UnitState, _Execution, Device]] = []
        assigned = [
            (state, ex)
            for state in states
            if state.status == "pending"
            for ex in state.active
            if ex.device_id is not None
        ]
        assigned.sort(
            key=lambda pair: (
                pair[0].unit.deadline,
                pair[0].unit.unit_id,
                pair[1].device_id,
            )
        )
        for state, ex in assigned:
            device = device_by_id[ex.device_id]  # type: ignore[index]
            step = min(device.speed, state.unit.total_work - ex.progress)
            ex.progress += step
            sleep_steps += step
            if ex.progress >= state.unit.total_work:
                submissions.append((state, ex, device))
            elif ex.progress - ex.checkpointed >= checkpoint_interval:
                ex.checkpointed = ex.progress
                ex.checkpoint = Checkpoint(
                    state.unit.unit_id, ex.progress, tick + 1, device.device_id
                )
                checkpoints += 1

        for state, ex, device in submissions:
            if ex in state.active:
                state.active.remove(ex)
            state.submitted_device_ids.add(device.device_id)
            correct_hash = compute_hash(state.unit.seed, state.unit.total_work)
            # Draw unconditionally so the RNG stream depends only on
            # the deterministic submission order, not on reliability.
            is_correct = rng.random() < device.reliability
            if is_correct:
                result_hash = correct_hash
                state.correct_count += 1
            else:
                result_hash = _wrong_hash(
                    state.unit, device.device_id, ex.attempt, correct_hash
                )
                wrong_results += 1
                wasted_work += state.unit.total_work
            state.hash_counts[result_hash] += 1
            if (
                state.status == "pending"
                and state.hash_counts[result_hash] >= state.unit.redundancy
            ):
                state.status = "completed"
                state.completion_tick = tick + 1
                state.unverified = state.unit.redundancy == 1
                for other in state.active:
                    wasted_work += other.progress - other.checkpointed
                state.active = []

        # 6. Wake at end of tick: uncheckpointed progress is lost.
        for state in states:
            if state.status != "pending":
                continue
            for ex in state.active:
                if ex.device_id is not None and not _in_window(
                    device_by_id[ex.device_id], tick + 1
                ):
                    wasted_work += ex.progress - ex.checkpointed
                    ex.progress = ex.checkpointed
                    ex.last_device_id = ex.device_id
                    ex.device_id = None

    # Anything still pending (should not happen: the loop runs to the
    # latest deadline) counts as missed rather than vanishing.
    for state in states:
        if state.status == "pending":
            state.status = "missed"
            state.active = []

    completed_states = [s for s in states if s.status == "completed"]
    missed_states = [s for s in states if s.status == "missed"]
    cost_sleep = sleep_steps * sleep_cost_per_work
    cost_cloud = cloud_steps * cloud_cost_per_work
    return {
        "completed": len(completed_states),
        "missed_deadlines": len(missed_states),
        "total_units": len(units),
        "cost_sleep": cost_sleep,
        "cost_cloud": cost_cloud,
        "cost_total": cost_sleep + cost_cloud,
        "cloud_only_cost": sum(u.total_work for u in units) * cloud_cost_per_work,
        "wasted_work": wasted_work,
        "useful_work": sum(s.unit.total_work for s in completed_states),
        "migrations": migrations,
        "checkpoints": checkpoints,
        "wrong_results": wrong_results,
        "escalations": escalations,
        # Extra detail (JSON-serialisable) for CLI/bench/demo slices.
        "sleep_work": sleep_steps,
        "cloud_work": cloud_steps,
        "unverified_completions": sum(1 for s in completed_states if s.unverified),
        "completed_units": sorted(s.unit.unit_id for s in completed_states),
        "missed_units": sorted(s.unit.unit_id for s in missed_states),
        "escalated_units": sorted(s.unit.unit_id for s in states if s.escalated),
        "completion_ticks": {
            s.unit.unit_id: s.completion_tick
            for s in completed_states
            if s.completion_tick is not None
        },
    }


# ---------------------------------------------------------------------------
# Synthetic scenario
# ---------------------------------------------------------------------------


def make_scenario(
    seed: int = 42, n_units: int = 60, n_devices: int = 24, horizon: int = 480
) -> tuple[list[WorkUnit], list[Device]]:
    """Deterministic synthetic overnight scenario (labelled synthetic).

    Devices have 1-2 sleep windows inside the horizon, varied speeds,
    and a minority with reliability < 1.  Units have varied work,
    deadlines in the second half of the horizon, and redundancy mostly
    2 (some 1, some 3).  This is invented data for simulation and
    benchmarking; it is not measured from any real fleet.
    """
    if n_units < 0 or n_devices < 0:
        raise ValueError("n_units and n_devices must be >= 0")
    if horizon < 8:
        raise ValueError("horizon must be >= 8")
    rng = random.Random(seed)

    devices: list[Device] = []
    for i in range(n_devices):
        speed = rng.choice([4, 6, 8, 10, 12, 16])
        start = rng.randint(0, horizon // 3)
        length = rng.randint(horizon // 6, horizon // 3)
        end = min(horizon, start + length)
        windows: list[tuple[int, int]] = [(start, end)]
        if rng.random() < 0.4:
            start2 = end + rng.randint(10, max(11, horizon // 8))
            if start2 < horizon - 10:
                end2 = min(horizon, start2 + rng.randint(horizon // 6, horizon // 3))
                if end2 > start2:
                    windows.append((start2, end2))
        # A minority (~20%) are faulty/cheating; the rest are honest.
        reliability = rng.choice([0.5, 0.7, 0.85]) if rng.random() < 0.2 else 1.0
        devices.append(
            Device(
                device_id=f"device-{i:02d}",
                speed=speed,
                sleep_windows=tuple(windows),
                reliability=reliability,
            )
        )

    units: list[WorkUnit] = []
    for i in range(n_units):
        units.append(
            WorkUnit(
                unit_id=f"unit-{i:02d}",
                total_work=rng.randint(40, 240),
                deadline=rng.randint(horizon // 2, horizon),
                redundancy=rng.choices([1, 2, 3], weights=[1, 6, 1])[0],
                seed=rng.randint(0, 1_000_000),
            )
        )
    return units, devices
