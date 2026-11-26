"""Two-vantage isolation gate (shared-host VM sandbox).

The gate must pass only when BOTH the guest-main-netns vantage (host seal) and the docker --internal
vantage (inner seal) prove every target blocked. No VM, docker, or network is needed: both exec
functions are injected, and subprocess is monkeypatched for the auto-created --internal network path.
"""
import json
import types

import pytest

import qaplatform.sandbox.two_vantage as tv
from qaplatform.sandbox.base import IsolationFailure
from qaplatform.sandbox.canary import _BLOCKED, _CONNECTED


def fake_exec(connect_if=(), calls=None):
    """Returns CONNECTED when any substring in `connect_if` is in the probe script, else BLOCKED."""
    def _exec(argv, timeout):
        if calls is not None:
            calls.append(argv[-1])
        script = argv[-1]
        return (0, _CONNECTED if any(s in script for s in connect_if) else _BLOCKED, "")
    return _exec


def test_both_vantages_blocked_passes_and_labels_each_vantage():
    proof = tv.prove_two_vantage([("host-ssh", "tcp://10.73.0.1:22")],
                                 exec_a=fake_exec(), exec_b=fake_exec())
    assert proof.network_isolated
    assert "A:host-ssh" in proof.targets_blocked and "B:host-ssh" in proof.targets_blocked
    assert "A:public-host-v4" in proof.targets_blocked and "B:dns-egress" in proof.targets_blocked
    assert "two-vantage" in proof.details


def test_vantage_a_reachable_aborts_before_b_runs():
    """A broken HOST seal must abort even though the inner --internal seal would pass."""
    b_calls = []
    with pytest.raises(IsolationFailure) as e:
        tv.prove_two_vantage([], exec_a=fake_exec(connect_if=("1.1.1.1",)),
                             exec_b=fake_exec(calls=b_calls))
    assert "vantage A" in str(e.value) and "public-host-v4" in str(e.value)
    assert b_calls == []          # B never ran: A is decisive


def test_host_target_reachable_in_vantage_a_aborts():
    with pytest.raises(IsolationFailure) as e:
        tv.prove_two_vantage([("host-postgres", "tcp://10.73.0.1:5434")],
                             exec_a=fake_exec(connect_if=("5434",)), exec_b=fake_exec())
    assert "vantage A" in str(e.value) and "host-postgres" in str(e.value)


def test_vantage_b_reachable_aborts():
    with pytest.raises(IsolationFailure) as e:
        tv.prove_two_vantage([], exec_a=fake_exec(), exec_b=fake_exec(connect_if=("169.254.169.254",)))
    assert "vantage B" in str(e.value)


def test_auto_internal_network_is_always_removed_even_on_failure(monkeypatch):
    """With exec_b=None the gate creates a temp --internal net; it must be removed even if B fails."""
    docker_calls = []

    def fake_run(cmd, capture_output=True, text=True, timeout=None):
        docker_calls.append(cmd)
        if cmd[1:3] == ["network", "create"]:
            return types.SimpleNamespace(returncode=0, stdout="id", stderr="")
        if cmd[1:3] == ["network", "rm"]:
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[1] == "run":                         # probe container: report egress -> B fails
            return types.SimpleNamespace(returncode=0, stdout=_CONNECTED, stderr="")
        raise AssertionError(f"unexpected command {cmd}")

    monkeypatch.setattr(tv.subprocess, "run", fake_run)
    with pytest.raises(IsolationFailure) as e:
        tv.prove_two_vantage([], exec_a=fake_exec(), exec_b=None)
    assert "vantage B" in str(e.value)
    created = [c for c in docker_calls if c[1:3] == ["network", "create"]]
    removed = [c for c in docker_calls if c[1:3] == ["network", "rm"]]
    assert len(created) == 1 and "--internal" in created[0]
    assert len(removed) == 1 and removed[0][-1] == created[0][-1]   # same net torn down


def test_internal_network_create_failure_is_fail_closed(monkeypatch):
    def fake_run(cmd, capture_output=True, text=True, timeout=None):
        if cmd[1:3] == ["network", "create"]:
            return types.SimpleNamespace(returncode=1, stdout="", stderr="daemon not running")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(tv.subprocess, "run", fake_run)
    with pytest.raises(IsolationFailure) as e:
        tv.prove_two_vantage([], exec_a=fake_exec(), exec_b=None)
    assert "could not create --internal network" in str(e.value)


# ---- CLI ----
def test_cli_exit_codes_and_json(monkeypatch, capsys):
    from qaplatform.sandbox.base import IsolationProof
    monkeypatch.setattr(tv, "prove_two_vantage",
                        lambda *a, **k: IsolationProof(True, True, ["A:x", "B:x"], "two-vantage: ok", "t"))
    assert tv.main(["--host-target", "host-ssh=tcp://10.73.0.1:22"]) == 0
    assert json.loads(capsys.readouterr().out)["isolated"] is True

    def boom(*a, **k):
        raise IsolationFailure("[vantage A: guest main netns / host seal] EGRESS REACHABLE")
    monkeypatch.setattr(tv, "prove_two_vantage", boom)
    assert tv.main([]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["isolated"] is False and "vantage A" in out["error"]


def test_cli_rejects_malformed_host_target():
    with pytest.raises(SystemExit):
        tv.main(["--host-target", "no-equals-sign"])
