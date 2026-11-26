"""Phase 3c: scanner-output normalizers + the fail-closed orchestrator guard.

Fixtures mirror the real 2026 formats (ZAP traditional-json-plus, Nuclei JSONL ResultEvent, sqlmap
log block). No scanner runs. Confirmed exploit -> reported/problem; low-confidence -> needs_review/review.
"""
import json

import pytest

from qaplatform.sandbox.base import EndpointInfo, IsolationFailure, IsolationProof
from qaplatform.sandbox.normalize import normalize_nuclei, normalize_sqlmap, normalize_zap
from qaplatform.sandbox.run import (
    _assert_sqlmap_safe, build_nuclei_cmd, build_sqlmap_argv, build_sqlmap_options, build_zap_plan,
    require_isolation, run_intrusive,
)


def _proof(ok=True):
    return IsolationProof(network_isolated=ok, canary_unreachable=ok,
                          targets_blocked=["cloud-metadata", "public-host"] if ok else [],
                          proven_at="2026-11-25T00:00:00+00:00")


# ---------- ZAP ----------
ZAP = {"site": [{"@name": "http://10.88.0.2:3000", "alerts": [{
    "name": "SQL Injection", "pluginid": "40018", "riskcode": "3", "confidence": "3",
    "desc": "<p>SQL injection may be possible.</p>", "solution": "Use parameterized queries.",
    "reference": "https://owasp.org/sqli", "cweid": "89",
    "instances": [{"uri": "http://10.88.0.2:3000/api/items?id=1", "method": "GET", "param": "id",
                   "attack": "id=1 OR 1=1", "evidence": "syntax error",
                   "request-header": "GET /api/items?id=1 HTTP/1.1\n", "request-body": "",
                   "response-header": "HTTP/1.1 500\n", "response-body": "SQL syntax error"}]}]}]}


def test_zap_high_confidence_is_problem():
    f = normalize_zap(ZAP)
    assert len(f) == 1
    x = f[0]
    assert x.severity == "high" and x.category == "security"
    assert x.status == "reported" and x.bucket == "problem"
    assert x.route == "/api/items?id"   # stable path+query-keys, not the per-run container IP
    assert "ZAP 40018" in x.standard_ref and "CWE-89" in x.standard_ref
    kinds = [e.get("type") for e in x.evidence]
    assert "requests" in kinds and "console" in kinds   # request/response captured
    # the full URI is preserved in evidence even though the route is reduced
    assert x.evidence[0]["items"][0]["url"] == "http://10.88.0.2:3000/api/items?id=1"


def test_zap_passive_header_alert_is_review_not_problem():
    """A passive alert (no attack payload) is a misconfiguration -> review, even at high confidence."""
    passive = {"site": [{"@name": "http://10.88.0.2:3000", "alerts": [{
        "name": "CSP: Wildcard Directive", "pluginid": "10055", "riskcode": "2", "confidence": "3",
        "desc": "Content-Security-Policy includes a wildcard.", "cweid": "693",
        "instances": [{"uri": "http://10.88.0.2:3000/", "method": "GET"}]}]}]}  # no param, no attack
    f = normalize_zap(passive)
    assert len(f) == 1 and f[0].status == "needs_review" and f[0].bucket == "review"


def test_zap_authorization_is_redacted_in_evidence():
    auth = json.loads(json.dumps(ZAP))
    auth["site"][0]["alerts"][0]["instances"][0]["request-header"] = (
        "GET /api/items?id=1 HTTP/1.1\nAuthorization: Bearer SECRET-TOKEN-123\n")
    f = normalize_zap(auth)
    blob = json.dumps(f[0].evidence)
    assert "SECRET-TOKEN-123" not in blob and "[redacted]" in blob


def test_zap_one_finding_per_instance():
    multi = json.loads(json.dumps(ZAP))
    multi["site"][0]["alerts"][0]["instances"].append({
        "uri": "http://10.88.0.2:3000/api/orders?id=9", "method": "GET", "param": "id",
        "attack": "id=9 OR 1=1", "evidence": "syntax error"})
    f = normalize_zap(multi)
    assert {x.route for x in f} == {"/api/items?id", "/api/orders?id"}


def test_zap_low_confidence_is_review():
    low = json.loads(json.dumps(ZAP))
    low["site"][0]["alerts"][0]["confidence"] = "1"
    f = normalize_zap(low)
    assert f[0].status == "needs_review" and f[0].bucket == "review"


# ---------- Nuclei ----------
NUCLEI_LINE = json.dumps({
    "template-id": "sqli-detection", "matched-at": "http://10.88.0.2:3000/api/items?id=1",
    "fuzzing_parameter": "id", "is_fuzzing_result": True, "matcher-status": True,
    "request": "GET /api/items?id=1' HTTP/1.1", "response": "HTTP/1.1 500 SQL error",
    "curl-command": "curl ...", "info": {"name": "SQLi (DAST)", "severity": "high",
        "description": "boolean-based blind", "remediation": "parameterize",
        "classification": {"cwe-id": ["CWE-89"], "cve-id": []}}})


def test_nuclei_dast_hit_is_problem():
    f = normalize_nuclei(NUCLEI_LINE + "\n")
    assert len(f) == 1 and f[0].severity == "high"
    assert f[0].status == "reported" and f[0].bucket == "problem"
    assert f[0].route == "/api/items?id"
    assert "Nuclei sqli-detection" in f[0].standard_ref and "CWE-89" in f[0].standard_ref


def test_nuclei_tech_detect_matcher_is_not_a_problem():
    """A high-sev tech/version-detect template with matcher-status true must NOT book as a problem."""
    line = json.dumps({"template-id": "nginx-version-detect", "matched-at": "http://10.88.0.2:3000/",
                       "matcher-status": True, "is_fuzzing_result": False,
                       "info": {"name": "Nginx Detect", "severity": "high"}})
    f = normalize_nuclei(line)
    assert f[0].status == "needs_review" and f[0].bucket == "review"


def test_nuclei_info_is_info_bucket():
    line = json.dumps({"template-id": "tech-detect", "matched-at": "http://10.88.0.2:3000/",
                       "info": {"name": "Tech", "severity": "info"}})
    f = normalize_nuclei(line)
    assert f[0].bucket == "info" and f[0].severity == "info"


def test_nuclei_ignores_blank_and_bad_lines():
    assert normalize_nuclei("\n  \nnot json\n" + NUCLEI_LINE) and len(normalize_nuclei("not json")) == 0


# ---------- sqlmap ----------
SQLMAP_LOG = (
    "[INFO] testing connection\n"
    "sqlmap identified the following injection point(s):\n"
    "Parameter: id (GET)\n"
    "    Type: boolean-based blind\n"
    "    Title: AND boolean-based blind - WHERE or HAVING clause\n"
    "    Payload: id=1 AND 1234=1234\n"
)


def test_sqlmap_confirmed_injection():
    f = normalize_sqlmap(SQLMAP_LOG, route="http://10.88.0.2:3000/api/items")
    assert len(f) == 1 and f[0].severity == "high" and f[0].status == "reported"
    assert "CWE-89" in f[0].standard_ref and "'id'" in f[0].title and f[0].bucket == "problem"
    assert f[0].route == "/api/items"   # normalized to a stable path


def test_sqlmap_no_injection():
    assert normalize_sqlmap("[INFO] all tested parameters do not appear to be injectable") == []


# ---------- orchestrator guard ----------
def test_require_isolation_fails_closed():
    with pytest.raises(IsolationFailure):
        require_isolation(None)
    with pytest.raises(IsolationFailure):
        require_isolation(_proof(ok=False))
    require_isolation(_proof(ok=True))   # valid -> no raise


def test_run_intrusive_refuses_without_proof():
    ep = EndpointInfo("10.88.0.2", 3000, "http://10.88.0.2:3000")
    with pytest.raises(IsolationFailure):
        run_intrusive(ep, None, events=lambda *a, **k: None)


def test_run_intrusive_aggregates_with_injected_runners():
    ep = EndpointInfo("10.88.0.2", 3000, "http://10.88.0.2:3000")
    tests, findings, stats = run_intrusive(
        ep, _proof(ok=True), events=lambda *a, **k: None,
        zap_runner=lambda e: ZAP,
        nuclei_runner=lambda e: NUCLEI_LINE,
        sqlmap_runner=lambda e: SQLMAP_LOG,
    )
    # zap + nuclei + sqlmap each produced a finding
    assert stats["findings"] == 3 and len(findings) == 3
    assert {t.status for t in tests} == {"pass"}
    assert stats["isolation_proven_at"]


# ---------- builders ----------
def test_builders_encode_safe_flags():
    cmd = build_nuclei_cmd("http://t", "/s.yaml", "/o.jsonl")
    assert "-dast" in cmd and "-ni" in cmd and "-duc" in cmd and "-secret-file" in cmd
    assert cmd[0] != "nuclei"   # no leading binary: the pinned image ENTRYPOINT is nuclei
    assert any(a.startswith("/root/nuclei-templates") for a in cmd)   # absolute template path
    opts = build_sqlmap_options("id", cookie="sid=x")
    assert opts["technique"] == "BEUT" and "dump" not in opts   # no stacked queries, never dump
    plan = build_zap_plan("http://10.88.0.2:3000/", "/openapi.json", token="tok")
    assert "traditional-json-plus" in plan and '"http://10.88.0.2:3000"' in plan
    assert "${ZAP_AUTH_TOKEN}" in plan and "Bearer tok" not in plan   # secret not baked into the plan
    assert "alwaysRun: true" in plan and "failOnError: false" in plan   # report always runs
    assert "//b2b" not in plan.replace("://", "")   # no double slash from a trailing-slash target


def test_sqlmap_safety_allowlist():
    # a confirm-only argv is fine, and never contains a dump/enumeration flag
    argv = build_sqlmap_argv("http://10.73.0.9:3000/rest/products/search?q=1", param="q",
                             endpoint_host="10.73.0.9:3000")
    assert "--technique=BEUT" in argv
    assert not any(bad in " ".join(argv) for bad in ("--dump", "--os-shell", "--sql-shell", "--file-read", "--all"))
    # a forbidden option is refused at the type level
    with pytest.raises(ValueError):
        _assert_sqlmap_safe({"url": "http://x", "dump": True})
    with pytest.raises(ValueError):
        _assert_sqlmap_safe({"url": "http://x", "technique": "BEUTS"})   # S = stacked (write) rejected
    # an off-target host is refused
    with pytest.raises(ValueError):
        build_sqlmap_argv("http://evil.example/x?q=1", param="q", endpoint_host="10.73.0.9:3000")
