"""Sleep Compute: idle devices compute overnight (simulation).

Core API per CONTRACT.md, implemented in :mod:`sleepcompute.core`.
This is a simulation, not a real device fleet; the trust model is
discussed, not solved.  See the core module docstring for the model
and its honest limits.
"""

from .core import (
    Checkpoint,
    Device,
    WorkUnit,
    compute_hash,
    make_scenario,
    simulate,
)

__all__ = [
    "WorkUnit",
    "Device",
    "Checkpoint",
    "compute_hash",
    "simulate",
    "make_scenario",
]
