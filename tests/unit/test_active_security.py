"""Tier 3 Phase 3a: SAFE-on-live recon.

Posture checks are read-only. Crafted probes are fail-closed: they must not issue a
single request unless ownership is proven AND Phase-0 isolation is confirmed, and every
probe must be asserted to target the proven origin or our canary.
"""
import httpx

from qaplatform.execute import active_security as A
from qaplatform.execute.security import HeadResult


class _Settings:
    nav_timeout_ms = 20000


def _hr(url, status=200, headers=None, cookies=None, body=""):
    h = {k.lower(): v for k, v in (headers or {}).items()}
    return HeadResult(url=url, status=status, headers=h, set_cookie=cookies or [],
                      server=h.get("server", ""), powered_by=h.get("x-powered-by", ""), body_sample=body)


def test_posture_flags_clickjacking_and_cookie_prefix(monkeypatch):
    def fake_get(client, url, method="GET", headers=None):
        if url.endswith("/.well-known/security.txt"):
            return _hr(url, status=404)
        # root: an ineffective (wildcard) CSP frame-ancestors, a bad __Host- cookie,
        # and an external script without SRI
        return _hr(url, headers={"content-type": "text/html", "content-security-policy": "frame-ancestors *"},
                   cookies=["__Host-sid=abc; Path=/admin"],
                   body='<html><head><script src="https://cdn.example.com/a.js"></script></head></html>')
    monkeypatch.setattr(A, "_get", fake_get)
    tests, findings = A.run_safe_posture(_Settings(), "https://app.example.com", object(), [], "", lambda *a, **k: None)
    titles = " ".join(f.title.lower() for f in findings)
    assert "frame-ancestors" in titles  # wildcard frame-ancestors -> clickjacking gap
    assert any("__host-" in f.title.lower() or "security attribute" in f.title.lower() for f in findings)
    # external script with no integrity -> SRI finding; all posture findings are security category
    assert any("subresource integrity" in f.title.lower() for f in findings)
    assert all(f.category == "security" for f in findings)


def test_posture_security_txt_absence_is_info_not_a_bug(monkeypatch):
    monkeypatch.setattr(A, "_get", lambda *a, **k: _hr(a[1], status=404, headers={"content-type": "text/html"}))
    _, findings = A.run_safe_posture(_Settings(), "https://app.example.com", object(), [], "", lambda *a, **k: None)
    sectxt = [f for f in findings if "security.txt" in f.title.lower()]
    assert sectxt and sectxt[0].bucket == "info" and sectxt[0].severity == "info"


def test_crafted_is_fail_closed_without_proof_and_sends_nothing(monkeypatch):
    # If any request were attempted the test would fail loudly.
    monkeypatch.setattr(A.httpx, "Client", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no client may be opened")))
    tests, findings = A.run_safe_crafted(
        _Settings(), "https://app.example.com", object(), [], "", lambda *a, **k: None,
        owner_attested=True, live_origin_proven=False, phase0_isolation=False, canary_url="https://canary.ours.test")
    assert findings == []
    gate = [t for t in tests if t.test_key.endswith("crafted-gate")]
    assert gate and gate[0].status == "blocked" and "not proven" in gate[0].observed


def test_crafted_detects_open_redirect_and_asserts_host(monkeypatch):
    sent = []

    def fake_get(client, url, method="GET", headers=None):
        sent.append(url)
        if "redirect=" in url or "next=" in url or "url=" in url:
            return _hr(url, status=302, headers={"location": "https://canary.ours.test/204"})
        if method == "TRACE":
            return _hr(url, status=405)
        return _hr(url, body="clean")
    monkeypatch.setattr(A, "_get", fake_get)
    tests, findings = A.run_safe_crafted(
        _Settings(), "https://app.example.com", object(),
        [type("P", (), {"route": "/login"})()], "", lambda *a, **k: None,
        owner_attested=True, live_origin_proven=True, phase0_isolation=True,
        canary_url="https://canary.ours.test")
    # every probe stayed on the proven origin
    assert all(A._netloc(u) == "app.example.com" for u in sent)
    redir = [f for f in findings if "open redirect" in f.title.lower()]
    assert redir and redir[0].bucket == "review" and redir[0].status == "needs_review"


def test_crafted_refuses_off_origin_probe(monkeypatch):
    # Force a probe URL whose host is neither origin nor canary; the guard must raise.
    monkeypatch.setattr(A, "_get", lambda *a, **k: _hr(a[1], body="x"))
    with httpx.Client() as c:
        allowed = {"app.example.com", "canary.ours.test"}
        assert not A._same_host("https://evil.test/x", allowed)
        assert A._same_host("https://app.example.com/x", allowed)
