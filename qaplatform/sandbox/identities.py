"""Two authorised sandbox identities for object-level authorization testing (BOLA/IDOR).

Scanners can't find broken object-level authorization — it needs two real sessions and knowledge of
which object belongs to whom. We capture TWO authorised accounts in the sandbox (A = owner, B = a
second legitimate user acting as attacker) and derive the auth material each one sends, so a probe
can replay A's object request as B and as anon. Both accounts are legitimate test accounts the client
authorised; nothing here brute-forces or steals a session.

`capture_identities` reuses explore/browser.login (needs a live sandbox app, so it runs on the host).
`headers_from_storage_state` is pure and testable: it turns a Playwright storage_state.json (cookies +
localStorage JWT) into the HTTP headers that identity sends.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Identity:
    label: str                                  # 'owner' | 'attacker'
    headers: dict = field(default_factory=dict)  # auth headers this identity sends (Cookie, Authorization…)
    user_id: str = ""                           # this identity's own id, when known (tells 'my data' from A's)
    storage_state_path: str = ""


# localStorage keys that commonly hold a bearer token.
_TOKEN_KEYS = ("token", "access_token", "accesstoken", "jwt", "id_token", "authtoken", "auth_token")


def headers_from_storage_state(path: str | Path) -> dict:
    """Build the HTTP headers a browser with this storage_state would send: a Cookie header from all
    cookies, and an Authorization: Bearer header if a JWT-looking value sits in localStorage."""
    try:
        data = json.loads(Path(path).read_text())
    except Exception:
        return {}
    headers: dict = {}

    cookies = data.get("cookies") or []
    cookie_pairs = [f"{c.get('name')}={c.get('value')}" for c in cookies if c.get("name")]
    if cookie_pairs:
        headers["Cookie"] = "; ".join(cookie_pairs)

    # Playwright storage_state: origins[].localStorage[]{name,value}
    for origin in data.get("origins") or []:
        for item in origin.get("localStorage") or []:
            name = (item.get("name") or "").lower()
            val = item.get("value") or ""
            if "authorization" not in headers and (name in _TOKEN_KEYS or name.endswith("token")):
                tok = val.strip().strip('"')
                if tok.count(".") == 2 or len(tok) > 20:   # JWT-ish or opaque bearer
                    headers["Authorization"] = tok if tok.lower().startswith("bearer ") else f"Bearer {tok}"
    return headers


def identity_from_storage_state(label: str, path: str | Path, user_id: str = "") -> Identity:
    return Identity(label=label, headers=headers_from_storage_state(path), user_id=user_id,
                    storage_state_path=str(path))


def capture_identities(browser_ctx_factory, live_url, creds_a, creds_b, settings, run_dir,
                       login_path="/login"):
    """Host-side: log in twice to capture two storage_states. creds_{a,b} = (email, password).
    Returns (Identity owner, Identity attacker). Runs only against a sandbox app (needs live login)."""
    from qaplatform.explore.browser import login  # local import; host-only path
    out = []
    for label, (email, password), sub in (("owner", creds_a, "a"), ("attacker", creds_b, "b")):
        ctx = browser_ctx_factory()
        sub_dir = Path(run_dir) / f"identity_{sub}"
        sub_dir.mkdir(parents=True, exist_ok=True)
        res = login(ctx, live_url, email, password, settings, sub_dir, login_path=login_path)
        if not res.success or not res.storage_state_path:
            raise RuntimeError(f"could not capture the {label} identity: {res.message}")
        out.append(identity_from_storage_state(label, res.storage_state_path, user_id=email))
    return out[0], out[1]
