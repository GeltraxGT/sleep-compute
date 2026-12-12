# Sleep Compute Protocol Specification

```
Document:       Sleep Compute SPEC (project specification)
Status:         Experimental — simulation only
Date:           2026-12-12
Authors:        GeltraxGT contributors
```

> **This is an RFC-style project document. It is explicitly NOT an IETF
> document, not an Internet-Draft, and not on any standards track.** The
> section layout borrows RFC conventions for readability only. The binding
> implementation contract for this repository is `CONTRACT.md`; where this
> specification and `CONTRACT.md` disagree, `CONTRACT.md` wins.

## Abstract

Sleep Compute explores whether idle, sleeping devices (phones charging
overnight, laptops with lids closed but plugged in) can execute useful
batch work before their owners wake up. Work is split into units, assigned
redundantly to devices inside their sleep windows, checkpointed so that a
waking device does not destroy progress, verified by comparing results
from independent devices, and escalated to cloud capacity when a deadline
is at risk.

This repository contains a **deterministic simulation** of that idea in
Python (standard library only). It is not a real device fleet, runs no
code on anyone's device, and solves none of the hard trust problems; it
models them so their cost can be measured.

## 1. Terminology

- **Tick**: the discrete time unit of the simulation. All deadlines,
  windows, and speeds are expressed in ticks / steps-per-tick. A tick is
  an abstraction, not a second.
- **Work unit**: a self-contained, deterministic computation with a known
  input seed and a fixed amount of work.
- **Device**: a (simulated) machine that computes only inside declared
  sleep windows.
- **Sleep window**: a half-open interval `[start, end)` of ticks during
  which a device is available. `end` is the owner's wake-up deadline.
- **Checkpoint**: a recorded point of progress from which a unit can
  resume on a different device.
- **Churn**: devices waking (leaving) before finishing assigned work.
- **Escalation**: moving remaining work to cloud capacity to protect a
  deadline.
- **Quorum**: the number of agreeing results required to accept a unit
  as complete.

The key words MUST, MUST NOT, SHOULD, and MAY are used in their ordinary
RFC 2119 sense for describing the simulation's rules.

## 2. Work unit format

A work unit is an immutable record:

| Field        | Type | Meaning                                            |
|--------------|------|----------------------------------------------------|
| `unit_id`    | str  | Unique identifier within a scenario.               |
| `total_work` | int  | Total work, in abstract steps. Must be positive.   |
| `deadline`   | int  | Tick by which the unit must complete.              |
| `redundancy` | int  | Quorum size; default 2. See §5.                    |
| `seed`       | int  | Deterministic input seed; default 0.               |

Requirements:

- A unit's computation MUST be a pure function of `(seed, steps)`: any
  device executing the same unit MUST produce the same intermediate and
  final values. This is what makes verification by comparison possible.
- The reference workload is a hash chain: `compute_hash(seed, steps)`
  returns the deterministic hash value after `steps` steps. The same
  seed and step count always yield the same hash, on any device.
- Units MUST NOT depend on wall-clock time, network access, device
  identity, or unseeded randomness. (In a real system this restricts
  Sleep Compute to deterministic batch jobs — rendering frames, parameter
  sweeps, hashing, search — and excludes interactive or stateful work.)
- Work SHOULD be sized so a single sleep window can plausibly finish it,
  or so checkpoints (§4) make partial progress worth keeping. A unit far
  larger than any window is all migration and no completion.

## 3. Device descriptor

A device is an immutable record:

| Field           | Type                        | Meaning                              |
|-----------------|-----------------------------|--------------------------------------|
| `device_id`     | str                         | Unique identifier.                   |
| `speed`         | int                         | Work steps executed per tick.        |
| `sleep_windows` | tuple of `(start, end)`     | Availability intervals, `[start, end)`. |
| `reliability`   | float in `[0, 1]`           | Probability a finished result is correct. Default 1.0. |

- A device MUST NOT compute outside a sleep window. `end` is the owner's
  wake-up deadline: work must be checkpointed before it, and the device
  is assumed to vanish at `end` without further notice.
- `reliability < 1.0` models faulty or cheating devices: a finished
  result may be wrong, decided by the simulation's seeded RNG. The
  scheduler does not know a device's true reliability in advance; it
  only observes agreeing or disagreeing results.
- A real deployment would additionally need owner consent, battery /
  thermal limits, and a hard guarantee that the device is usable at
  wake-up. The simulation models none of these; see §9.

## 4. Checkpoint protocol

Progress is only worth what survives a wake-up.

- A checkpoint is an immutable record
  `(unit_id, progress, tick, device_id)`, where `progress` is steps
  completed. Checkpoints MUST round-trip through a plain dict form
  (`to_dict()` / `Checkpoint.from_dict(d)`) so they could cross a wire.
- A device MUST checkpoint every `checkpoint_interval` steps of work
  (default 10) and MUST checkpoint before its sleep window ends.
- Progress since the last checkpoint is **lost** when a device wakes and
  counts as **wasted work**. This is the fundamental cost of churn, and
  the reason checkpoint interval is a tuning knob: shorter intervals
  waste less work per wake-up but (in a real system) cost bandwidth and
  storage per checkpoint — a cost this simulation does not charge.
- A checkpoint is a claim, not a proof. A cheating device could report
  progress it never made; §5's result verification catches a wrong final
  answer, but a fabricated intermediate checkpoint is only detected when
  resumed work fails to reproduce the expected hash. Verifying
  intermediate checkpoints (e.g. spot-checking the hash at `progress`)
  is possible precisely because the workload is a deterministic hash
  chain, and a real system SHOULD do it before trusting resumed state.

## 5. Assignment, migration, and verification

### 5.1 Assignment

- A unit is assigned to up to `redundancy` **distinct** devices that are
  currently inside a sleep window. Distinctness matters: two copies on
  one device verify nothing and die together at wake-up.
- Assignment SHOULD respect remaining window length where possible:
  prefer devices whose remaining window can plausibly finish (or
  usefully advance) the unit over devices about to wake.

### 5.2 Migration

- When a device wakes with a unit unfinished, the unit **migrates**: it
  resumes from its latest checkpoint on another sleeping device.
  Migrations are counted; each one implies lost uncheckpointed work
  (§4) and, in a real system, state-transfer cost.
- Migration is normal operation, not an error path. Under high churn
  most units migrate at least once; the benchmark (`bench/`) measures
  how much that costs.

### 5.3 Verification by redundancy / quorum

- A unit completes only when `redundancy` results **agree on the final
  hash**. The quorum equals the redundancy; there is no partial credit
  for a single unconfirmed result when redundancy ≥ 2.
- Verification compares hashes, never trusts a device. A device's say-so
  carries no weight; only agreement between independent executions does.
- Disagreeing results trigger **re-execution** on another device. Wrong
  results count as wasted work, and the devices that produced them are
  not thereby proven malicious — faults and cheating look identical from
  the scheduler's chair.
- With `redundancy = 1`, a single result is accepted **unverified**.
  This is stated plainly because it is the tempting cheap option: it
  halves sleep cost and removes all protection against faulty or
  cheating devices. It is appropriate only when wrong answers are
  harmless or checked elsewhere.
- Redundancy is not free: redundancy 2 means every unit is computed
  twice, so the sleep fleet must supply at least twice the useful work.
  The cost model (§7) only wins if sleeping capacity is much cheaper
  than cloud capacity.

## 6. Deadline and escalation protocol

Deadlines are the product; cheap compute that arrives late is worthless.

- Each unit carries a `deadline` tick. A unit unfinished at its deadline
  counts as a **missed deadline**, whatever it cost.
- At `deadline - escalate_before` ticks (default `escalate_before = 5`),
  if a unit is unfinished and remaining sleep capacity cannot plausibly
  finish it in time, the scheduler MUST **escalate** the remaining work
  to cloud capacity, paying cloud cost, so the deadline is honoured.
- Escalation is the safety valve that makes the whole scheme usable:
  sleep compute is an optimisation layered under a cloud guarantee, not
  a replacement for it. A system that misses deadlines to save money
  has the priorities backwards.
- Escalations are counted and their cloud cost is reported separately
  (`cost_cloud`), so the benchmark can show how often the safety valve
  fires as churn rises. Frequent escalation means the sleep fleet is
  being trusted with work it cannot actually carry.
- `escalate_before` trades money against safety: escalating earlier
  misses fewer deadlines but pays cloud prices for work sleeping devices
  might have finished.

## 7. Cost model

- Sleep work costs `sleep_cost_per_work` per step (default 0.1);
  cloud work costs `cloud_cost_per_work` per step (default 1.0). The
  10× ratio is an assumption, not a measurement — it stands in for
  "the device is already bought, plugged in, and idle", while ignoring
  electricity, battery wear, and owner compensation, all of which a
  real system must pay somehow.
- The baseline is **cloud-only**: every unit's work executed once in the
  cloud (`cloud_only_cost`), assumed to meet every deadline. Sleep
  Compute must beat that total after paying for redundancy, wasted
  work, and escalations — not before.
- Reported metrics include `cost_sleep`, `cost_cloud`, `cost_total`,
  `cloud_only_cost`, `completed`, `missed_deadlines`, `wasted_work`,
  `useful_work`, `migrations`, `checkpoints`, `wrong_results`, and
  `escalations`.
- Wasted work has three sources: uncheckpointed progress lost to churn,
  wrong results from unreliable devices, and (implicitly) the duplicate
  executions redundancy requires. Only the first two are counted as
  `wasted_work`; redundancy is a deliberate purchase of trust.

## 8. Security and trust model

This section discusses threats; the simulation **does not solve them**.

### 8.1 Cheating and faulty devices

A device may return wrong results to collect credit without computing,
or simply be faulty. Defence in the model: redundancy + hash comparison
(§5.3). Limits: agreement proves consistency, not correctness — if all
assigned devices collude or share a bug, the quorum agrees on a wrong
answer. Higher redundancy raises the collusion bar and the cost in
lockstep.

### 8.2 Sybil attacks

One operator presenting as many devices defeats distinct-device
assignment: the "independent" copies land on one machine, which can
agree with itself. The simulation assumes device identities are honest
and distinct. A real system would need identity that is expensive to
forge (hardware attestation, stake, rate-limited enrolment), none of
which is modelled here. Without it, quorum verification is theatre.

### 8.3 Privacy of work on stranger devices

Work sent to a stranger's device is work that stranger can read.
Therefore:

- Only work that is safe to disclose (public data, already-encrypted
  payloads, or computations whose inputs are not sensitive) belongs on
  untrusted devices. Confidential work stays in the cloud.
- The deterministic hash-chain workload leaks nothing because it
  contains nothing; real workloads rarely have that luxury.
- Result privacy cuts the other way too: a device owner may not want
  their machine associated with someone else's computation. Consent,
  transparency about what is running, and an instant opt-out are
  requirements a real deployment cannot skip.
- Checkpoint contents inherit the same exposure: state that migrates
  (§5.2) is state a new stranger can inspect.

### 8.4 Scheduler trust

The scheduler sees every unit, checkpoint, and result, and decides
escalation. A malicious or compromised scheduler can misassign work,
suppress results, or force expensive cloud escalation. The simulation
has one honest scheduler; a real system must decide who runs it and why
anyone trusts them.

### 8.5 Owner-side safety

The device owner's interests outrank the computation: the device MUST
be charged, cool, and responsive at wake-up, and MUST stop the moment
the owner wants it back. The simulation's hard window end is a cartoon
of this requirement.

## 9. Honest limits

- **Simulation, not a real fleet.** No real devices, network, operating
  systems, batteries, or owners are involved. Numbers produced here
  describe the model's behaviour under its assumptions, nothing more.
- Synthetic scenarios (`make_scenario`, benchmark churn levels) are
  invented distributions, labelled synthetic wherever they appear. Real
  sleep patterns, device speeds, and failure rates would differ.
- Costs are abstract units with an assumed 10× sleep/cloud ratio (§7).
  Electricity, wear, compensation, bandwidth, checkpoint storage, and
  scheduler operation are unpriced.
- Trust is discussed, not solved (§8): no Sybil resistance, no
  attestation, no confidentiality mechanism, no payment system.
- The workload is a deterministic hash chain — the friendliest possible
  case for checkpointing and verification. Stateful, non-deterministic,
  or data-heavy jobs would fare worse.
- Determinism is a feature for study (same seed, same outcome) and a
  reminder that real fleets are not deterministic.

## 10. Benchmark methodology

`bench/benchmark.py` compares Sleep Compute against the cloud-only
baseline across churn levels. Each level varies sleep-window length,
windows per device, and the share of unreliable devices, from low churn
(long windows, mostly honest) to extreme churn (short windows, many
unreliable devices), holding unit count, device count, horizon, and
seed fixed. For each level it reports completion, missed deadlines,
costs and saving versus cloud-only, wasted work, migrations,
checkpoints, wrong results, and escalations.

Results are committed only from a real run against the merged core
implementation; until then `bench/results.json` is a clearly labelled
placeholder with no numbers. Fabricated benchmark numbers would defeat
the purpose of the exercise.

## 11. Open questions

- Checkpoint verification cadence: how often must intermediate hashes be
  spot-checked before resumed state can be trusted cheaply?
- Reputation: should devices with a history of agreeing results earn
  lower redundancy, and how is that gamed?
- Pricing: what compensation makes owners enrol, and does the cost
  model survive paying it?
- Deadline admission control: which units should never be offered to
  the sleep fleet at all?
