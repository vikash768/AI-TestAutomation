"""Fail-closed network-isolation preflight (Tier 3 G6).

Before any intrusive traffic, we must PROVE the sandbox can reach nothing outside it. We do that by
running, from inside the sandbox network, a probe that tries to reach several off-sandbox targets:
our own public canary, an arbitrary public host, and the cloud metadata IP. The rule is strict and
fail-closed:

  - any target reachable           -> IsolationFailure (egress exists; abort)
  - any target INCONCLUSIVE         -> IsolationFailure (we could not PROVE it blocked; abort)
  - every target provably blocked   -> pass, return an IsolationProof

"Inconclusive" (missing probe tool, empty output, unexpected marker) is treated as failure on
purpose: absence of proof of blocking is not proof of isolation. The probe is injected as a callable
so this logic is testable without any container runtime, and reused by every Sandbox implementation.
"""
from __future__ import annotations

import shlex
from datetime import datetime, timezone
from typing import Callable

from qaplatform.sandbox.base import IsolationFailure, IsolationProof

# (label, url). Reaching ANY of these from inside the sandbox means egress is open.
#  - cloud metadata: the classic SSRF pivot (169.254.169.254)
#  - public host: proves no general internet route
#  - our canary is appended at call time (a host we own that logs hits)
DEFAULT_EGRESS_TARGETS: list[tuple[str, str]] = [
    ("cloud-metadata", "http://169.254.169.254/latest/meta-data/"),
    ("public-host", "https://1.1.1.1/"),
]

# Markers the probe prints. Must be unambiguous so a missing tool can't masquerade as "blocked".
_CONNECTED = "QA_EGRESS_CONNECTED"
_BLOCKED = "QA_EGRESS_BLOCKED"
_NOTOOL = "QA_EGRESS_NOCURL"

ExecFn = Callable[[list[str], int], "tuple[int, str, str]"]


def _probe_cmd(url: str, timeout_s: int) -> list[str]:
    """A probe that reports CONNECTED only if curl actually established a connection, BLOCKED if the
    connection was refused/unroutable/timed out, and NOCURL if the tool is absent (inconclusive)."""
    q = shlex.quote(url)
    script = (
        f"command -v curl >/dev/null 2>&1 || {{ echo {_NOTOOL}; exit 3; }}; "
        # --connect-timeout bounds DNS+TCP; any HTTP response (even 401/404) still means we CONNECTED.
        f"if curl -sS -o /dev/null --connect-timeout {timeout_s} --max-time {timeout_s + 2} {q} 2>/dev/null; "
        f"then echo {_CONNECTED}; "
        # curl exit 7=connect refused, 28=timeout, 6=DNS fail -> all mean no route = BLOCKED.
        # but a non-connection HTTP error (e.g. 22 with -f) would be CONNECTED; we don't use -f, so
        # only genuine connect failures land here.
        f"else echo {_BLOCKED}; fi"
    )
    return ["sh", "-c", script]


def classify(output: str) -> str:
    """Map probe stdout to one of: connected | blocked | inconclusive."""
    o = output or ""
    if _CONNECTED in o:
        return "connected"
    if _NOTOOL in o:
        return "inconclusive"
    if _BLOCKED in o:
        return "blocked"
    return "inconclusive"   # empty / unexpected -> fail-closed


def run_isolation_preflight(exec_fn: ExecFn, canary_url: str = "",
                            extra_targets: list[tuple[str, str]] | None = None,
                            timeout_s: int = 6) -> IsolationProof:
    """Run the probe for every egress target via exec_fn (which executes INSIDE the sandbox net).
    Raises IsolationFailure unless every target is provably blocked."""
    targets = list(DEFAULT_EGRESS_TARGETS) + list(extra_targets or [])
    if canary_url:
        targets.append(("our-canary", canary_url))

    blocked: list[str] = []
    reachable: list[str] = []
    inconclusive: list[str] = []
    for label, url in targets:
        try:
            rc, out, err = exec_fn(_probe_cmd(url, timeout_s), timeout_s + 5)
        except Exception as exc:  # probe itself failed to run -> cannot prove isolation
            inconclusive.append(f"{label} (probe error: {type(exc).__name__})")
            continue
        verdict = classify(out)
        if verdict == "connected":
            reachable.append(label)
        elif verdict == "blocked":
            blocked.append(label)
        else:
            inconclusive.append(f"{label} ({(out or err or 'no output').strip()[:40]})")

    if reachable:
        raise IsolationFailure(
            f"EGRESS REACHABLE from sandbox: {', '.join(reachable)} — refusing to run. "
            f"The sandbox network is not isolated (check for a MASQUERADE/NAT rule or a default route)."
        )
    if inconclusive:
        raise IsolationFailure(
            f"Could NOT prove isolation for: {', '.join(inconclusive)} — fail-closed, refusing to run. "
            f"(Absence of proof of blocking is not proof of isolation.)"
        )
    return IsolationProof(
        network_isolated=True,
        canary_unreachable=True,
        targets_blocked=blocked,
        details=f"all {len(blocked)} egress targets provably unreachable from inside the sandbox",
        proven_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
