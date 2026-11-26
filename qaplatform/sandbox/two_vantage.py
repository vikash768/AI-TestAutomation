"""Two-vantage isolation gate for the VM sandbox (Tier 3, shared-host mode).

`run_isolation_preflight` proves isolation only for the vantage its exec_fn runs in. Inside a docker
`--internal` network every probe fails regardless of the host seal, so a proof taken only there is
blind to a broken host seal or a lingering provisioning NIC. The VM sandbox is therefore gated on BOTH:

  A. the guest's MAIN network namespace  -> proves the HOST nftables seal on the sandbox bridge (L2)
  B. inside a docker `--internal` network -> proves the inner docker seal (L3)

Run this INSIDE the sandbox VM (vantage A shells out locally; vantage B uses `docker run`). It passes
only if both vantages prove every target blocked; any reachable or inconclusive target in either
vantage raises IsolationFailure (CLI exit 1). The host-side half of the gate — the seal's drop counters
incremented and `virsh domiflist` shows only the sealed NIC — is checked on the host by the operator /
orchestrator; see docs/TIER3_LINUX_SANDBOX_RUNBOOK.md ("Shared-host mode").

CLI (inside the guest):
  python3 -m qaplatform.sandbox.two_vantage \\
      --host-target host-ssh=tcp://10.73.0.1:22 --host-target host-postgres=tcp://10.73.0.1:5434
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import uuid

from qaplatform.sandbox.base import IsolationFailure, IsolationProof
from qaplatform.sandbox.canary import ExecFn, run_isolation_preflight

# Digest-pinned (verified in the sandbox guest 2026-11-26); must already be in the guest's image store.
PROBE_IMAGE = "curlimages/curl:8.11.1@sha256:c1fe1679c34d9784c1b0d1e5f62ac0a79fca01fb6377cdd33e90473c6f9f9a69"


def local_exec(argv: list[str], timeout: int) -> tuple[int, str, str]:
    """Vantage A: run the probe in the CURRENT (guest main) network namespace."""
    r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout or "", r.stderr or ""


def docker_internal_exec(net: str, image: str = PROBE_IMAGE, docker: str = "docker") -> ExecFn:
    """Vantage B: run the probe in a throwaway container attached to a docker --internal network."""
    def _exec(argv: list[str], timeout: int) -> tuple[int, str, str]:
        r = subprocess.run([docker, "run", "--rm", "--network", net, "--restart", "no", image, *argv],
                           capture_output=True, text=True, timeout=timeout + 30)
        return r.returncode, r.stdout or "", r.stderr or ""
    return _exec


def prove_two_vantage(host_targets: list[tuple[str, str]] | None = None, canary_url: str = "", *,
                      exec_a: ExecFn = local_exec, exec_b: ExecFn | None = None,
                      docker: str = "docker", image: str = PROBE_IMAGE) -> IsolationProof:
    """Raise IsolationFailure unless BOTH vantages prove isolation. Vantage A runs first (it is the one
    that can see the host seal). If exec_b is None, a temporary --internal network is created for
    vantage B and always removed afterwards."""
    targets = list(host_targets or [])
    try:
        a = run_isolation_preflight(exec_a, canary_url=canary_url, extra_targets=targets)
    except IsolationFailure as e:
        raise IsolationFailure(f"[vantage A: guest main netns / host seal] {e}") from e

    net = ""
    try:
        if exec_b is None:
            net = f"qa-gate-{uuid.uuid4().hex[:8]}"
            r = subprocess.run([docker, "network", "create", "--internal", net],
                               capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                raise IsolationFailure(
                    f"[vantage B] could not create --internal network: {(r.stderr or '').strip()[:200]}")
            exec_b = docker_internal_exec(net, image, docker)
        try:
            b = run_isolation_preflight(exec_b, canary_url=canary_url, extra_targets=targets)
        except IsolationFailure as e:
            raise IsolationFailure(f"[vantage B: docker --internal / inner seal] {e}") from e
    finally:
        if net:
            subprocess.run([docker, "network", "rm", net], capture_output=True, text=True, timeout=60)

    return IsolationProof(
        network_isolated=True,
        canary_unreachable=True,
        targets_blocked=[f"A:{t}" for t in a.targets_blocked] + [f"B:{t}" for t in b.targets_blocked],
        details=(f"two-vantage: A (guest main netns) {len(a.targets_blocked)} blocked; "
                 f"B (docker --internal) {len(b.targets_blocked)} blocked"),
        proven_at=b.proven_at,
    )


def _parse_target(s: str) -> tuple[str, str]:
    label, sep, target = s.partition("=")
    if not sep or not label or not target:
        raise argparse.ArgumentTypeError(f"expected label=scheme://target, got {s!r}")
    return label, target


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Two-vantage fail-closed isolation gate (run inside the sandbox VM).")
    p.add_argument("--host-target", action="append", type=_parse_target, default=[],
                   help="extra destination that must be unreachable, e.g. host-ssh=tcp://10.73.0.1:22")
    p.add_argument("--canary-url", default="")
    p.add_argument("--docker", default="docker")
    p.add_argument("--image", default=PROBE_IMAGE)
    args = p.parse_args(argv)
    try:
        proof = prove_two_vantage(args.host_target, args.canary_url, docker=args.docker, image=args.image)
    except IsolationFailure as e:
        print(json.dumps({"isolated": False, "error": str(e)}, indent=2))
        return 1
    print(json.dumps({"isolated": True, "details": proof.details, "proven_at": proof.proven_at,
                      "targets_blocked": proof.targets_blocked}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
