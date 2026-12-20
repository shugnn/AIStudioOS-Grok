"""m0: minimal executable closed loop wired onto the existing control plane.

No new control plane. This package only adds the pieces the skeleton was missing:
a unified model adapter, a real task decomposer, a six-step worker, an
append-only event ledger, an independent CI check, an independent verifier,
and a single entrypoint that runs the whole chain on a real dog-food task.
"""

__version__ = "0.1.0-m0"
