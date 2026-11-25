"""Sandbox interface + value types. Host-independent; implementations (DockerSandbox dev,
Firecracker/gVisor prod) satisfy this contract."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


class SandboxError(Exception):
    """Base for all sandbox failures."""


class SandboxUnavailable(SandboxError):
    """The runtime (e.g. docker) is not present or not usable. Degrade gracefully, never silently."""


class IsolationFailure(SandboxError):
    """Fail-closed: the sandbox could reach, or could NOT be proven unable to reach, a non-sandbox
    origin. The run MUST abort — no intrusive traffic may be issued."""


@dataclass
class SandboxSpec:
    """What to build/run. `env` must NEVER carry production secrets."""
    name: str                                   # run tag, used to name the network/containers
    image: str | None = None                    # run a prebuilt image, OR
    compose_file: str | None = None             # bring up the repo's own docker-compose
    app_service: str | None = None              # which compose service is the app under test
    app_port: int | None = None                 # the app's internal port
    cpus: float = 2.0                            # resource caps (G5)
    memory_mb: int = 2048
    pids_limit: int = 512
    wall_clock_s: int = 900                      # hard lifetime; teardown fires regardless
    env: dict = field(default_factory=dict)      # build/run env — no prod secrets


@dataclass
class EndpointInfo:
    """The app under test, reachable ONLY from inside the sandbox network."""
    internal_host: str                           # container IP or service alias
    port: int
    base_url: str


@dataclass
class IsolationProof:
    """Evidence, captured at run start, that egress is structurally blocked. Recorded with every run."""
    network_isolated: bool
    canary_unreachable: bool
    targets_blocked: list[str] = field(default_factory=list)   # the egress targets confirmed unreachable
    details: str = ""
    proven_at: str = ""


class Sandbox(ABC):
    """A disposable, egress-locked environment. Use as a context manager so teardown is unconditional:

        with DockerSandbox(spec) as sb:
            endpoint = sb.start()
            sb.prove_isolation(canary_url)   # raises IsolationFailure -> nothing runs
            ... run scanners against endpoint.base_url, inside sb ...
        # destroy() has run here no matter what
    """

    @abstractmethod
    def start(self) -> EndpointInfo:
        """Create the isolated network, bring up the app, return its internal endpoint."""

    @abstractmethod
    def exec(self, argv: list[str], timeout: int = 30) -> tuple[int, str, str]:
        """Run a command attached to the sandbox network (used by the canary probe and by scanners).
        Returns (returncode, stdout, stderr)."""

    @abstractmethod
    def prove_isolation(self, canary_url: str) -> IsolationProof:
        """Fail-closed G6 preflight: prove the sandbox can reach NOTHING outside it. Raises
        IsolationFailure if any egress target is reachable OR cannot be proven unreachable."""

    @abstractmethod
    def destroy(self) -> None:
        """Tear everything down: containers, network, workdir. Idempotent; safe to call twice."""

    def __enter__(self) -> "Sandbox":
        return self

    def __exit__(self, *exc) -> None:
        self.destroy()
