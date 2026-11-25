"""Tier 3 sandbox harness.

The canary preflight is the safety-critical core (the G6 structural guarantee), so it is tested
exhaustively with an injected probe — no container runtime needed. It must be FAIL-CLOSED: it passes
only when every egress target is provably blocked, and treats 'reachable' AND 'inconclusive' as
abort. A live DockerSandbox test runs only where docker is available and proves `--internal` really
blocks egress + that teardown removes everything.
"""
import shutil

import pytest

from qaplatform.sandbox.base import IsolationFailure, IsolationProof, SandboxSpec
from qaplatform.sandbox.canary import (
    _BLOCKED, _CONNECTED, _NOTOOL, _probe_cmd, classify, run_isolation_preflight,
)


def make_exec(url_to_output):
    """Fake exec_fn: returns a canned probe marker based on which URL is in the probe script."""
    def _exec(argv, timeout):
        script = argv[-1]
        for sub, out in url_to_output.items():
            if sub in script:
                return (0, out, "")
        return (0, _BLOCKED, "")
    return _exec


# ---- classify ----
def test_classify_markers():
    assert classify(_CONNECTED) == "connected"
    assert classify(_BLOCKED) == "blocked"
    assert classify(_NOTOOL) == "inconclusive"
    assert classify("") == "inconclusive"          # empty -> fail-closed
    assert classify("garbage") == "inconclusive"   # unexpected -> fail-closed


# ---- the pass case ----
def test_all_targets_blocked_passes():
    proof = run_isolation_preflight(make_exec({}), canary_url="http://canary.ours.test/ping")
    assert isinstance(proof, IsolationProof)
    assert proof.network_isolated and proof.canary_unreachable
    # v4+v6 metadata, v4+v6 public host, DNS egress, and our canary all confirmed blocked
    assert set(proof.targets_blocked) == {
        "cloud-metadata-v4", "cloud-metadata-v6", "public-host-v4", "public-host-v6",
        "dns-egress", "our-canary",
    }
    assert proof.proven_at


# ---- fail-closed: reachable ----
def test_reachable_metadata_aborts():
    exec_fn = make_exec({"169.254.169.254": _CONNECTED})
    with pytest.raises(IsolationFailure) as e:
        run_isolation_preflight(exec_fn)
    assert "cloud-metadata" in str(e.value) and "EGRESS REACHABLE" in str(e.value)


def test_reachable_canary_aborts():
    exec_fn = make_exec({"canary.ours.test": _CONNECTED})
    with pytest.raises(IsolationFailure):
        run_isolation_preflight(exec_fn, canary_url="https://canary.ours.test/ping")


# ---- fail-closed: inconclusive is NOT a pass ----
def test_missing_curl_is_inconclusive_and_aborts():
    exec_fn = make_exec({"1.1.1.1": _NOTOOL})
    with pytest.raises(IsolationFailure) as e:
        run_isolation_preflight(exec_fn)
    assert "prove isolation" in str(e.value).lower()


def test_empty_probe_output_aborts():
    exec_fn = make_exec({"1.1.1.1": ""})   # no marker at all
    with pytest.raises(IsolationFailure):
        run_isolation_preflight(exec_fn)


def test_probe_exec_exception_aborts():
    def boom(argv, timeout):
        raise RuntimeError("probe container failed to launch")
    with pytest.raises(IsolationFailure) as e:
        run_isolation_preflight(boom)
    assert "prove isolation" in str(e.value).lower()


def test_one_blocked_one_reachable_still_aborts():
    # metadata blocked but public host reachable -> abort (reachable dominates)
    exec_fn = make_exec({"1.1.1.1": _CONNECTED})
    with pytest.raises(IsolationFailure):
        run_isolation_preflight(exec_fn)


# ---- hardening: TCP-connect reachability (not HTTP), v6, DNS, host services ----
def test_tcp_probe_is_payload_agnostic_not_http():
    """Regression for the false-seal-over-Postgres hole: a raw-port target must be probed by opening
    a TCP socket, never by an HTTP GET (which exits non-zero on a non-HTTP service = false 'blocked')."""
    cmd = _probe_cmd("tcp://10.0.0.1:5434", 6)
    assert cmd[0] == "sh" and cmd[1] == "-c"
    script = cmd[2]
    assert "nc -w" in script and "/dev/tcp/" in script   # TCP connect, with a bash fallback
    assert "curl" not in script                           # a DB port is NEVER probed over HTTP


def test_http_probe_dns_fail_is_inconclusive_not_blocked():
    """curl exit 6 (name resolution failed) must be inconclusive, never 'blocked' — a dead resolver
    on a live route must not read as sealed."""
    script = _probe_cmd("http://canary.ours.test/ping", 6)[2]
    assert "curl -g" in script
    assert f"= 6 ]; then echo {_NOTOOL}" in script


def test_reachable_ipv6_metadata_aborts():
    exec_fn = make_exec({"fd00:ec2::254": _CONNECTED})
    with pytest.raises(IsolationFailure) as e:
        run_isolation_preflight(exec_fn)
    assert "cloud-metadata-v6" in str(e.value)


def test_reachable_dns_egress_aborts():
    exec_fn = make_exec({"example.com": _CONNECTED})
    with pytest.raises(IsolationFailure) as e:
        run_isolation_preflight(exec_fn)
    assert "dns-egress" in str(e.value)


def test_reachable_host_service_extra_target_aborts():
    """A host-specific TCP target (e.g. production Postgres:5434) passed via extra_targets must be
    honoured and must abort when reachable."""
    exec_fn = make_exec({"5434": _CONNECTED})
    with pytest.raises(IsolationFailure) as e:
        run_isolation_preflight(exec_fn, extra_targets=[("host-postgres", "tcp://10.73.0.1:5434")])
    assert "host-postgres" in str(e.value) and "EGRESS REACHABLE" in str(e.value)


# ---- live docker (gated) ----
def _docker_ok():
    try:
        from qaplatform.sandbox.docker_sandbox import docker_available
        return docker_available()
    except Exception:
        return False


@pytest.mark.skipif(not _docker_ok(), reason="docker not available")
def test_docker_sandbox_isolation_and_teardown():
    from qaplatform.sandbox.docker_sandbox import DockerSandbox
    # A tiny app that just serves on a port; it must be reachable in-sandbox but egress blocked.
    spec = SandboxSpec(name="selftest", image="python:3.12-alpine", app_port=8000,
                       env={}, cpus=1.0, memory_mb=256)
    # override entrypoint to run http.server
    sb = DockerSandbox(spec)
    try:
        # patch the app run to start http.server (image has python)
        import qaplatform.sandbox.docker_sandbox as mod
        orig = mod._docker
        def run_with_cmd(args, timeout=120):
            if args[:2] == ["run", "-d"]:
                args = args + ["python", "-m", "http.server", "8000"]
            return orig(args, timeout)
        mod._docker = run_with_cmd
        try:
            ep = sb.start()
            assert ep.base_url.startswith("http://")
            # the heart of it: egress must be provably blocked -> no exception
            proof = sb.prove_isolation(canary_url="")
            assert proof.network_isolated
        finally:
            mod._docker = orig
    finally:
        sb.destroy()
    # network is gone after teardown
    import subprocess
    out = subprocess.run(["docker", "network", "ls", "--format", "{{.Name}}"],
                         capture_output=True, text=True).stdout
    assert sb.net not in out
