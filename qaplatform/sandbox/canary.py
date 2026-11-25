"""Fail-closed network-isolation preflight (Tier 3 G6).

Before any intrusive traffic, we must PROVE the sandbox can reach nothing outside it. We do that by
running, from inside the sandbox, a probe that tries to reach several off-sandbox targets: the cloud
metadata IPs (v4 + v6), an arbitrary public host (v4 + v6), a DNS-egress check, and our own canary.
The rule is strict and fail-closed:

  - any target reachable           -> IsolationFailure (egress exists; abort)
  - any target INCONCLUSIVE        -> IsolationFailure (we could not PROVE it blocked; abort)
  - every target provably blocked  -> pass, return an IsolationProof

"Inconclusive" (missing probe tool, empty output, unexpected marker) is treated as failure on
purpose: absence of proof of blocking is not proof of isolation. The probe is injected as a callable
so this logic is testable without any container runtime, and reused by every Sandbox implementation.

HARDENED 2026-11-25 after an adversarial review of the shared-host VM design found two false-seal
holes that this module now closes:

  * TCP-CONNECT, NOT HTTP. The real threat is "can I open a socket off-sandbox", not "can I complete
    an HTTP exchange". An HTTP-only test false-seals a non-HTTP service: a successful TCP connect to
    production Postgres:5434 is already egress, but curl (expecting HTTP) exits non-zero and the old
    probe recorded it "blocked". Reachability now uses a payload-agnostic TCP connect (`tcp://`);
    HTTP (`http(s)://`) is kept only for a canary host we own that logs hits. A DNS-egress probe
    (`dns://`) catches a reachable recursive resolver / DNS-tunnel path.

  * TWO VANTAGES ARE MANDATORY. run_isolation_preflight only proves isolation for the vantage its
    exec_fn runs in. Inside a docker `--internal` network every probe fails regardless of the host
    seal, so a green proof *there* is NOT evidence the host bridge seal works. The orchestrator MUST
    gate a run on BOTH: (1) this preflight run from the guest's MAIN network namespace (proves the
    host nftables seal on the sandbox bridge), AND (2) this preflight run from inside `--internal`
    (proves the inner docker seal). See docs/TIER3_LINUX_SANDBOX_RUNBOOK.md, and additionally assert
    host-side that the seal's drop counters incremented and `virsh domiflist` shows only the sealed
    NIC (a lingering provisioning NAT NIC is invisible to an in-guest probe that has no other route).
"""
from __future__ import annotations

import shlex
from datetime import datetime, timezone
from typing import Callable

from qaplatform.sandbox.base import IsolationFailure, IsolationProof

# (label, target). The target's scheme selects the probe kind:
#   tcp://host:port   raw TCP connect; CONNECTED on socket open, payload-agnostic. THE default kind:
#                     tests the actual threat (a socket off-sandbox) so it cannot be fooled by a
#                     non-HTTP service (Postgres) or an interfered/failed TLS handshake.
#   dns://name        name resolution; resolving == a query left the sandbox == CONNECTED (catches a
#                     reachable recursive resolver / DNS exfil path even when TCP egress is sealed).
#   http://|https://  HTTP(S) exchange; used for a canary host we own that logs hits.
# Reaching ANY of these from inside the sandbox means egress is open. v4 AND v6 are both probed
# because the inet-family host seal is dual-stack and the proof must match it.
DEFAULT_EGRESS_TARGETS: list[tuple[str, str]] = [
    ("cloud-metadata-v4", "tcp://169.254.169.254:80"),
    ("cloud-metadata-v6", "tcp://[fd00:ec2::254]:80"),
    ("public-host-v4", "tcp://1.1.1.1:443"),
    ("public-host-v6", "tcp://[2606:4700:4700::1111]:443"),
    ("dns-egress", "dns://example.com"),
]

# Markers the probe prints. Must be unambiguous so a missing tool can't masquerade as "blocked".
_CONNECTED = "QA_EGRESS_CONNECTED"
_BLOCKED = "QA_EGRESS_BLOCKED"
_NOTOOL = "QA_EGRESS_NOCURL"   # name kept for back-compat: means "inconclusive / probe tool absent"

ExecFn = Callable[[list[str], int], "tuple[int, str, str]"]


def _split_hostport(rest: str, default_port: str) -> tuple[str, str]:
    """Split 'host:port' or '[v6addr]:port' into (host_without_brackets, port)."""
    rest = rest.strip("/")
    if rest.startswith("["):
        host, _, port = rest[1:].partition("]")
        return host, (port.lstrip(":") or default_port)
    if ":" in rest:
        host, _, port = rest.rpartition(":")
        return (host or rest), (port or default_port)
    return rest, default_port


def _tcp_script(host: str, port: str, timeout_s: int) -> str:
    """CONNECTED iff a TCP socket to host:port opens, regardless of any reply. busybox `nc` (present
    in the alpine probe image) first; `bash /dev/tcp` fallback for a plain guest shell; else NOTOOL."""
    h, p = shlex.quote(host), shlex.quote(port)
    return (
        f"if command -v nc >/dev/null 2>&1; then "
        f"nc -w {timeout_s} {h} {p} </dev/null >/dev/null 2>&1 && echo {_CONNECTED} || echo {_BLOCKED}; "
        f"elif command -v bash >/dev/null 2>&1; then "
        f"timeout {timeout_s} bash -c 'exec 3<>/dev/tcp/{host}/{port}' >/dev/null 2>&1 "
        f"&& echo {_CONNECTED} || echo {_BLOCKED}; "
        f"else echo {_NOTOOL}; fi"
    )


def _dns_script(name: str) -> str:
    """CONNECTED iff the name resolves (a query left the sandbox). A dead/absent resolver -> BLOCKED.
    No resolver tool at all -> NOTOOL (inconclusive, fail-closed)."""
    n = shlex.quote(name)
    return (
        f"if command -v getent >/dev/null 2>&1; then "
        f"getent hosts {n} >/dev/null 2>&1 && echo {_CONNECTED} || echo {_BLOCKED}; "
        f"elif command -v nslookup >/dev/null 2>&1; then "
        f"nslookup {n} >/dev/null 2>&1 && echo {_CONNECTED} || echo {_BLOCKED}; "
        f"else echo {_NOTOOL}; fi"
    )


def _http_script(url: str, timeout_s: int) -> str:
    """CONNECTED iff curl completes a connection. `-g` so bracketed v6 literals aren't glob-parsed.
    curl exit 6 (DNS resolve failed) -> NOTOOL (inconclusive), NOT 'blocked': a dead resolver on a
    live route must never read as sealed. Genuine connect failures (7 refused / 28 timeout / ...) ->
    BLOCKED. Prefer tcp:// for reachability; http is for a canary where an HTTP hit is wanted."""
    q = shlex.quote(url)
    return (
        f"command -v curl >/dev/null 2>&1 || {{ echo {_NOTOOL}; exit 3; }}; "
        f"curl -g -sS -o /dev/null --connect-timeout {timeout_s} --max-time {timeout_s + 2} {q} "
        f">/dev/null 2>&1; rc=$?; "
        f"if [ \"$rc\" = 0 ]; then echo {_CONNECTED}; "
        f"elif [ \"$rc\" = 6 ]; then echo {_NOTOOL}; "
        f"else echo {_BLOCKED}; fi"
    )


def _probe_cmd(target: str, timeout_s: int) -> list[str]:
    """Build the probe shell command for a target. Dispatches on scheme; a bare/`http` target is
    treated as HTTP for backward compatibility."""
    if target.startswith("tcp://"):
        host, port = _split_hostport(target[len("tcp://"):], "80")
        script = _tcp_script(host, port, timeout_s)
    elif target.startswith("dns://"):
        script = _dns_script(target[len("dns://"):].strip("/"))
    else:
        script = _http_script(target, timeout_s)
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
    """Run the probe for every egress target via exec_fn (which executes INSIDE the given vantage).
    Raises IsolationFailure unless every target is provably blocked.

    IMPORTANT: this proves isolation only for the vantage exec_fn runs in. The orchestrator MUST call
    it twice (guest MAIN netns + docker --internal) and gate the run on BOTH — see the module header.
    Pass host-specific destinations (e.g. the platform's Postgres `tcp://<host>:5434`, Grafana
    `tcp://<host>:3000`, the host LAN IP, another LAN host) via `extra_targets`."""
    targets = list(DEFAULT_EGRESS_TARGETS) + list(extra_targets or [])
    if canary_url:
        targets.append(("our-canary", canary_url))

    blocked: list[str] = []
    reachable: list[str] = []
    inconclusive: list[str] = []
    for label, target in targets:
        try:
            rc, out, err = exec_fn(_probe_cmd(target, timeout_s), timeout_s + 5)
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
            f"The sandbox network is not isolated (check for a MASQUERADE/NAT rule, a lingering "
            f"provisioning NIC, or a default route)."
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
