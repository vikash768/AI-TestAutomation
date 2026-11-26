"""DockerSandbox — the DEV sandbox implementation (runc).

Proves the harness logic on a laptop: an internal-only Docker network (`--internal`, which Docker
builds with no gateway to the outside), the app under test brought up on it, the fail-closed canary
preflight run from inside it, and unconditional teardown. This is NOT production-grade isolation —
runc shares the host kernel, so DockerSandbox must never point at an untrusted third-party repo; it
exists to validate orchestration/teardown/endpoint-discovery and the isolation *contract*. Production
swaps in a Firecracker/gVisor implementation behind the same `Sandbox` interface on a clean host.

Uses the docker CLI via subprocess (same pattern as execute/sast.py). Resource caps per SandboxSpec.
"""
from __future__ import annotations

import json
import shutil
import subprocess

from qaplatform.sandbox.base import (
    EndpointInfo,
    IsolationProof,
    Sandbox,
    SandboxSpec,
    SandboxUnavailable,
)
from qaplatform.sandbox.canary import run_isolation_preflight

# Small curl-capable image for the canary probe + generic exec. Pulled via the HOST network before
# the container attaches to the internal net. In an air-gapped prod host this must be pre-seeded.
PROBE_IMAGE = "curlimages/curl:8.11.1@sha256:c1fe1679c34d9784c1b0d1e5f62ac0a79fca01fb6377cdd33e90473c6f9f9a69"


def _docker(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)


def docker_available() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return _docker(["info"], timeout=15).returncode == 0
    except Exception:
        return False


class DockerSandbox(Sandbox):
    def __init__(self, spec: SandboxSpec, probe_image: str = PROBE_IMAGE):
        self.spec = spec
        self.probe_image = probe_image
        self.net = f"qa-sbx-{spec.name}"
        self.app_container = f"qa-sbx-{spec.name}-app"
        self._started = False
        if not docker_available():
            raise SandboxUnavailable("docker is not installed or the daemon is not reachable")

    # ---- resource caps applied to every container we run (G5) ----
    def _caps(self) -> list[str]:
        return [
            f"--cpus={self.spec.cpus}",
            f"--memory={self.spec.memory_mb}m",
            f"--pids-limit={self.spec.pids_limit}",
            "--security-opt=no-new-privileges",
        ]

    def start(self) -> EndpointInfo:
        if self.spec.compose_file:
            raise SandboxUnavailable(
                "compose bring-up is not implemented in the dev DockerSandbox; use `image` for now "
                "(compose with per-run --internal networking lands in the prod implementation)"
            )
        if not self.spec.image or not self.spec.app_port:
            raise SandboxUnavailable("DockerSandbox needs spec.image and spec.app_port")

        # 1) internal-only network: Docker creates it with NO route to the host/internet.
        r = _docker(["network", "create", "--internal", self.net])
        if r.returncode != 0 and "already exists" not in (r.stderr or ""):
            raise SandboxUnavailable(f"could not create isolated network: {r.stderr.strip()[:200]}")

        # 2) bring the app up on it, non-root base image's own user, capped, no prod secrets.
        env_args: list[str] = []
        for k, v in (self.spec.env or {}).items():
            env_args += ["-e", f"{k}={v}"]
        run = _docker([
            "run", "-d", "--name", self.app_container, "--network", self.net,
            "--restart", "no", *self._caps(), *env_args, self.spec.image,
        ])
        self._started = True  # mark now so teardown fires even if the next steps fail
        if run.returncode != 0:
            raise SandboxUnavailable(f"could not start app container: {run.stderr.strip()[:200]}")

        ip = self._container_ip(self.app_container)
        if not ip:
            raise SandboxUnavailable("app container has no address on the sandbox network")
        return EndpointInfo(internal_host=ip, port=self.spec.app_port,
                            base_url=f"http://{ip}:{self.spec.app_port}")

    def _container_ip(self, name: str) -> str:
        r = _docker(["inspect", "-f",
                     "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", name])
        return (r.stdout or "").strip() if r.returncode == 0 else ""

    def exec(self, argv: list[str], timeout: int = 30) -> tuple[int, str, str]:
        """Run a throwaway container attached to the sandbox network. Used by the canary probe and
        (later) by the scanners. The container inherits the network's isolation."""
        r = _docker(
            ["run", "--rm", "--network", self.net, "--restart", "no", *self._caps(),
             self.probe_image, *argv],
            timeout=timeout + 10,
        )
        return r.returncode, r.stdout or "", r.stderr or ""

    def prove_isolation(self, canary_url: str = "") -> IsolationProof:
        """Fail-closed G6 preflight — raises IsolationFailure unless every egress target is provably
        unreachable from inside the sandbox network."""
        return run_isolation_preflight(self.exec, canary_url=canary_url)

    def destroy(self) -> None:
        """Unconditional teardown. Idempotent."""
        if self._started:
            _docker(["rm", "-f", self.app_container])
        # remove the network last (fails harmlessly if containers still attached, retried once)
        rm = _docker(["network", "rm", self.net])
        if rm.returncode != 0 and "not found" not in (rm.stderr or "").lower():
            _docker(["rm", "-f", self.app_container])
            _docker(["network", "rm", self.net])
        self._started = False
