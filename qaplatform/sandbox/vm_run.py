"""In-guest Tier-3 orchestrator — runs the intrusive suite against a disposable target INSIDE the
sealed VM, on a docker --internal network, and writes findings + a bundle to /opt/qa/out/<run-id>/.

Hard invariants (fail-closed):
  * A valid TWO-VANTAGE IsolationProof bound to the ACTUAL scan network gates every scanner. Vantage A
    = the guest main netns (proves the host seal); vantage B = a container on the scan net (proves the
    inner docker seal). If either proves reachable/inconclusive, nothing intrusive runs.
  * Every container runs with --pull never (a missing pinned image fails fast instead of attempting a
    registry pull that would hang against the seal) and a qa.run=<id> label (so a sweep reclaims orphans).
  * One try/finally: SIGTERM / wall-clock alarm raise, and teardown always runs.
  * sqlmap is confirm-only (build_sqlmap_argv enforces BEUT + no dump + target-host only).

This module shells out to docker; it is exercised on the host, not in unit tests. The pure pieces it
relies on (builders, normalizers, the two-vantage gate) are unit-tested. Stdlib-only.
"""
from __future__ import annotations

import argparse
import json
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

from qaplatform.records import FindingRecord
from qaplatform.sandbox.base import IsolationFailure
from qaplatform.sandbox.bola import BolaConfig, ObjectEndpoint, run_bola
from qaplatform.sandbox.identities import Identity
from qaplatform.sandbox.normalize import normalize_nuclei, normalize_sqlmap, normalize_zap
from qaplatform.sandbox.run import build_nuclei_cmd, build_sqlmap_argv, build_zap_plan, require_isolation
from qaplatform.sandbox.two_vantage import docker_internal_exec, local_exec, prove_two_vantage

OUT_ROOT = "/opt/qa/out"
PROBE_IMAGE = "curlimages/curl:8.11.1"


class Docker:
    """Thin docker CLI wrapper. Every created resource is labelled qa.run=<rid> for orphan sweeps."""

    def __init__(self, rid: str, binary: str = "docker"):
        self.rid = rid
        self.bin = binary
        self.label = f"qa.run={rid}"

    def _run(self, args: list[str], timeout: int = 120, check: bool = False) -> subprocess.CompletedProcess:
        p = subprocess.run([self.bin, *args], capture_output=True, text=True, timeout=timeout)
        if check and p.returncode != 0:
            raise RuntimeError(f"docker {' '.join(args[:3])}… failed: {(p.stderr or p.stdout).strip()[:300]}")
        return p

    def default_runtime(self) -> str:
        return self._run(["info", "-f", "{{.DefaultRuntime}}"]).stdout.strip()

    def image_present(self, ref: str) -> bool:
        return self._run(["image", "inspect", ref]).returncode == 0

    def volume_present(self, name: str) -> bool:
        return self._run(["volume", "inspect", name]).returncode == 0

    def net_create_internal(self, name: str) -> None:
        self._run(["network", "create", "--internal", "--label", self.label, name], check=True)

    def net_is_internal(self, name: str) -> bool:
        out = self._run(["network", "inspect", name, "-f", "{{.Internal}}"]).stdout.strip()
        return out == "true"

    def run_detached(self, name: str, net: str, image: str, args: list[str],
                     mounts: list[str] = (), env: list[str] = (), entrypoint: str | None = None,
                     user: str | None = None) -> None:
        cmd = ["run", "-d", "--name", name, "--label", self.label, "--network", net,
               "--restart", "no", "--pull", "never"]
        for m in mounts:
            cmd += ["-v", m]
        for e in env:
            cmd += ["-e", e]
        if user:
            cmd += ["--user", user]
        if entrypoint is not None:
            cmd += ["--entrypoint", entrypoint]
        cmd += [image, *args]
        self._run(cmd, check=True)

    def run_oneshot(self, net: str, image: str, args: list[str], mounts: list[str] = (),
                    env: list[str] = (), entrypoint: str | None = None, timeout: int = 1800) -> tuple[int, str, str]:
        cmd = ["run", "--rm", "--label", self.label, "--network", net, "--restart", "no", "--pull", "never"]
        for m in mounts:
            cmd += ["-v", m]
        for e in env:
            cmd += ["-e", e]
        if entrypoint is not None:
            cmd += ["--entrypoint", entrypoint]
        cmd += [image, *args]
        p = self._run(cmd, timeout=timeout)
        return p.returncode, p.stdout or "", p.stderr or ""

    def exec(self, name: str, argv: list[str], timeout: int = 60) -> tuple[int, str, str]:
        p = self._run(["exec", name, *argv], timeout=timeout)
        return p.returncode, p.stdout or "", p.stderr or ""

    def container_ip(self, name: str, net: str) -> str:
        fmt = "{{(index .NetworkSettings.Networks \"" + net + "\").IPAddress}}"
        return self._run(["inspect", "-f", fmt, name]).stdout.strip()

    def wait_exit(self, name: str, timeout_s: int, poll_s: int = 5) -> tuple[str, int]:
        waited = 0
        while waited < timeout_s:
            p = self._run(["inspect", "-f", "{{.State.Status}} {{.State.ExitCode}}", name])
            parts = (p.stdout or "").split()
            if len(parts) == 2 and parts[0] in ("exited", "dead"):
                return parts[0], int(parts[1])
            time.sleep(poll_s)
            waited += poll_s
        return "timeout", -1

    def logs(self, name: str) -> str:
        p = self._run(["logs", name])
        return (p.stdout or "") + (p.stderr or "")

    def sweep(self) -> None:
        """Remove every container/network this run created (idempotent; safe in a finally)."""
        for kind in ("ps", "network ls"):
            ids = self._run([*kind.split(), "-q", "--filter", f"label={self.label}"]).stdout.split()
            for i in ids:
                self._run((["rm", "-f", i] if kind == "ps" else ["network", "rm", i]))


# ---------- profiles: how to test a given target ----------

JUICE_SHOP = {
    "image": "bkimminich/juice-shop:latest",
    "port": 3000,
    "health_path": "/rest/admin/application-version",
    "seeds": [
        "/rest/products/search?q=apple",
        "/rest/products/1/reviews",
        "/redirect?to=https://github.com/juice-shop/juice-shop",
        "/ftp/",
        "/api/Feedbacks",
        "/metrics",
    ],
    # (method, path, body-or-"", param, ignore_code) sqlmap confirm targets — read-only, never dumped.
    # login returns 401 for wrong creds, so sqlmap must ignore 401 to test the email field through it.
    "sqlmap": [
        ("GET", "/rest/products/search?q=apple", "", "q", ""),
        ("POST", "/rest/user/login", '{"email":"a@a.a","password":"x"}', "email", "401"),
    ],
    "sqlmap_dbms": "sqlite",
}


def _http_via(docker: Docker, client: str, method: str, url: str, headers: dict, body: str) -> tuple[int, dict, str]:
    """Do one HTTP request from inside the scan network (the client container), for BOLA."""
    argv = ["curl", "-s", "-o", "-", "-w", "\n__HTTP__%{http_code}", "-X", method, "--max-time", "15"]
    for k, v in (headers or {}).items():
        argv += ["-H", f"{k}: {v}"]
    if body:
        argv += ["-H", "Content-Type: application/json", "--data", body]
    argv.append(url)
    rc, out, _ = docker.exec(client, argv, timeout=30)
    code = 0
    m = re.search(r"__HTTP__(\d+)\s*$", out)
    if m:
        code = int(m.group(1))
        out = out[:m.start()]
    try:
        return code, json.loads(out), out
    except Exception:
        return code, {}, out


def _wait_health(docker: Docker, client: str, base: str, path: str, timeout_s: int = 120) -> bool:
    waited = 0
    while waited < timeout_s:
        rc, out, _ = docker.exec(client, ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
                                          "--max-time", "5", base + path], timeout=15)
        if out.strip() == "200":
            return True
        time.sleep(4)
        waited += 4
    return False


def run(rid: str, profile: dict, out_dir: Path, docker: Docker, host_targets: list[tuple[str, str]],
        tools: set[str], status_cb=lambda **k: None) -> dict:
    net = f"qa-{rid}-net"
    target = f"qa-{rid}-target"
    client = f"qa-{rid}-client"
    wrk = out_dir / "raw" / "zap"
    (out_dir / "raw" / "nuclei").mkdir(parents=True, exist_ok=True)
    (out_dir / "raw" / "sqlmap").mkdir(parents=True, exist_ok=True)
    wrk.mkdir(parents=True, exist_ok=True)
    findings: list[FindingRecord] = []
    stats: dict = {"run_id": rid, "tools": sorted(tools)}

    # 0) PREFLIGHT — no network. Every precondition must hold before we create anything.
    if docker.default_runtime() != "runsc":
        raise RuntimeError("default docker runtime is not runsc (gVisor) — refusing to run")
    needed = {profile["image"], PROBE_IMAGE}
    if "zap" in tools:
        needed.add("zaproxy/zap-stable")
    if "nuclei" in tools:
        needed.add("projectdiscovery/nuclei:latest")
    if "sqlmap" in tools:
        needed.add("qa/sqlmap:local")
    missing = [r for r in needed if not docker.image_present(r)]
    if missing:
        raise RuntimeError(f"pinned images missing in the guest store: {missing}")
    if "nuclei" in tools and not docker.volume_present("nuclei-templates"):
        raise RuntimeError("nuclei-templates volume missing — templates must be pre-fetched before the cut")

    try:
        # 1) scan network + target + client, all internal
        status_cb(phase="bring-up", pct=5)
        docker.net_create_internal(net)
        if not docker.net_is_internal(net):
            raise RuntimeError("scan network is not Internal — refusing")
        docker.run_detached(target, net, profile["image"], [], env=["NODE_ENV=production"])
        docker.run_detached(client, net, PROBE_IMAGE, ["sleep", "3600"], entrypoint="")
        tip = docker.container_ip(target, net)
        if not tip:
            raise RuntimeError("target has no IP on the scan network")
        base = f"http://{tip}:{profile['port']}"
        if not _wait_health(docker, client, base, profile["health_path"]):
            raise RuntimeError("target did not become healthy")

        # 2) GATE — two vantages, bound to THIS scan network. Fail-closed.
        status_cb(phase="prove-isolation", pct=15)
        proof = prove_two_vantage(host_targets, exec_a=local_exec,
                                  exec_b=docker_internal_exec(net, PROBE_IMAGE, docker.bin))
        require_isolation(proof)
        stats["isolation_proven_at"] = proof.proven_at

        # 3) ZAP (detached; a Firefox/gVisor hiccup can't skip the report — alwaysRun:true)
        if "zap" in tools:
            status_cb(phase="zap", pct=30)
            plan = build_zap_plan(base, openapi_path="", token="", seeds=profile.get("seeds"))
            (wrk / "plan.yaml").write_text(plan)
            zap = f"qa-{rid}-zap"
            docker.run_detached(zap, net, "zaproxy/zap-stable",
                                ["zap.sh", "-cmd", "-silent", "-autorun", "/zap/wrk/plan.yaml"],
                                mounts=[f"{wrk}:/zap/wrk:rw"], env=["ZAP_AUTH_TOKEN="])
            st, code = docker.wait_exit(zap, timeout_s=profile.get("zap_timeout", 2400))
            (wrk / "zap-stdout.log").write_text(docker.logs(zap))
            docker._run(["rm", "-f", zap])
            report = wrk / "zap-report.json"
            if report.exists():
                zf = normalize_zap(report.read_text())
                findings += zf
                stats["zap"] = {"status": st, "exit": code, "findings": len(zf)}
            else:
                stats["zap"] = {"status": "blocked", "exit": code, "note": "no zap-report.json"}

        # 4) Nuclei DAST, fed the URL list ZAP exported (filtered to the target host)
        if "nuclei" in tools:
            status_cb(phase="nuclei", pct=55)
            urls = wrk / "zap-urls.txt"
            listed = [u for u in (urls.read_text().splitlines() if urls.exists() else []) if tip in u]
            nd = out_dir / "raw" / "nuclei"
            (nd / "urls.txt").write_text("\n".join(listed) if listed else base + "/")
            args = build_nuclei_cmd(base, secret_file="", out_path="/out/nuclei.jsonl",
                                    list_file="/in/urls.txt" if listed else "")
            rc, so, se = docker.run_oneshot(
                net, "projectdiscovery/nuclei:latest", args,
                mounts=[f"{nd}:/out:rw", f"{nd}:/in:ro", "nuclei-templates:/root/nuclei-templates:ro",
                        "nuclei-config:/root/.config/nuclei:rw"],
                timeout=profile.get("nuclei_timeout", 1800))
            jsonl = (nd / "nuclei.jsonl")
            nf = normalize_nuclei(jsonl.read_text() if jsonl.exists() else "")
            findings += nf
            stats["nuclei"] = {"rc": rc, "findings": len(nf)}

        # 5) sqlmap — confirm-only CLI, one task per target spec, parse the on-disk log
        if "sqlmap" in tools:
            status_cb(phase="sqlmap", pct=72)
            sd = out_dir / "raw" / "sqlmap"
            total = 0
            for i, spec in enumerate(profile.get("sqlmap", [])):
                method, path, body, param = spec[0], spec[1], spec[2], spec[3]
                ignore_code = spec[4] if len(spec) > 4 else ""
                url = base + path
                od = f"/out/t{i}"   # per-target dir: two targets share the same host, so a single
                argv = build_sqlmap_argv(url, param=param, data=body,  # /out dir would clobber the first
                                         method=(method if method != "GET" else ""),
                                         dbms=profile.get("sqlmap_dbms", ""), out_dir=od,
                                         endpoint_host=f"{tip}:{profile['port']}", ignore_code=ignore_code)
                rc, so, se = docker.run_oneshot(net, "qa/sqlmap:local", argv, mounts=[f"{sd}:/out:rw"],
                                                entrypoint="sqlmap", timeout=profile.get("sqlmap_timeout", 900))
                logs = list((sd / f"t{i}").glob("*/log"))
                text = logs[0].read_text() if logs else ""
                (sd / f"t{i}-stdout.txt").write_text(((so or "")[-6000:]) + "\n--STDERR--\n" + ((se or "")[-2000:]))
                sf = normalize_sqlmap(text, route=path)
                findings += sf
                total += len(sf)
            stats["sqlmap"] = {"targets": len(profile.get("sqlmap", [])), "findings": total}

        # 6) BOLA — two identities, object owned by A fetched as B/anon (deterministic oracle)
        if "bola" in tools and profile.get("bola"):
            status_cb(phase="bola", pct=88)
            bf = _run_bola(docker, client, base, profile["bola"])
            findings += bf
            stats["bola"] = {"findings": len(bf)}

        # 7) re-prove isolation after the scans (nothing opened a path), then write results
        status_cb(phase="finalize", pct=95)
        require_isolation(prove_two_vantage(host_targets, exec_a=local_exec,
                                            exec_b=docker_internal_exec(net, PROBE_IMAGE, docker.bin)))
        stats["findings_total"] = len(findings)
        stats["by_bucket"] = {b: sum(1 for f in findings if f.bucket == b) for b in ("problem", "review", "info")}
        return {"stats": stats, "findings": [f.__dict__ for f in findings]}
    finally:
        docker.sweep()


def _run_bola(docker: Docker, client: str, base: str, cfg: dict) -> list[FindingRecord]:
    """cfg: {register, login, object} — all paths relative to base. Registers two users, logs both in,
    then checks that B/anon cannot read A's object. Fully offline."""
    def login(email, pw):
        code, j, _ = _http_via(docker, client, "POST", base + cfg["login"], {}, json.dumps({"email": email, "password": pw}))
        tok = (j.get("authentication", {}) or {}).get("token") or j.get("token", "")
        bid = str((j.get("authentication", {}) or {}).get("bid") or j.get("bid", ""))
        return tok, bid
    import uuid
    a_email, b_email, pw = f"a{uuid.uuid4().hex[:8]}@t.io", f"b{uuid.uuid4().hex[:8]}@t.io", "Pa55w0rd!"
    for e in (a_email, b_email):
        _http_via(docker, client, "POST", base + cfg["register"], {},
                  json.dumps({"email": e, "password": pw, "passwordRepeat": pw, "securityAnswer": "x", "securityQuestionId": 1}))
    a_tok, a_bid = login(a_email, pw)
    b_tok, _ = login(b_email, pw)
    if not (a_tok and a_bid):
        return []   # couldn't establish identity A's object — nothing to test
    owner = Identity(label="owner", headers={"Authorization": f"Bearer {a_tok}"}, user_id=a_email)
    attacker = Identity(label="attacker", headers={"Authorization": f"Bearer {b_tok}"}, user_id=b_email)
    obj_path = cfg["object"].replace("{bid}", a_bid)
    ep = ObjectEndpoint(method="GET", path=obj_path, object_id=a_bid)

    def request_fn(method, url, headers):
        code, _, raw = _http_via(docker, client, method, url, headers, "")
        return code, raw, {}   # run_bola wants (status, body, headers)
    return run_bola(request_fn, BolaConfig(base_url=base, owner=owner, attacker=attacker, endpoints=[ep]))


def _parse_target(s: str) -> tuple[str, str]:
    label, sep, target = s.partition("=")
    if not sep:
        raise argparse.ArgumentTypeError(f"expected label=scheme://target, got {s!r}")
    return label, target


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Tier-3 in-guest intrusive run (sealed VM).")
    p.add_argument("--run-id", required=True)
    p.add_argument("--profile", default="juice-shop", choices=["juice-shop"])
    p.add_argument("--tools", default="zap,nuclei,sqlmap,bola")
    p.add_argument("--host-target", action="append", type=_parse_target, default=[])
    p.add_argument("--wall-clock", type=int, default=5400)
    p.add_argument("--docker", default="docker")
    args = p.parse_args(argv)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", args.run_id):
        print("run-id must match [a-z0-9-]{1,40}", file=sys.stderr)
        return 2

    out_dir = Path(OUT_ROOT) / args.run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    status = out_dir / "status.json"

    def write_status(**k):
        k["run_id"] = args.run_id
        k["ts"] = int(time.time())
        status.write_text(json.dumps(k))

    def _alarm(signum, frame):
        raise TimeoutError(f"wall-clock {args.wall_clock}s exceeded")
    signal.signal(signal.SIGALRM, _alarm)
    signal.signal(signal.SIGTERM, lambda *a: (_ for _ in ()).throw(SystemExit("SIGTERM")))
    signal.alarm(args.wall_clock)

    docker = Docker(args.run_id, args.docker)
    profile = dict(JUICE_SHOP)
    profile["bola"] = {"register": "/api/Users/", "login": "/rest/user/login", "object": "/rest/basket/{bid}"}
    write_status(state="running", phase="start", pct=0)
    try:
        result = run(args.run_id, profile, out_dir, docker, args.host_target,
                     set(args.tools.split(",")), status_cb=lambda **k: write_status(state="running", **k))
    except (IsolationFailure, Exception) as e:  # noqa: BLE001 — record every failure mode
        write_status(state="error", error=f"{type(e).__name__}: {e}")
        (out_dir / "findings.json").write_text(json.dumps({"stats": {"error": str(e)}, "findings": []}))
        print(json.dumps({"state": "error", "error": str(e)}))
        return 1
    finally:
        signal.alarm(0)
    (out_dir / "findings.json").write_text(json.dumps(result))
    _bundle(out_dir)
    write_status(state="done", pct=100, **{"stats": result["stats"]})
    print(json.dumps({"state": "done", "stats": result["stats"]}))
    return 0


def _bundle(out_dir: Path) -> None:
    import tarfile
    b = out_dir / "bundle.tar.gz"
    with tarfile.open(b, "w:gz") as tf:
        for name in ("findings.json", "status.json"):
            if (out_dir / name).exists():
                tf.add(out_dir / name, arcname=name)
        raw = out_dir / "raw"
        if raw.exists():
            tf.add(raw, arcname="raw")
    import hashlib
    (out_dir / "bundle.sha256").write_text(hashlib.sha256(b.read_bytes()).hexdigest())


if __name__ == "__main__":
    sys.exit(main())
