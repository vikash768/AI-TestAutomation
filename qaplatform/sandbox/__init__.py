"""Tier 3 sandbox harness — disposable, egress-locked environments for active security.

The harness is where the ONE governing condition of Tier 3 lives: intrusive traffic must be
*structurally* unable to reach any non-sandbox origin, and that must be re-proven every run by a
fail-closed canary preflight (see docs/TIER3_ACTIVE_SECURITY_PLAN.md G6). Nothing intrusive runs
unless prove_isolation() succeeds.

This package is host-independent. `DockerSandbox` (runc, dev) proves the orchestration / teardown /
endpoint-discovery / isolation logic on a laptop; a Firecracker/gVisor implementation drops in behind
the same `Sandbox` interface on a clean Linux host for production. No intrusive scanners live here —
the harness only provides containment; the scanners (Phase 3c) run *inside* a proven-isolated Sandbox.
"""
from qaplatform.sandbox.base import (
    EndpointInfo,
    IsolationFailure,
    IsolationProof,
    Sandbox,
    SandboxError,
    SandboxSpec,
    SandboxUnavailable,
)
from qaplatform.sandbox.canary import run_isolation_preflight

__all__ = [
    "Sandbox", "SandboxSpec", "EndpointInfo", "IsolationProof",
    "SandboxError", "IsolationFailure", "SandboxUnavailable",
    "run_isolation_preflight",
]
