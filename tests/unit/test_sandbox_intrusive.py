"""Tier 3 Phase 3c host-independent logic: two-identity model + BOLA/IDOR oracle.

No scanners run here. The BOLA oracle is deterministic (B gets A's object => broken auth) and must not
false-positive when B merely gets its OWN object, and must scope-lock to the sandbox endpoint.
"""
import json

import pytest

from qaplatform.sandbox.bola import BolaConfig, ObjectEndpoint, body_signature, run_bola
from qaplatform.sandbox.identities import Identity, headers_from_storage_state


# ---------- identities ----------
def test_headers_from_storage_state(tmp_path):
    ss = {
        "cookies": [{"name": "sid", "value": "abc"}, {"name": "csrf", "value": "z"}],
        "origins": [{"origin": "https://app", "localStorage": [
            {"name": "access_token", "value": "aaa.bbb.ccc"},
            {"name": "theme", "value": "dark"},
        ]}],
    }
    p = tmp_path / "ss.json"
    p.write_text(json.dumps(ss))
    h = headers_from_storage_state(p)
    assert h["Cookie"] == "sid=abc; csrf=z"
    assert h["Authorization"] == "Bearer aaa.bbb.ccc"


def test_headers_from_storage_state_cookie_only(tmp_path):
    p = tmp_path / "ss.json"
    p.write_text(json.dumps({"cookies": [{"name": "sid", "value": "x"}], "origins": []}))
    h = headers_from_storage_state(p)
    assert h == {"Cookie": "sid=x"}


def test_headers_from_bad_state(tmp_path):
    p = tmp_path / "ss.json"
    p.write_text("not json")
    assert headers_from_storage_state(p) == {}


# ---------- body signature ----------
def test_signature_ignores_volatile_fields():
    a = json.dumps({"id": 1, "name": "A", "updated_at": "2026-01-01"})
    b = json.dumps({"id": 1, "name": "A", "updated_at": "2026-12-31"})
    assert body_signature(a) == body_signature(b)      # volatile field ignored
    c = json.dumps({"id": 2, "name": "B"})
    assert body_signature(a) != body_signature(c)


# ---------- BOLA oracle ----------
OWNER = Identity("owner", {"Cookie": "sid=A"}, user_id="a@x")
ATTACKER = Identity("attacker", {"Cookie": "sid=B"}, user_id="b@x")
BASE = "http://10.88.0.2:3000"
A_OBJECT = json.dumps({"id": 1001, "owner": "a@x", "total": 42})


def _cfg(endpoints, anon=True):
    return BolaConfig(base_url=BASE, owner=OWNER, attacker=ATTACKER, endpoints=endpoints, include_anonymous=anon)


def test_bola_detected_for_other_user():
    def req(method, url, headers):
        return (200, A_OBJECT, {})   # everyone gets A's object -> broken
    f = run_bola(req, _cfg([ObjectEndpoint("GET", "/api/orders/1001", object_id="1001")]))
    assert len(f) == 1 and "another authenticated user" in f[0].title
    assert f[0].severity == "high" and f[0].bucket == "problem" and "API1:2023" in f[0].standard_ref


def test_bola_detected_for_anonymous():
    def req(method, url, headers):
        # owner + anon get A's object; attacker (sid=B) is correctly refused
        if headers.get("Cookie") == "sid=B":
            return (403, "", {})
        return (200, A_OBJECT, {})
    f = run_bola(req, _cfg([ObjectEndpoint("GET", "/api/orders/1001", object_id="1001")]))
    assert len(f) == 1 and "unauthenticated attacker" in f[0].title


def test_no_bola_when_attacker_gets_own_object():
    def req(method, url, headers):
        if headers.get("Cookie") == "sid=A":
            return (200, A_OBJECT, {})
        return (200, json.dumps({"id": 1001, "owner": "b@x", "total": 7}), {})  # B's own, different body
    f = run_bola(req, _cfg([ObjectEndpoint("GET", "/api/orders/1001", object_id="1001")], anon=False))
    assert f == []


def test_no_bola_when_refused():
    def req(method, url, headers):
        return (200, A_OBJECT, {}) if headers.get("Cookie") == "sid=A" else (403, "", {})
    f = run_bola(req, _cfg([ObjectEndpoint("GET", "/api/orders/1001", object_id="1001")], anon=False))
    assert f == []


def test_skip_when_owner_cannot_fetch():
    def req(method, url, headers):
        return (404, "", {})
    f = run_bola(req, _cfg([ObjectEndpoint("GET", "/api/orders/9999", object_id="9999")]))
    assert f == []


def test_collection_endpoint_skipped():
    def req(method, url, headers):
        return (200, A_OBJECT, {})
    f = run_bola(req, _cfg([ObjectEndpoint("GET", "/api/orders", object_id="")]))  # no object id
    assert f == []


def test_scope_lock_rejects_off_host():
    def req(method, url, headers):
        return (200, A_OBJECT, {})
    # an absolute path that escapes the sandbox host must be refused
    cfg = _cfg([ObjectEndpoint("GET", "http://evil.example.com/api/orders/1", object_id="1")])
    with pytest.raises(RuntimeError):
        run_bola(req, cfg)


# ---- BOLA volatile-field stripping (camelCase, for Juice Shop / Sequelize) ----
def test_bola_body_signature_ignores_camelcase_timestamps():
    from qaplatform.sandbox.bola import body_signature
    owner_read = '{"id":42,"items":[1,2],"createdAt":"2026-11-26T10:00:00Z","updatedAt":"2026-11-26T10:00:00Z"}'
    attacker_read = '{"id":42,"items":[1,2],"createdAt":"2026-11-26T10:05:11Z","updatedAt":"2026-11-26T10:05:12Z"}'
    # same object, different timestamps -> same signature -> BOLA match is not missed
    assert body_signature(owner_read) == body_signature(attacker_read)
    # a genuinely different object still differs
    assert body_signature(owner_read) != body_signature('{"id":99,"items":[7],"createdAt":"x"}')
