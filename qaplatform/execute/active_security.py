"""Tier 3 — active security, Phase 3a: SAFE-on-live recon.

Two public entry points, split by how much they touch the target:

  run_safe_posture(...)  — PASSIVE. Plain GETs of the owned origin plus analysis of
                           pages already crawled. No new intrusive traffic: it reads
                           headers, cookies, TLS and subresources the way a careful
                           reviewer would. Safe to run on a live site, same risk class
                           as execute/security.py. Runs for backend/full tiers.

  run_safe_crafted(...)  — CRAFTED but bounded. A handful of benign, same-origin probes
                           (open-redirect-to-our-own-canary, a NON-executable reflected
                           marker, TRACE/XST). HARD-GATED: it refuses to issue a single
                           request unless the caller proves live-origin ownership AND the
                           Phase-0 SSRF isolation is in place, and every probe target host
                           is asserted to be the proven origin or our canary before it is
                           sent. follow_redirects is OFF (never pivots off-origin). This is
                           the boundary between SAFE-on-live and SANDBOX-only: nothing here
                           mutates state, injects executable content, brute-forces or loads.

The genuinely intrusive suite (ZAP / Nuclei / sqlmap / two-identity BOLA) is NOT here —
it is sandbox-only and blocked on the host-network isolation proof (Phase 0 / Phase 3b-c,
see docs/TIER3_ACTIVE_SECURITY_PLAN.md). This module never runs it.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from urllib.parse import urljoin, urlparse, urlsplit

import httpx

from qaplatform.execute.security import _finding, _get, _test, _client
from qaplatform.execute.smoke import FindingRecord, TestRecord
from qaplatform.ingest.js_parser import CodeInventory

# Query-param names that typically carry a redirect destination.
REDIRECT_PARAMS = ("next", "url", "redirect", "redirect_uri", "redirect_url", "return", "return_to",
                   "returnurl", "dest", "destination", "continue", "goto", "callback", "to")
# Inert, non-executable marker. No HTML/JS metacharacters: reflection of this proves an echo
# surface without ever injecting anything a browser could run.
REFLECT_MARKER = "qaReflect9f3x7Zmarker"


def _netloc(url: str) -> str:
    return urlparse(url).netloc.lower()


def _same_host(url: str, allowed: set[str]) -> bool:
    return _netloc(url) in allowed


# ------------------------------------------------------------------ passive posture

def run_safe_posture(settings, live_url: str, inv: CodeInventory, pages, api_base: str, events) -> tuple[list[TestRecord], list[FindingRecord]]:
    """Passive posture refinements that execute/security.py's header pass does not cover.
    All read-only; operates on cheap GETs of the owned origin and already-crawled pages."""
    tests: list[TestRecord] = []
    findings: list[FindingRecord] = []
    origin = f"{urlparse(live_url).scheme}://{urlparse(live_url).netloc}"
    is_https = origin.startswith("https")
    events("active_safe", "Posture recon: clickjacking, security.txt, SRI, mixed content, TLS", 91)

    with _client(settings) as client:
        root = _get(client, origin + "/")

        # 1. Clickjacking — refine: a bare X-Frame-Options or CSP frame-ancestors must actually
        #    restrict framing. frame-ancestors with no sources (or only '*') does not.
        if root.status:
            csp = root.headers.get("content-security-policy", "").lower()
            xfo = root.headers.get("x-frame-options", "").lower()
            fa = ""
            m = re.search(r"frame-ancestors([^;]*)", csp)
            if m:
                fa = m.group(1).strip()
            restricts = bool(xfo in ("deny", "sameorigin")) or (bool(m) and fa not in ("", "*") and "http://*" not in fa and "https://*" not in fa)
            t = _test("clickjacking", "Page cannot be framed by other origins", "/",
                      "X-Frame-Options DENY/SAMEORIGIN or a CSP frame-ancestors that lists real sources",
                      f"X-Frame-Options={xfo or 'absent'!r} frame-ancestors={fa or 'absent'!r}", "pass" if restricts else "fail")
            tests.append(t)
            # Only report the gap security.py misses: a frame-ancestors directive that EXISTS but
            # does not actually restrict (wildcard). The plain "no XFO and no CSP" case is already
            # reported by security.py's x-frame-options header check — don't double-report it.
            if not restricts and bool(m):
                findings.append(_finding("clickjacking", "/", "low",
                                         "CSP frame-ancestors is present but does not restrict framing",
                                         t.expected, t.observed, "OWASP WSTG-CLNT-09", conf=0.6,
                                         desc="A Content-Security-Policy frame-ancestors directive is set but uses a wildcard, so the page can still be framed by any origin (clickjacking). X-Frame-Options is also absent."))

        # 2. security.txt — its absence is a recommendation, never a bug. Info bucket.
        sec_txt = _get(client, origin + "/.well-known/security.txt")
        present = sec_txt.status == 200 and ("contact:" in (sec_txt.body_sample or "").lower())
        tests.append(_test("security-txt", "A security.txt discloses a vulnerability contact", "/.well-known/security.txt",
                           "Optional: /.well-known/security.txt names a disclosure contact", "present" if present else "absent",
                           "pass" if present else "skip"))
        if not present:
            f = _finding("security-txt", "/.well-known/security.txt", "info",
                         "No security.txt (optional disclosure contact)",
                         "A security.txt lets researchers report issues responsibly", "not published",
                         "RFC 9116", conf=0.9, status="reported",
                         desc="This is a recommendation, not a defect: publishing /.well-known/security.txt gives finders a way to reach you.")
            f.bucket = "info"
            findings.append(f)

        # 3 & 4. SRI + mixed content — parse the root HTML's <script>/<link> tags (read-only).
        sri_missing: list[str] = []
        mixed: list[str] = []
        html_doc = root.body_sample or ""
        if root.status and html_doc:
            for tag in re.finditer(r"<(script|link)\b[^>]*>", html_doc, re.I):
                attrs = tag.group(0)
                src = re.search(r'(?:src|href)\s*=\s*["\']([^"\']+)["\']', attrs, re.I)
                if not src:
                    continue
                url = urljoin(origin + "/", src.group(1))
                host = _netloc(url)
                is_css_or_js = tag.group(1).lower() == "script" or re.search(r'rel\s*=\s*["\']?stylesheet', attrs, re.I)
                if is_https and url.lower().startswith("http://"):
                    mixed.append(url)
                if host and host != _netloc(origin) and is_css_or_js and "integrity" not in attrs.lower():
                    sri_missing.append(url)
        if mixed:
            findings.append(_finding("mixed-content", "/", "medium",
                                     f"HTTPS pages load {len(mixed)} resource(s) over plain HTTP",
                                     "Every subresource on an HTTPS page is itself served over HTTPS",
                                     "; ".join(mixed[:5]), "OWASP WSTG-CRYP-03 / CWE-319", conf=0.8))
            tests.append(_test("mixed-content", "No mixed (HTTP-on-HTTPS) content", "/", "All subresources use HTTPS", f"{len(mixed)} HTTP subresource(s)", "fail"))
        else:
            tests.append(_test("mixed-content", "No mixed (HTTP-on-HTTPS) content", "/", "All subresources use HTTPS", "none found", "pass"))
        if sri_missing:
            f = _finding("sri", "/", "low",
                         f"{len(sri_missing)} cross-origin script/style loaded without Subresource Integrity",
                         "Third-party scripts/styles carry an integrity hash so a compromised CDN cannot alter them",
                         "; ".join(sri_missing[:5]), "OWASP WSTG-CLNT-07 / SRI", conf=0.55)
            findings.append(f)

        # 5. TLS posture via sslyze if installed; otherwise degrade gracefully (no silent pass).
        if is_https:
            tests.append(_tls_posture(origin, findings))

        # 6. Cookie refinements the header pass does not flag: SameSite=None without Secure,
        #    and __Host-/__Secure- prefix violations.
        for raw in list(root.set_cookie)[:10]:
            name = raw.split("=", 1)[0].strip()
            low = raw.lower()
            problems = []
            if "samesite=none" in low and "secure" not in low:
                problems.append("SameSite=None without Secure (browsers reject it)")
            if name.startswith("__Host-") and ("secure" not in low or "path=/" not in low.replace(" ", "") or "domain=" in low):
                problems.append("__Host- prefix requires Secure, Path=/ and no Domain")
            if name.startswith("__Secure-") and "secure" not in low:
                problems.append("__Secure- prefix requires the Secure attribute")
            if problems:
                findings.append(_finding(f"cookie-prefix-{name}", "/", "low",
                                         f"Cookie '{name}' misuses a security attribute",
                                         "Cookie prefixes and SameSite=None are used correctly",
                                         "; ".join(problems), "OWASP WSTG-SESS-02 / RFC 6265bis", conf=0.6))

    return tests, findings


def _tls_posture(origin: str, findings: list) -> TestRecord:
    if not shutil.which("sslyze"):
        return _test("tls", "TLS configuration is sound", origin, "No legacy protocols (SSLv3/TLS1.0/1.1), no weak ciphers",
                     "sslyze not installed — TLS deep-check skipped (transport-over-HTTPS still verified in security.py)", "blocked")
    host = urlparse(origin).netloc
    try:
        p = subprocess.run(["sslyze", "--json_out=-", host], capture_output=True, text=True, timeout=120)
        import json as _json
        data = _json.loads(p.stdout or "{}")
        legacy = []
        for srv in data.get("server_scan_results", []):
            res = srv.get("scan_result", {})
            for proto, key in (("SSL 3.0", "ssl_3_0_cipher_suites"), ("TLS 1.0", "tls_1_0_cipher_suites"), ("TLS 1.1", "tls_1_1_cipher_suites")):
                accepted = (res.get(key, {}) or {}).get("result", {}).get("accepted_cipher_suites", [])
                if accepted:
                    legacy.append(proto)
        if legacy:
            findings.append(_finding("tls-legacy", origin, "medium",
                                     f"Server still negotiates legacy TLS: {', '.join(legacy)}",
                                     "Only TLS 1.2+ is offered", ", ".join(legacy), "OWASP WSTG-CRYP-01", conf=0.85))
            return _test("tls", "TLS configuration is sound", origin, "No legacy protocols", f"legacy: {', '.join(legacy)}", "fail")
        return _test("tls", "TLS configuration is sound", origin, "No legacy protocols", "TLS 1.2+ only", "pass")
    except Exception as exc:
        return _test("tls", "TLS configuration is sound", origin, "No legacy protocols",
                     f"sslyze failed: {type(exc).__name__}", "blocked")


# ------------------------------------------------------------------ crafted (gated)

def run_safe_crafted(settings, live_url: str, inv: CodeInventory, pages, api_base: str, events,
                     *, owner_attested: bool, live_origin_proven: bool, phase0_isolation: bool,
                     canary_url: str = "") -> tuple[list[TestRecord], list[FindingRecord]]:
    """Bounded crafted probes against the owned origin only. Refuses to send any request
    unless ownership is PROVEN (not merely attested) and Phase-0 isolation is confirmed.
    Every probe URL's host is asserted to be the proven origin or our canary before it is issued."""
    tests: list[TestRecord] = []
    findings: list[FindingRecord] = []
    origin = f"{urlparse(live_url).scheme}://{urlparse(live_url).netloc}"
    allowed = {_netloc(origin)}
    canary_host = _netloc(canary_url) if canary_url else ""
    if canary_host:
        allowed.add(canary_host)

    # Fail-closed gate. The GitHub token and a checkbox do NOT authorise active probing.
    if not (owner_attested and live_origin_proven and phase0_isolation):
        reason = []
        if not live_origin_proven:
            reason.append("live-origin ownership not proven (fresh ACME/well-known challenge required)")
        if not owner_attested:
            reason.append("owner has not attested")
        if not phase0_isolation:
            reason.append("Phase-0 SSRF isolation not in place")
        events("active_safe", "Crafted probes NOT run: " + "; ".join(reason), None, level="warn")
        tests.append(_test("crafted-gate", "Crafted active probes require proven ownership + isolation", origin,
                           "Run only on a proven-owned origin with Phase-0 isolation active",
                           "; ".join(reason), "blocked"))
        return tests, findings

    events("active_safe", "Crafted recon (open-redirect→canary, reflected marker, TRACE) on proven origin", 92)
    # Dedicated client: redirects OFF so a probe can never pivot to another host.
    with httpx.Client(follow_redirects=False, timeout=min(settings.nav_timeout_ms / 1000, 20),
                      headers={"User-Agent": "AI-TestAutomation active probe (owner-authorised, sandbox-safe)"}, verify=True) as client:

        def _guarded_get(url, **kw):
            if not _same_host(url, allowed):  # structural assertion before every request
                raise RuntimeError(f"probe target {url!r} is not the proven origin/canary — refusing")
            return _get(client, url, **kw)

        # 1. Open redirect — only if a canary is provisioned. Point a redirect param at the canary
        #    and see whether the app bounces us there (Location header), redirects OFF.
        if canary_host:
            seen = set()
            candidate_paths = {urlsplit(p.route if hasattr(p, "route") else "/").path for p in (pages or [])} or {"/"}
            for path in list(candidate_paths)[:10]:
                for param in REDIRECT_PARAMS:
                    base = urljoin(origin + "/", path.lstrip("/"))
                    probe = f"{base}{'&' if urlsplit(base).query else '?'}{param}={canary_url}"
                    key = (path, param)
                    if key in seen:
                        continue
                    seen.add(key)
                    r = _guarded_get(probe)
                    loc = r.headers.get("location", "")
                    if r.status in (301, 302, 303, 307, 308) and loc and _netloc(urljoin(origin, loc)) == canary_host:
                        f = _finding(f"open-redirect-{path}-{param}", path, "medium",
                                     f"Open redirect: '{param}' sends users to an arbitrary external site",
                                     "Redirect targets are validated against an allow-list of in-app paths",
                                     f"GET {path}?{param}=<external> → {r.status} Location: {loc}",
                                     "OWASP WSTG-CLNT-04 / CWE-601", conf=0.6, status="needs_review",
                                     desc="The app issued an HTTP redirect to a host we supplied. An attacker can craft a link on your domain that lands the victim on a phishing page.")
                        f.bucket = "review"  # unconfirmed crafted probe — worth a look, not a headline
                        findings.append(f)
                        break  # one confirmed per path is enough
            tests.append(_test("open-redirect", "Redirect parameters are validated", origin,
                               "No user-supplied parameter can redirect to an external host",
                               f"probed {len(seen)} param/path combinations", "pass" if not any(f.route for f in findings if "open-redirect" in f.fingerprint) else "fail"))
        else:
            tests.append(_test("open-redirect", "Redirect parameters are validated", origin,
                               "Canary host required to test safely", "no canary provisioned — skipped", "blocked"))

        # 2. Reflected echo — inert marker; detect reflection only (never injects executable content).
        root_path = "/"
        probe = f"{origin}/?{REFLECT_MARKER}=1&q={REFLECT_MARKER}"
        r = _guarded_get(probe)
        if r.status and REFLECT_MARKER in (r.body_sample or ""):
            findings.append(_finding("reflected-echo", root_path, "low",
                                     "A URL parameter is reflected unencoded in the response",
                                     "User-supplied query values are HTML-encoded before output",
                                     f"marker {REFLECT_MARKER!r} echoed verbatim in the response body",
                                     "OWASP WSTG-INPV-01 / CWE-79 (reflection surface, not a confirmed XSS)",
                                     conf=0.5, status="needs_review",
                                     desc="An inert marker placed in the query string came back unchanged in the page. This is a reflection surface worth a manual XSS review; execution was NOT attempted on the live site."))
            tests.append(_test("reflected-echo", "Query parameters are not reflected unencoded", root_path, "No raw reflection of input", "marker reflected", "fail"))
        else:
            tests.append(_test("reflected-echo", "Query parameters are not reflected unencoded", root_path, "No raw reflection of input", "no reflection", "pass"))

        # 3. TRACE / XST — HTTP TRACE should be disabled.
        tr = _guarded_get(origin + "/", method="TRACE")
        if tr.status == 200 and "trace" in (tr.body_sample or "").lower()[:200] or tr.status == 200 and tr.headers.get("content-type", "").startswith("message/http"):
            findings.append(_finding("trace", "/", "low", "HTTP TRACE method is enabled (Cross-Site Tracing)",
                                     "TRACE is disabled at the server/proxy", f"TRACE / → {tr.status}",
                                     "OWASP WSTG-CONF-06 / CWE-693", conf=0.6))
            tests.append(_test("trace", "HTTP TRACE is disabled", "/", "TRACE returns 405/501", f"TRACE → {tr.status}", "fail"))
        else:
            tests.append(_test("trace", "HTTP TRACE is disabled", "/", "TRACE returns 405/501", f"TRACE → {tr.status}", "pass" if tr.status else "blocked"))

    return tests, findings
