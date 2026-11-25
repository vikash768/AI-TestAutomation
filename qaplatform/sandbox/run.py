"""Phase 3c orchestrator — runs the intrusive suite INSIDE a proven-isolated sandbox and normalizes
the results. HARD-GATED: refuses to run unless a valid IsolationProof is in hand (fail-closed).

Tool execution is injected (zap_runner / nuclei_runner / sqlmap_runner return each tool's raw output),
so the guard, the command/plan builders, and the aggregation are unit-tested with no scanners. On the
host those runners are bound to `sandbox.exec` against the sandbox endpoint. Builders encode the safe
invocation the research pinned: ZAP rule-limited AF plan + traditional-json-plus; Nuclei `-dast -ni`
pinned >=3.10.0; sqlmap `--technique=BEUT` (no stacked queries, never `--dump`).
"""
from __future__ import annotations

from qaplatform.execute.smoke import TestRecord
from qaplatform.sandbox.base import EndpointInfo, IsolationFailure, IsolationProof
from qaplatform.sandbox.bola import BolaConfig, run_bola
from qaplatform.sandbox.normalize import normalize_nuclei, normalize_sqlmap, normalize_zap

NUCLEI_MIN_VERSION = "3.10.0"   # DAST untrusted-template RCE (CVE-2026-76802) fixed here


def require_isolation(proof: IsolationProof | None) -> None:
    """Fail-closed gate. Any intrusive step calls this first."""
    if not (proof and proof.network_isolated and proof.canary_unreachable and proof.targets_blocked):
        raise IsolationFailure(
            "intrusive run refused: no valid IsolationProof (the sandbox was not proven egress-locked). "
            "Call sandbox.prove_isolation() and pass its result."
        )


# ---- command / plan builders (pure) ----

def build_nuclei_cmd(target_url: str, secret_file: str, out_path: str,
                     tags: str = "", rate: int = 150) -> list[str]:
    cmd = ["nuclei", "-u", target_url, "-dast", "-ni",       # -ni: disable PUBLIC interactsh/OAST
           "-rl", str(rate), "-fa", "low", "-jle", out_path]
    if secret_file:
        cmd += ["-secret-file", secret_file]                 # authenticated DAST
    if tags:
        cmd += ["-tags", tags]                               # validate with `nuclei -tgl` first
    else:
        cmd += ["-t", "dast/"]
    return cmd


def build_sqlmap_options(param: str, cookie: str = "", headers: str = "", dbms: str = "") -> dict:
    """REST /option/<task>/set body. technique=BEUT = read-only confirmation only (omits S=stacked);
    no --dump, ever."""
    opts = {"level": 2, "risk": 1, "technique": "BEUT", "smart": True, "batch": True,
            "flushSession": True, "testParameter": param}
    if cookie:
        opts["cookie"] = cookie
    if headers:
        opts["headers"] = headers
    if dbms:
        opts["dbms"] = dbms
    return opts


def build_zap_plan(target_url: str, openapi_path: str, token: str = "") -> str:
    """ZAP Automation Framework YAML: seed OpenAPI -> spiderAjax -> rule-limited activeScan ->
    traditional-json-plus report. Scope locked to target_url."""
    replacer = ""
    if token:
        replacer = (
            "  - type: replacer\n    parameters: {deleteAllRules: false}\n    rules:\n"
            "      - {description: auth, matchType: req_header, matchString: Authorization, "
            f"matchRegex: false, replacementString: 'Bearer {token}'}}\n"
        )
    return (
        "env:\n  contexts:\n    - name: target\n"
        f"      urls: ['{target_url}']\n      includePaths: ['{target_url}.*']\n"
        "      excludePaths: ['.*/logout.*', '.*/delete.*']\n"
        "  parameters: {failOnError: true, progressToStdout: true}\njobs:\n"
        + replacer +
        f"  - type: openapi\n    parameters: {{apiFile: '{openapi_path}', targetUrl: '{target_url}', context: target}}\n"
        "  - type: spiderAjax\n    parameters: {context: target, maxDuration: 10, maxCrawlDepth: 10, browserId: firefox-headless}\n"
        "  - type: activeScan\n    parameters: {context: target, maxScanDurationInMins: 60, maxAlertsPerRule: 10}\n"
        "    policyDefinition:\n      defaultStrength: Medium\n      defaultThreshold: Medium\n"
        "  - type: report\n    parameters: {template: traditional-json-plus, reportDir: /zap/wrk, reportFile: zap-report, displayReport: false}\n"
    )


# ---- orchestrator ----

def _test(key, ran, note) -> TestRecord:
    return TestRecord(test_key=f"intrusive|{key}", name=f"{key} (sandbox)", technique="active-security",
                      category="security", route="(sandbox)", expected="Tool runs against the sandbox endpoint and reports",
                      observed=note, status="pass" if ran else "blocked", reproduced_n=1, reproduced_m=1)


def run_intrusive(endpoint: EndpointInfo, isolation_proof: IsolationProof | None, *, events,
                  zap_runner=None, nuclei_runner=None, sqlmap_runner=None,
                  bola: BolaConfig | None = None, bola_request_fn=None):
    """Guard, then run whichever tools have a runner, normalize, run BOLA. Returns (tests, findings, stats)."""
    require_isolation(isolation_proof)   # fail-closed — raises if not proven isolated
    events("intrusive", f"isolation proven ({', '.join(isolation_proof.targets_blocked)}); starting active suite", 93)

    tests: list[TestRecord] = []
    findings = []
    stats = {"isolation_proven_at": isolation_proof.proven_at}

    for name, runner, norm in (("zap", zap_runner, normalize_zap),
                               ("nuclei", nuclei_runner, normalize_nuclei),
                               ("sqlmap", sqlmap_runner, normalize_sqlmap)):
        if runner is None:
            tests.append(_test(name, False, "no runner provided (needs a sandbox host)"))
            continue
        try:
            raw = runner(endpoint)
            fs = norm(raw) if raw else []
            findings.extend(fs)
            tests.append(_test(name, True, f"{len(fs)} finding(s)"))
        except Exception as exc:
            tests.append(_test(name, False, f"{type(exc).__name__}: {str(exc)[:120]}"))

    if bola is not None and bola_request_fn is not None:
        try:
            fs = run_bola(bola_request_fn, bola)
            findings.extend(fs)
            tests.append(_test("bola", True, f"{len(fs)} finding(s)"))
        except Exception as exc:
            tests.append(_test("bola", False, f"{type(exc).__name__}: {str(exc)[:120]}"))

    stats["findings"] = len(findings)
    return tests, findings, stats
