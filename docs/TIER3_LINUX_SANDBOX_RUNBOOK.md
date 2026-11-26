# Tier 3 — Linux sandbox host runbook

**Audience:** the engineer standing up the Tier-3 active-security sandbox host.
**Goal:** a clean Linux host that runs the intrusive suite (ZAP/Nuclei/sqlmap + two-identity BOLA)
against a disposable copy of the client's app, with egress **structurally sealed** and re-proven every
run. This is the operational half of `qaplatform/sandbox/`; the code half is already built and tested.

> **Do NOT use the current pods365 server** until it is clean-rebuilt — it was actively compromised
> on 2026-11-25 (see `../pods365-incident-2026-11-13/REINFECTION-kworkerd-2026-11-25.md`). Running
> offensive tooling on a compromised host voids the entire isolation guarantee. Use a fresh host.

---

## Shared-host mode (KVM VM isolation) — the validated design for THIS deployment

The host we're deploying on is **not** dedicated: it runs ~45 production containers (medical PHI among
them — Life Sadx, precise-tbm — plus keycloak and many DBs). So the sandbox is isolated inside a
**dedicated KVM VM** (its own kernel), and the whole Tier-3 stack (gVisor runsc + the disposable app
copy + ZAP/Nuclei/sqlmap + BOLA) runs *inside* that VM. This design was adversarially reviewed on
2026-11-25 (all three lenses found false-seal holes in a naive version); the notes below encode the
fixes. **On this host, use this section, NOT §2's global `policy drop`.**

**Pinned to this host** (from recon): LAN `192.168.0.0/24` on `eno1` (gw `192.168.0.1`); Docker
occupies almost all of `172.16/12` and `192.168.16→176`; `10.0.0.0/8` is free → the sandbox bridge
uses **`10.73.0.0/24`** (collision-free). libvirt's default `192.168.122.0/24` would clash with the
`mm-edge` net and must **not** be used. No IPv6 internet route.

### Four structural layers
- **L1 VM boundary** — a real guest kernel via the host's `/dev/kvm`. Nested virt stays OFF; gVisor
  inside uses the userspace *systrap* platform (no `/dev/kvm` needed in the guest).
- **L2 host seal (immutable from the guest)** — isolated libvirt net + an independent host-level
  nftables table scoped to the sandbox bridge. The authoritative control.
- **L3 guest docker `--internal` net** — no gateway; scanners/app can't leave it.
- **L4 gVisor runsc** — userspace kernel confines scanner syscalls.

### The host seal — SHARED-HOST-SAFE
A global `policy drop` forward chain (what §2 shows for a dedicated host) would sever **production,
Docker, and other-VM forwarding** — the same "closed it too broadly" blast radius as the earlier
DB-port outage. Instead: an independent table, **`policy accept`**, with drops **scoped to the sandbox
bridge** (a netfilter `drop` in any base chain is final, so it still wins over Docker/libvirt without
editing their rules). It drops in **both** hooks — FORWARD (internet / LAN / metadata v4+v6) **and**
INPUT (guest→host: Postgres:5434, Grafana:3000, every co-hosted app, `:22`) — because an isolated
libvirt net still lets the guest reach the host OS. A per-subnet belt rule survives a bridge rename.

```bash
sudo install -d -m 755 /etc/nftables.d
sudo tee /etc/nftables.d/sandbox-seal.nft >/dev/null <<'NFT'
#!/usr/sbin/nft -f
# Independent, shared-host-safe seal for the sandbox VM bridge (virbr-sbx, guest subnet 10.73.0.0/24).
# NEVER `flush ruleset` here — it would wipe Docker + libvirt too. Idempotent add/delete/define:
add table inet sandbox_seal
delete table inet sandbox_seal
table inet sandbox_seal {
    chain forward {
        type filter hook forward priority -150; policy accept;
        ip saddr 10.73.0.0/24 counter drop          # belt: survives a bridge rename/typo
        iifname "virbr-sbx" counter drop             # guest -> internet/LAN/metadata (inet = v4+v6)
        oifname "virbr-sbx" ct state new counter drop
    }
    chain input {
        type filter hook input priority -150; policy accept;
        ip saddr 10.73.0.0/24 counter drop          # belt
        iifname "virbr-sbx" counter drop             # guest -> Postgres:5434/Grafana:3000/co-hosted/:22
    }
}
NFT
sudo nft -f /etc/nftables.d/sandbox-seal.nft
sudo nft list table inet sandbox_seal                # confirm; drop counters start at 0
```
Persist it in its OWN systemd oneshot unit (`After=docker.service libvirtd.service virtnetworkd.service`),
never via the stock `nftables.service` if its `/etc/nftables.conf` begins with `flush ruleset`.

### Isolated network — no dnsmasq reachable, static gateless guest NIC
Define the network with an `<ip>` (host addressable at `10.73.0.1` for the proof), `<dns enable='no'/>`
and **no `<dhcp>`**; give the guest a **static `10.73.0.2/24`** NIC with **no gateway, no nameserver**.
The unconditional INPUT drop then needs no DHCP/DNS exception, and the guest can't reach any dnsmasq.
`sysctl net.ipv6.conf.virbr-sbx.disable_ipv6=1` so there's no v6 segment to leak on. Manage the guest
over the **QEMU guest agent** (`scripts/sbx-exec.sh`, virtio-serial, no network channel; `virsh console`
as break-glass) so the seal needs no `established,related` accept
(which a conntrack ALG helper could otherwise abuse). Pull findings via a virtio-fs share or a
controlled provisioning re-attach — never over the sealed NIC.

### Lifecycle: provision-with-NAT → cut → sealed
Attach a *temporary* second NIC on a throwaway NAT network ONLY to apt-install runsc/docker and pull
the scanner + app images; then **cut**: `virsh detach-interface … --live --config` (BOTH flags), then
`net-destroy` + `net-autostart --disable` + `net-undefine` the NAT net. Re-provision later by
re-attaching + cutting again — never punch a hole in the sealed bridge. The host seal does NOT cover
the NAT bridge, so a lingering prov NIC = real egress; the `domiflist` gate below catches it.

### Proof — TWO vantages, every run, fail-closed (what the review fixed)
1. **By-hand from the guest console** — every probe must fail, then confirm the host **drop counters
   incremented** (zero counters while probes "fail" means they never left the guest = NOT proof):
   ```bash
   # inside the guest (sudo virsh console sandbox-vm):
   for hp in 169.254.169.254:80 1.1.1.1:443 10.73.0.1:5434 10.73.0.1:3000 192.168.0.100:22; do
     nc -w3 "${hp%:*}" "${hp##*:}" </dev/null && echo "REACHABLE(FAIL): $hp" || echo "blocked ok: $hp"
   done
   nc -w3 fd00:ec2::254 80 </dev/null && echo "v6 REACHABLE(FAIL)" || echo "v6 blocked ok"
   nslookup example.com >/dev/null 2>&1 && echo "DNS REACHABLE(FAIL)" || echo "DNS blocked ok"
   # back on the HOST:
   sudo nft list table inet sandbox_seal     # the drop-rule counters MUST be > 0
   sudo virsh domiflist sandbox-vm            # MUST show ONLY the sealed 10.73.0.x NIC
   ```
2. **Automated canary, BOTH vantages** — `qaplatform/sandbox/canary.py` was hardened 2026-11-25 to
   TCP-connect (not HTTP, so Postgres:5434 can't false-seal), to probe v4+v6 metadata + public host +
   DNS egress, and to accept host-service `extra_targets`. Run `run_isolation_preflight`:
   - from the **guest MAIN netns** with `extra_targets=[("host-postgres","tcp://10.73.0.1:5434"),
     ("host-grafana","tcp://10.73.0.1:3000"),("host-ssh","tcp://192.168.0.100:22")]` → proves **L2**, and
   - from inside **docker `--internal`** (the existing `DockerSandbox.prove_isolation`) → proves **L3**.

   Gate `run_intrusive` on **both** proofs plus the `domiflist`/counter asserts above.

### Pinned stack (verified on this host 2026-11-26)
| Component | Pin |
|---|---|
| gVisor runsc | `release-20261123.1` — default Docker runtime in the guest (container kernel reports `4.19.0-gvisor`) |
| Docker (guest) | `29.1.3` |
| Probe image | `curlimages/curl:8.11.1@sha256:c1fe1679c34d9784c1b0d1e5f62ac0a79fca01fb6377cdd33e90473c6f9f9a69` (busybox `nc` + `nslookup`) |
| ZAP | `zaproxy/zap-stable@sha256:9624669db72f54d86c4b46a7064518bd9bf79d8c61a4c31befa9923489f328af` |
| Nuclei | `v3.11.1` — `projectdiscovery/nuclei@sha256:582d5546902e67052097cb2d07296c642d50a1afc5e44623cb038845df9a32eb` (≥ 3.10.0 floor) |
| sqlmap | `1.10.11` — local `qa/sqlmap:local`, built from PyPI on `python:3.12-slim` (no third-party image) |
| Calibration target | OWASP Juice Shop `bkimminich/juice-shop@sha256:adaf6a6ca50f772dff7d2fe56972c659e81a61e0dbbe607c2b39fefd436e6153` |

Nuclei templates are pre-fetched into the `nuclei-templates` volume before the cut (no fetch is possible
after). Guest auto-updates (`apt-daily*`, `unattended-upgrades`) are disabled — the sealed guest never
self-modifies. Provisioning-time controls passed: default-bridge probe CONNECTED, `--internal` BLOCKED.

### Control channel + the gate
- Host→guest: `sudo sbx-exec <abs-path> [args]` (`scripts/sbx-exec.sh`; QEMU guest agent, no network).
- Two-vantage gate, inside the guest (`qaplatform/sandbox/two_vantage.py`, exit 0 only if BOTH vantages
  prove isolation):
  ```bash
  sudo sbx-exec /usr/bin/env PYTHONPATH=/opt/qa python3 -m qaplatform.sandbox.two_vantage \
    --host-target host-ssh=tcp://10.73.0.1:22 --host-target host-http=tcp://10.73.0.1:80 \
    --host-target host-pg-15433=tcp://10.73.0.1:15433 --host-target host-postgres=tcp://10.73.0.1:5434 \
    --host-target lan-gw=tcp://192.168.0.1:80 --host-target lan-host-ssh=tcp://192.168.0.100:22
  ```
  Host ports 22/80/15433 are LISTENING on `0.0.0.0` and ufw-allowed, so they would connect without the
  seal: a BLOCKED there is the seal doing the work (and the drop counters must rise).
- Before the cut, the same command must report `isolated: false` (prov0 still has internet) — that is the
  positive control proving vantage A can see egress.

### Proof record — host `pods365`, 2026-11-26 (re-run anytime: `scripts/sandbox-proof.sh`)
| Test | Result |
|---|---|
| Positive control (pre-cut, prov0 live) | gate `isolated:false` via vantage A — `public-host-v4`, `dns-egress` reachable; all `10.73.0.1` host ports (22/80/15433/5434 — listening + ufw-allowed) BLOCKED by the seal |
| Host gate after cut | exactly one NIC (`sandbox-sealed`); `sandbox-prov` undefined; guest agent up in ~10 s |
| Gate post-cut | `isolated:true` — A (guest main netns) 11/11 blocked, B (docker `--internal`) 11/11 blocked |
| **Adversarial guest** (root adds default route via host + spoofed src `10.99.0.5`) | gate still `isolated:true` (host seal, not the guest's missing route, does the blocking); spoofed probes to `1.1.1.1:443` and host `:22` blocked; `iifname "virbr-sbx"` drops forward=4 / input=4 (the subnet belt can't match a spoofed source — the interface rules are proven independently). Host `rp_filter` = 2 (loose), so spoofed packets genuinely reached the rules |
| **Negative test** (hot-added real NAT NIC) | gate **refused** (`public-host-v4`, `lan-gw`, `lan-host-ssh` reachable); host gate saw 2 NICs; restored afterwards |
| Final | sealed, one NIC, gate `isolated:true` |

Notes: `br_netfilter` is not loaded on this host. With no guest route, a few SYNs per run land in the
**forward** chain rather than input — all dropped, attribution still open. Guest IPv6 is held off by a
netplan `link-local: []` file (`/etc/netplan/60-sandbox-sealed.yaml`) with cloud-init network management
disabled; systemd-networkd otherwise re-enables link-local IPv6 at boot despite the sysctl.

Provisioning gotchas seen: first-boot `unattended-upgrades` holds the dpkg lock (use
`-o DPkg::Lock::Timeout=900`); never hand-copy a binary payload into a paste — generate the paste file
from the commit and verify its sha256 (a hand-copied base64 blob failed with `invalid input`).

### Negative test (prove it fails closed)
Hot-add a NAT NIC (`virsh attach-interface … --source default --live`): real egress appears, and the
guest-main-netns canary MUST now raise `IsolationFailure`. Detach to restore. Only once that holds
does Phase 3c switch on for a real client app.

---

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

> ⚠️ **SINGLE-DEDICATED-HOST ONLY.** The `policy drop` forward chain below is safe only when nothing
> else uses the host's FORWARD path. On a shared host (production containers / other VMs present — e.g.
> our current box) a global forward drop severs their forwarding. Use **Shared-host mode** above (a
> `policy accept` table with drops scoped to the sandbox bridge) instead.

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
