"""Guard: the Tier-3 in-guest closure must import with ONLY the stdlib + qaplatform.

The sandbox VM runs a network-less, dependency-free Python. If anything in
qaplatform.sandbox.{run,normalize,bola,identities,two_vantage,canary,base} regresses to importing
qaplatform.execute.smoke (playwright) or qaplatform.ingest.js_parser (tree-sitter), the whole
intrusive runner stops importing on the guest. This runs a subprocess whose import hook blocks every
third-party top-level module, so a regression fails loudly here instead of silently on the server.
"""
import os
import subprocess
import sys
import textwrap
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def test_sandbox_closure_imports_without_third_party_packages():
    probe = textwrap.dedent("""
        import builtins, importlib, sys
        _real = builtins.__import__
        def _guard(name, *a, **k):
            mod = _real(name, *a, **k)
            # A third-party package (playwright, tree_sitter, ...) resolves under site/dist-packages;
            # stdlib, frozen/builtin, and our own qaplatform modules do not. Block only those.
            f = getattr(mod, "__file__", "") or ""
            if "site-packages" in f or "dist-packages" in f:
                raise AssertionError("BLOCKED third-party import in sandbox closure: " + name + " (" + f + ")")
            return mod
        builtins.__import__ = _guard
        for m in ("qaplatform.records",
                  "qaplatform.sandbox.base", "qaplatform.sandbox.canary",
                  "qaplatform.sandbox.normalize", "qaplatform.sandbox.bola",
                  "qaplatform.sandbox.run", "qaplatform.sandbox.identities",
                  "qaplatform.sandbox.two_vantage", "qaplatform.sandbox.vm_run"):
            importlib.import_module(m)
        print("OK")
    """)
    # Not -I: we WANT site-packages importable so the guard proves it REFUSES a third-party import
    # (playwright etc.) rather than merely failing to find it. PYTHONPATH makes qaplatform importable.
    r = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True,
                       cwd=str(REPO), env={**os.environ, "PYTHONPATH": str(REPO)})
    assert r.returncode == 0 and "OK" in r.stdout, f"stdout={r.stdout!r} stderr={r.stderr!r}"


def test_records_objects_are_shared_with_smoke_reexport():
    """The split must not create two FindingRecord classes — smoke.py re-exports the same objects."""
    from qaplatform import records
    from qaplatform.execute import smoke  # pulls playwright; fine on the host, not run on the guest
    for name in ("FindingRecord", "TestRecord", "ComponentRecord", "fingerprint", "step_of"):
        assert getattr(records, name) is getattr(smoke, name), name
