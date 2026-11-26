# Demo runbook — AI-Testing Automation

**Audience:** senior managers (greenlight + progress). **Length:** ~12 min + Q&A.
**Surfaces shown:** Grafana dashboards (the report), one live finding, the sealed-lab proof (safety), the deck (`AI-Testing-Automation.pdf`).

The plan is **pre-run tonight, live re-run ready**: everything is populated and verified the night before, and in the room you *walk* the results and kick off one short live moment. Nothing load-bearing depends on a 6-minute wait or the network behaving.

---

## Current state (already done 2026-11-26)

The Mac stack is up and populated — in the room you can open Grafana and present immediately:
- Grafana `localhost:3000` (admin/admin), dashboards **QA Runs / QA Findings / QA Components / QA Categories**.
- **TrackPilot** run `b2644d2c5cac` — 20 findings (functional demo).
- **OWASP Juice Shop** run `3f7d33576455` — the IDOR/BOLA finding (attack demo), imported from the sealed VM.
- 15 **lifesadx** runs available as a medical-app example.

Steps 1–3 below are only needed if you restart the Mac, want a *fresh* run on stage, or want the updated
Juice Shop run (with sqlmap's SQLi) once `smoke2` lands. Step 4 (the live proof) should be re-checked the day of.

## Part A — Tonight (prep, ~30–45 min)

### 1. Bring up the platform (Mac)
```bash
cd ~/Desktop/AI-TestAutomation
open -a Docker                       # start Docker Desktop, wait for it
docker compose up -d                 # postgres, api, worker, prometheus, grafana
docker compose ps                    # all healthy
open http://localhost:3000           # Grafana — admin / admin
```
The `qa_pgdata` volume persists, so any earlier TrackPilot runs are already in the dashboards.

### 2. A functional run in Grafana (TrackPilot)
If the dashboards already show a TrackPilot run, skip this. Otherwise run one (Tier 1+2):
```bash
# .env supplies the repo token + target; see project-env-gotchas (unset SELENIUM_REMOTE_URL)
source .env; unset SELENIUM_REMOTE_URL
python -m qaplatform.cli run --live "$TARGET_LIVE_URL" --repo "$REPO_URL" --project TrackPilot
```
Watch the Runs dashboard fill (pages, components, tests, findings).

### 3. The attack run in Grafana (Juice Shop, from the sealed VM)
Pull the findings bundle from the server and import it into the SAME dashboards:
```bash
# on the server: the run already wrote /opt/qa/out/<id>/findings.json
sudo sbx-pull /opt/qa/out/smoke2/findings.json ~/juice-findings.json   # (run on the server; or scp it over)
# on the Mac:
python scripts/import_findings.py ~/juice-findings.json --project "OWASP Juice Shop" --live "(sealed sandbox)"
```
Grafana → Findings dashboard, filter project = **OWASP Juice Shop** → the IDOR/BOLA finding with evidence.

### 4. Confirm the safety showpiece is green
On the server, so the live proof is reliable:
```bash
sudo bash ~/.../scripts/sandbox-proof.sh    # expect: ALL CHECKS PASSED
```

### 5. Have open and ready in tabs
- Grafana **Runs**, **Findings**, **Categories** dashboards.
- A terminal SSH'd into the server (for the live proof).
- `AI-Testing-Automation.pdf`.

---

## Part B — In the room (the script)

| Time | Beat | What you show / say |
|---|---|---|
| 0:00 | **Hook** (deck 1–3) | "We built a platform that tests our own apps the way a QA team *and* an attacker would — automatically — and reports real, reproduced bugs. One input: a URL or a repo." |
| 1:30 | **The report** (Grafana, Runs) | Open the **TrackPilot** run. "19 pages mapped, 287 components, 488 tests — all automatic." Point at the findings count, bucketed Problem / Review / Info. |
| 3:30 | **A real functional bug** (Findings) | Open the **logout-session** finding: expected vs observed, the evidence, the reproduction. "It found this, reproduced it, and told us where in the code." |
| 5:30 | **A real vulnerability** (Findings, filter Juice Shop) | Open the **IDOR / BOLA** finding: "One logged-in user read another user's basket. Owner got 200, attacker got 200 with the owner's data. Confirmed, not guessed — scored against the app's known vulnerabilities." |
| 7:30 | **Why it's safe** (live, server) | `sudo scripts/sandbox-proof.sh`. Narrate: "The offensive tools run inside a disposable VM whose network is sealed. This re-proves — every run — that they can reach only the throwaway copy. We even tried to break out from inside; it held. Your 50+ production services ran untouched throughout." |
| 10:00 | **Where it goes + the ask** (deck 8–9) | Auto-fix, native apps, >90% precision. The ask: a clean dedicated host, time to productize, a green light to roll across the portfolio. |
| 11:30 | **Close** | "We already find real bugs and real vulnerabilities, safely and automatically. Let's point it at everything." |

### The one live moment
Step 7:30 (`sandbox-proof.sh`) is the live beat — it's fast (~1–2 min), visual, and it's the hardest thing to fake, so it lands the safety story. Everything else is pre-populated.

### If something misbehaves
- **Grafana/live run glitches:** the dashboards are already populated — just walk them; skip any live run.
- **Server unreachable for the proof:** show the committed proof record in `docs/TIER3_LINUX_SANDBOX_RUNBOOK.md` (the "Proof record" table) and the green `sandbox-proof.sh` output you captured in step 4.
- **Projector contrast:** Grafana → pick a light theme if the room is bright.

### Answers to expect
- *"Can it touch production?"* No — active security is sandbox-only and fail-closed; it refuses to run unless isolation is proven that run.
- *"False positives?"* Findings are bucketed; only reproduced ones are "Problem". Precision is scored against ground truth (the Juice Shop run) and is the headline metric we're driving to >90%.
- *"What about our mobile apps?"* Same engine, an app file instead of a URL — in progress.
- *"Does it fix things?"* Today it reports. Auto-fix (reviewed pull requests) is the next tier.
