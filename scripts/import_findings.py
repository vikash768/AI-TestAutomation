"""Import a Tier-3 attack run's findings.json (pulled from the sealed sandbox VM) into the platform
DB, so it appears in the SAME Grafana dashboards as the functional runs.

The in-guest orchestrator (qaplatform.sandbox.vm_run) writes
  /opt/qa/out/<run-id>/findings.json  ->  {"stats": {...}, "findings": [FindingRecord-as-dict, ...]}
which `scripts/sbx-pull.sh` copies to the host. This creates one Run row (project = the target, tier =
full) and persists its findings via report.writer.persist — exactly the path a live run uses.

Host-side (needs the platform deps + a reachable DB). Usage:
  python scripts/import_findings.py smoke2-findings.json --project "OWASP Juice Shop" --live "(sealed sandbox)"
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
from datetime import datetime, timezone

from qaplatform.db.models import Run
from qaplatform.db.session import init_db, session
from qaplatform.records import FindingRecord
from qaplatform.report.writer import persist

DEFAULT_DB = os.environ.get("DATABASE_URL", "postgresql+psycopg://qa:qa@localhost:5434/qa")


def load_findings(data: dict) -> list[FindingRecord]:
    fields = {f.name for f in dataclasses.fields(FindingRecord)}
    out = []
    for d in data.get("findings", []):
        out.append(FindingRecord(**{k: v for k, v in d.items() if k in fields}))
    return out


def import_run(data: dict, *, project: str, live: str, tier: str, database_url: str) -> tuple[str, dict]:
    findings = load_findings(data)
    init_db(database_url)
    db = session(database_url)
    try:
        now = datetime.now(timezone.utc)
        run = Run(project=project, repo_url="", live_url=live, status="done", stage="report",
                  progress=100, message="Imported from the Tier-3 sealed sandbox",
                  options={"tier": tier, "source": "tier3-sandbox"},
                  stats=data.get("stats", {}), started_at=now, finished_at=now)
        db.add(run)
        db.flush()
        summary = persist(db, run, [], [], [], findings)
        db.commit()
        return run.id, summary
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Import a sealed-sandbox findings.json into the platform DB.")
    p.add_argument("findings_json")
    p.add_argument("--project", default="OWASP Juice Shop")
    p.add_argument("--live", default="(sealed sandbox)")
    p.add_argument("--tier", default="full")
    p.add_argument("--database-url", default=DEFAULT_DB)
    a = p.parse_args(argv)
    try:
        data = json.load(open(a.findings_json))
    except Exception as e:
        print(f"could not read {a.findings_json}: {e}", file=sys.stderr)
        return 2
    run_id, summary = import_run(data, project=a.project, live=a.live, tier=a.tier,
                                 database_url=a.database_url)
    print(f"imported run {run_id} (project={a.project!r}, tier={a.tier}): {summary}")
    print(f"open Grafana -> Runs / Findings dashboards and filter project = {a.project!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
