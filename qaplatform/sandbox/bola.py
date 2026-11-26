"""Two-identity BOLA / IDOR probe (OWASP API1:2023 Broken Object Level Authorization).

The deterministic oracle scanners lack: identity A fetches its own object; then B (a second authorised
user) and an anonymous caller request the SAME object. If B or anon get HTTP 200 carrying A's object
(same body signature as A's response), object-level authorization is broken — a data-identity mismatch,
not a guess. SANDBOX-ONLY: every target is asserted to be the sandbox endpoint before any request.

`request_fn` is injected so the logic is unit-tested with no network. In production it is an httpx
call bound to the sandbox endpoint, run from inside the proven-isolated Sandbox.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import urljoin, urlparse

from qaplatform.records import FindingRecord, fingerprint
from qaplatform.sandbox.identities import Identity

# (status, body, headers)
RequestFn = Callable[[str, str, dict], "tuple[int, str, dict]"]

# Keys dropped before signing a body — volatile fields that differ per-request but not per-identity.
# Both snake_case and camelCase (Sequelize/ORMs emit createdAt/updatedAt), or a basket that differs
# only by its timestamps between the owner's and attacker's read would be a false negative.
_VOLATILE = re.compile(
    r"(created_?at|updated_?at|modified|timestamp|etag|nonce|csrf|_time|request_id|trace|expires?_?at)",
    re.I)


@dataclass
class ObjectEndpoint:
    method: str          # usually GET
    path: str            # CONCRETE path to the OWNER's object, e.g. /api/orders/1001
    object_id: str = ""  # the concrete id in the path (must be present — collections aren't BOLA targets)
    label: str = ""


@dataclass
class BolaConfig:
    base_url: str                        # the sandbox endpoint; every probe target must match this host
    owner: Identity
    attacker: Identity
    endpoints: list = field(default_factory=list)   # list[ObjectEndpoint]
    include_anonymous: bool = True


def body_signature(body: str) -> str:
    """A stable signature of a response body, ignoring volatile fields, so 'B got A's object' is a
    deterministic match rather than a fuzzy guess."""
    body = body or ""
    try:
        obj = json.loads(body)
        obj = _strip_volatile(obj)
        canon = json.dumps(obj, sort_keys=True, separators=(",", ":"))
    except Exception:
        canon = " ".join(body.split())   # whitespace-normalised raw body
    return hashlib.sha256(canon.encode("utf-8", "replace")).hexdigest()


def _strip_volatile(obj):
    if isinstance(obj, dict):
        return {k: _strip_volatile(v) for k, v in obj.items() if not _VOLATILE.search(k)}
    if isinstance(obj, list):
        return [_strip_volatile(v) for v in obj]
    return obj


def _host(u: str) -> str:
    return urlparse(u).netloc.lower()


def _finding(ep: ObjectEndpoint, url: str, by_whom: str, a_status, cross_status) -> FindingRecord:
    return FindingRecord(
        fingerprint=fingerprint("bola", ep.method, ep.path, by_whom),
        route=ep.path, category="security", severity="high",
        title=f"Broken object-level authorization: {by_whom} can read another user's object at {ep.path}",
        description=("The owner's object was returned verbatim to a different caller. An attacker can "
                     "read other users' records by changing the object id (IDOR/BOLA)."),
        expected="The endpoint returns the object only to a caller authorised for THAT object (else 401/403/404)",
        observed=f"owner GET -> {a_status}; {by_whom} GET same object -> {cross_status} with the owner's body",
        standard_ref="OWASP API1:2023 Broken Object Level Authorization / CWE-639",
        confidence=0.9, reproduced_n=1, reproduced_m=1, status="reported", bucket="problem",
        evidence=[{"type": "requests", "items": [
            {"method": ep.method, "url": url, "status": a_status},
            {"method": ep.method, "url": url, "status": cross_status},
        ]}],
    )


def run_bola(request_fn: RequestFn, cfg: BolaConfig) -> list[FindingRecord]:
    findings: list[FindingRecord] = []
    allowed = _host(cfg.base_url)
    for ep in cfg.endpoints:
        if not ep.object_id:
            continue   # need a concrete object id; collections are not BOLA targets
        url = urljoin(cfg.base_url.rstrip("/") + "/", ep.path.lstrip("/"))
        if _host(url) != allowed:                      # scope-lock: an absolute path escaping the host is caught
            raise RuntimeError(f"BOLA target {url!r} is outside the sandbox endpoint — refusing")

        a_status, a_body, _ = request_fn(ep.method, url, cfg.owner.headers)
        if a_status != 200 or not (a_body or "").strip():
            continue                                   # owner can't fetch it -> nothing to compare
        a_sig = body_signature(a_body)

        b_status, b_body, _ = request_fn(ep.method, url, cfg.attacker.headers)
        if b_status == 200 and body_signature(b_body) == a_sig:
            findings.append(_finding(ep, url, "another authenticated user (B)", a_status, b_status))
            continue                                   # one finding per endpoint is enough

        if cfg.include_anonymous:
            n_status, n_body, _ = request_fn(ep.method, url, {})
            if n_status == 200 and body_signature(n_body) == a_sig:
                findings.append(_finding(ep, url, "an unauthenticated attacker", a_status, n_status))
    return findings
