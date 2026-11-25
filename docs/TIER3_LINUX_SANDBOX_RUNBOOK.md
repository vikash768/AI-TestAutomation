# Tier 3 — Linux sandbox host runbook

**Audience:** the engineer standing up the Tier-3 active-security sandbox host.
**Goal:** a clean Linux host that runs the intrusive suite (ZAP/Nuclei/sqlmap + two-identity BOLA)
against a disposable copy of the client's app, with egress **structurally sealed** and re-proven every
run. This is the operational half of `qaplatform/sandbox/`; the code half is already built and tested.

> **Do NOT use the current pods365 server** until it is clean-rebuilt — it was actively compromised
> on 2026-11-25 (see `../pods365-incident-2026-11-13/REINFECTION-kworkerd-2026-11-25.md`). Running
> offensive tooling on a compromised host voids the entire isolation guarantee. Use a fresh host.

## 0. Prerequisites
- Clean Ubuntu 24.04, dedicated to this (not shared with production apps or secrets).
- Docker Engine. For the strongest rung, `/dev/kvm` (the box has it) for Firecracker; gVisor needs no KVM.
- No production credentials anywhere on this host.

## 1. Pick the isolation runtime

| Runtime | Boundary | Needs | Use |
|---|---|---|---|
| **gVisor / `runsc`** (recommended baseline) | user-space kernel intercepts syscalls — far stronger than runc | Linux 5.6+, no `/dev/kvm` | drop-in Docker runtime; `DockerSandbox` works with `--runtime=runsc` |
| **Firecracker** (strongest) | real microVM over KVM, separate guest kernel | `/dev/kvm` + tap/rootfs plumbing | when you want hardware virt; pin **v1.13.1** |

Recommendation: **gVisor first** (lighter, drop-in, enough for running scanner binaries with no egress), Firecracker later for the hardest targets.

### Install gVisor (runsc)
```bash
sudo apt-get update && sudo apt-get install -y apt-transport-https ca-certificates curl gnupg
curl -fsSL https://gvisor.dev/archive.key | sudo gpg --dearmor -o /usr/share/keyrings/gvisor-archive-keyring.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/gvisor-archive-keyring.gpg] https://storage.googleapis.com/gvisor/releases release main" | sudo tee /etc/apt/sources.list.d/gvisor.list
sudo apt-get update && sudo apt-get install -y runsc
sudo runsc install && sudo systemctl reload docker
docker run --rm --runtime=runsc hello-world   # verify
```
Pin the installed `runsc` version (date-versioned YYYYMMDD.PATCH) for reproducibility.

## 2. Seal egress — the real guarantee is kernel-level, proven by the canary

`docker network create --internal` is **defence-in-depth, not the sole control.** The authoritative
seal is an nftables default-deny in the **FORWARD** path (container traffic traverses the host FORWARD
hook / Docker's `DOCKER-USER` chain — **not** OUTPUT, which only catches host-local processes):

```bash
sudo nft add table inet sandbox
sudo nft 'add chain inet sandbox fwd { type filter hook forward priority -150 ; policy drop ; }'
sudo nft 'add rule inet sandbox fwd ct state established,related accept'
# leave it fully sealed; the app-under-test lives on the SAME internal docker network as the scanners,
# so no forward rule to the target is needed. Do NOT punch a hole to the internet.
```
Then the platform's **fail-closed canary** (`qaplatform/sandbox/canary.py`) runs from *inside* the
sandbox before any scan and ABORTS unless cloud-metadata (169.254.169.254), an arbitrary public host,
and our own canary are all provably unreachable. Absence of proof = abort. This is re-run every time.

## 3. Build the scanner worker image (pinned)
Add to the worker Dockerfile (a dedicated image, pulled/built on this host, never on the internal net):
- **ZAP**: use `zaproxy/zap-stable` (or `ghcr.io/zaproxy/zaproxy:stable`); run headless with
  `zap.sh -cmd -autorun /zap/wrk/plan.yaml`. The platform builds the AF plan (`build_zap_plan`) and
  reads `zap-report.json` (template **`traditional-json-plus`** — the only JSON template with
  request+response evidence).
- **Nuclei**: pin **≥ 3.10.0** (fixes the `-dast` untrusted-template RCE, CVE-2026-76802). Run with
  `-dast -ni` (disable the public interactsh/OAST pool) and a **validated** tag list (`nuclei -tgl`
  before trusting any `-tags`). The platform builds the command (`build_nuclei_cmd`) and parses the
  `-jle` JSONL.
- **sqlmap**: run the REST API (`sqlmapapi -s`), set options with `--technique=BEUT` (boolean/error/
  union/time — all read-only; **omits `S` stacked queries**) and **never `--dump`**. The platform
  builds the option set (`build_sqlmap_options`) and parses the injection block from `/scan/<id>/log`.

## 4. Wire it into the platform
Behind the existing `Sandbox` interface:
1. `DockerSandbox(spec)` — but run containers with `--runtime=runsc` (extend `_caps()` to add it on the
   prod host), or implement `FirecrackerSandbox(Sandbox)` for microVMs.
2. `sb.start()` → brings the client's app up on the internal network, returns the internal `EndpointInfo`.
3. `proof = sb.prove_isolation(canary_url)` → **raises `IsolationFailure` and aborts if egress is open or unproven.**
4. `run_intrusive(endpoint, proof, events=…, zap_runner=…, nuclei_runner=…, sqlmap_runner=…, bola=…, bola_request_fn=…)`
   — each runner is `sb.exec([...])` bound to the sandbox endpoint; results are normalized to
   `FindingRecord` and flow to Grafana like every other finding. `run_intrusive` calls
   `require_isolation(proof)` first, so no tool fires without the proof.

## 5. Before pointing at a real client repo — red-team the seal
Do NOT run against any third-party repo until you have demonstrated, on this exact stack:
- the canary preflight ABORTS when you deliberately add a route to the internet (prove it fails closed), and
- with the seal in place, a container on the sandbox network cannot reach the internet, the metadata IP,
  the platform's own Postgres/Grafana, or any other host — verified by hand, not just by the canary.

Only once that holds does Phase 3c switch on. Until then the harness + normalizers are built and unit-tested,
but the intrusive suite stays gated.

## Safety invariants (unchanged, non-negotiable)
- Sandbox-only: intrusive traffic never touches a live production origin.
- Fail-closed: no `IsolationProof` ⇒ no intrusive traffic.
- No data exfiltration from the target (sqlmap confirms, never dumps).
- Findings are human-reviewed recommendations; the platform reports, it does not fix the client's app.
