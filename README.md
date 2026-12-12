# Sleep Compute

Idle devices compute overnight: work units migrate to sleeping devices,
checkpointed, verified by redundancy, wake-up deadlines honoured.

**Live demo:** https://geltraxgt.github.io/sleep-compute/
**Spec:** [SPEC.md](SPEC.md) (RFC-style, not an IETF document)

![Devices dreaming computations](docs/screenshots/dreaming.gif)
![Demo](docs/screenshots/demo.png)

> **Simulation, not a real device fleet.** Synthetic scenarios, seeded and
> deterministic. The trust model — cheating devices, Sybil identities,
> privacy of work running on strangers' devices — is discussed in
> [SPEC.md](SPEC.md), not solved.

## How it works

- A device computes only inside a **sleep window** `[start, end)`; `end`
  is the owner's wake-up deadline.
- Work units are assigned to `redundancy` **distinct** sleeping devices.
- Progress **checkpoints** every 10 steps; uncheckpointed progress is
  lost when a device wakes and counts as wasted work.
- On wake-up, unfinished units **migrate** and resume from the latest
  checkpoint on another sleeping device.
- A unit completes when `redundancy` results **agree on the final hash**
  (quorum verification — no device is trusted). Disagreement triggers
  re-execution elsewhere; wrong results count as wasted work.
  With redundancy 1, a single result is accepted **unverified**.
- Near a deadline, if sleeping capacity cannot plausibly finish a unit,
  the remainder **escalates to the cloud** so the deadline is honoured.

## Benchmark vs cloud-only (real run, seed 42)

60 units, 24 devices, 480-tick night, redundancy 2. Identical unit set at
every churn level; only device windows and reliability vary. Sleep work
costs 0.1/step, cloud 1.0/step. Reproduce: `python3 bench/benchmark.py`
(writes `bench/results.json`).

| churn | done | missed | cost | cloud-only | saving | wasted | migrations | escalations |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| low | 60/60 | 0 | 3,738.6 | 18,332 | **79.6%** | 722 | 14 | 0 |
| medium | 60/60 | 0 | 15,170.2 | 18,332 | 17.3% | 2,637 | 28 | 23 |
| high | 60/60 | 0 | 12,802.7 | 18,332 | 30.2% | 2,056 | 55 | 16 |
| extreme | 60/60 | 0 | 26,597.2 | 18,332 | **−45.1%** | 1,671 | 89 | 44 |

Honest reading: long sleep windows are nearly free compute — 79.6% saving
with zero cloud escalations. But churn kills it. At extreme churn (15–45
tick windows, 35% unreliable devices) sleep compute costs **45% more than
cloud-only**: deadlines force 44 of 60 units to escalate, and the cloud
finishes work the fleet already paid to start. Every deadline was still
met at every level — escalation buys reliability, and at high churn you
pay for both. Medium churn saving less than high is escalation timing,
not a trend to extrapolate. Cost figures are model assumptions
(0.1 vs 1.0 per step), not measured prices.

## Quickstart

```bash
git clone https://github.com/GeltraxGT/sleep-compute.git
cd sleep-compute
python3 -m unittest discover -s tests   # 92 tests
./bin/sleepcompute demo
./bin/sleepcompute bench
```

Python 3.10+, standard library only.

## Honest limits

- Simulation with synthetic scenarios; no real devices, network, or
  workloads. Window patterns and reliability are invented.
- Wrong results are independent corruption. Colluding devices returning
  identical wrong hashes could form a quorum in reality — not modelled.
- Migrated executions trust the checkpoint they resume from; checkpoint
  integrity/privacy on stranger devices is discussed, not solved.
- Redundancy 1 accepts results unverified.
- Escalation plausibility is an optimistic bound decided once, so
  plausible-but-failed units can still miss deadlines (none did in the
  benchmark; the mechanism is tested).
- Owner safety (battery, heat, consent, compensation) is a protocol
  requirement in the spec, not implemented anywhere.

## Future work

Signed checkpoints, spot-check verification tiers, learned window
prediction, privacy-preserving work units (encrypted/homomorphic),
owner compensation accounting, second implementation against SPEC.md.

MIT licensed. Part of the crazy-concepts series.
