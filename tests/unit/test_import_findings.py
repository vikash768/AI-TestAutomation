"""The sealed-sandbox findings importer: a findings.json becomes a Run + Finding rows a dashboard reads.

Uses an in-memory SQLite DB (no Postgres/Docker), so it proves the import path end to end offline.
"""
from scripts.import_findings import import_run, load_findings


SMOKE = {
    "stats": {"run_id": "smoke1", "tools": ["bola", "sqlmap"], "findings_total": 1,
              "by_bucket": {"problem": 1, "review": 0, "info": 0}},
    "findings": [{
        "fingerprint": "6d1eab47f0351d9be2f2", "route": "/rest/basket/6", "category": "security",
        "severity": "high", "title": "Broken object-level authorization at /rest/basket/6",
        "description": "Another user's object was returned verbatim.", "expected": "401/403/404",
        "observed": "owner 200; attacker 200 with owner body",
        "standard_ref": "OWASP API1:2023 / CWE-639", "viewport": "", "confidence": 0.9,
        "reproduced_n": 1, "reproduced_m": 1, "status": "reported", "bucket": "problem",
        "evidence": [{"type": "requests", "items": [{"method": "GET", "status": 200}]}],
        "component_key": None, "test_key": None,
    }],
}


def test_load_findings_tolerates_extra_keys():
    data = {"findings": [dict(SMOKE["findings"][0], extra_unknown_key="ignored")]}
    fs = load_findings(data)
    assert len(fs) == 1 and fs[0].route == "/rest/basket/6" and fs[0].bucket == "problem"


def test_import_creates_run_and_findings(tmp_path):
    url = f"sqlite:///{tmp_path}/qa.db"
    run_id, summary = import_run(SMOKE, project="OWASP Juice Shop", live="(sealed sandbox)",
                                 tier="full", database_url=url)
    assert run_id and summary["findings_total"] == 1
    assert summary["findings_by_severity"]["high"] == 1

    # the row is really queryable the way a dashboard reads it
    from sqlalchemy import text
    from qaplatform.db.session import session
    db = session(url)
    try:
        run = db.execute(text("SELECT project, status, options FROM runs WHERE id=:i"),
                         {"i": run_id}).one()
        assert run[0] == "OWASP Juice Shop" and run[1] == "done"
        f = db.execute(text("SELECT route, bucket, severity, category FROM findings WHERE run_id=:i"),
                       {"i": run_id}).one()
        assert f == ("/rest/basket/6", "problem", "high", "security")
    finally:
        db.close()
