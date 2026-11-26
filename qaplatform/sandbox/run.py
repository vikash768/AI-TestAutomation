"""Phase 3c orchestrator — runs the intrusive suite INSIDE a proven-isolated sandbox and normalizes
the results. HARD-GATED: refuses to run unless a valid IsolationProof is in hand (fail-closed).

Tool execution is injected (zap_runner / nuclei_runner / sqlmap_runner return each tool's raw output),
so the guard, the command/plan builders, and the aggregation are unit-tested with no scanners. On the
host those runners are bound to `sandbox.exec` against the sandbox endpoint. Builders encode the safe
invocation the research pinned: ZAP rule-limited AF plan + traditional-json-plus; Nuclei `-dast -ni`
pinned >=3.10.0; sqlmap `--technique=BEUT` (no stacked queries, never `--dump`).
"""
from __future__ import annotations

from qaplatform.records import TestRecord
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
                     tags: str = "", rate: int = 150, list_file: str = "",
                     templates_dir: str = "/root/nuclei-templates") -> list[str]:
    """Nuclei DAST args (NO leading 'nuclei' — the pinned image ENTRYPOINT already is nuclei, so a
    duplicate would make Go flag parsing stop at the first non-flag and silently drop every flag).

    Fully offline: -duc disables the startup template-update call (which would hit the network and, in
    the seal, hang); -ni disables the PUBLIC interactsh/OAST pool. The template path is ABSOLUTE so it
    resolves regardless of CWD. DAST fuzzes request *parameters*, so prefer a URL list (-l ... -im list)
    built from ZAP's export over a bare base URL, which has nothing to fuzz."""
    cmd = ["-dast", "-ni", "-duc", "-nc", "-rl", str(rate), "-fa", "low", "-jle", out_path]
    if list_file:
        cmd += ["-l", list_file, "-im", "list"]              # parameterized URLs to fuzz
    else:
        cmd += ["-u", target_url]
    if secret_file:
        cmd += ["-secret-file", secret_file]                 # authenticated DAST
    if tags:
        cmd += ["-tags", tags]                               # validate with `nuclei -tgl` first
    else:
        cmd += ["-t", f"{templates_dir.rstrip('/')}/dast/"]  # absolute, matches the mounted volume
    return cmd


# sqlmap options we ALLOW. Anything else (dump, enumeration, --os-*, --file-*, --sql-shell, --update,
# stacked queries, crawl, forms, tamper) is refused so "confirm, never exfiltrate; target only" is a
# structural guarantee, not a convention.
_SQLMAP_ALLOWED = {"url", "method", "data", "cookie", "headers", "testParameter", "technique",
                   "level", "risk", "dbms", "smart", "batch", "flushSession", "timeout",
                   "disableColoring", "answers"}
_SQLMAP_TECHNIQUE = set("BEUT")   # boolean/error/union/time — all read-only; never S (stacked)


def _assert_sqlmap_safe(opts: dict) -> None:
    extra = set(opts) - _SQLMAP_ALLOWED
    if extra:
        raise ValueError(f"sqlmap option(s) not on the read-only allowlist: {sorted(extra)}")
    tech = set(str(opts.get("technique", "BEUT")))
    if not tech <= _SQLMAP_TECHNIQUE:
        raise ValueError(f"sqlmap technique must be a subset of BEUT (read-only), got {opts.get('technique')!r}")


def build_sqlmap_options(param: str, cookie: str = "", headers: str = "", dbms: str = "") -> dict:
    """REST /scan/<task>/start body. technique=BEUT = read-only confirmation only (omits S=stacked);
    no dump/enumeration, ever (enforced by _assert_sqlmap_safe)."""
    opts = {"level": 2, "risk": 1, "technique": "BEUT", "smart": True, "batch": True,
            "flushSession": True, "testParameter": param, "disableColoring": True}
    if cookie:
        opts["cookie"] = cookie
    if headers:
        opts["headers"] = headers
    if dbms:
        opts["dbms"] = dbms
    _assert_sqlmap_safe(opts)
    return opts


def build_sqlmap_argv(url: str, *, param: str = "", data: str = "", method: str = "",
                      cookie: str = "", headers: str = "", dbms: str = "", out_dir: str = "/out",
                      endpoint_host: str = "", ignore_code: str = "", level: int = 3) -> list[str]:
    """One-shot sqlmap CLI argv (preferred over the REST API: it writes the canonical injection block
    to <out_dir>/<host>/log, which normalize_sqlmap already parses). Refuses off-target hosts and any
    non-read-only option. No leading 'sqlmap' (image entrypoint provides it).

    Notes from real Juice Shop runs:
      * NO `--smart`: it skips a parameter after a weak heuristic, which misses the product-search
        injection (whose probes return 500s — i.e. the query IS breaking). Full BEUT tests all params.
      * `--ignore-code` lets sqlmap keep testing an endpoint that returns an expected non-200 (the login
        returns 401 for wrong credentials; the email field is still injectable through it).
      * level 3 reaches more injection points (e.g. a value inside a JSON body)."""
    if endpoint_host:
        from urllib.parse import urlsplit
        h = urlsplit(url).netloc
        if h and endpoint_host not in h:
            raise ValueError(f"sqlmap url host {h!r} is not the sandbox endpoint {endpoint_host!r}")
    opts = {"url": url, "technique": "BEUT"}
    for k, v in (("method", method), ("data", data), ("testParameter", param),
                 ("cookie", cookie), ("headers", headers), ("dbms", dbms)):
        if v:
            opts[k] = v
    _assert_sqlmap_safe(opts)   # structural no-dump / read-only / allowlist guarantee
    argv = ["-u", url, "--technique=BEUT", f"--level={int(level)}", "--risk=1", "--batch",
            "--flush-session", "--disable-coloring", "--answers=crack=N,dict=N",
            f"--output-dir={out_dir}"]
    if method:
        argv.append(f"--method={method}")
    if data:
        argv += ["--data", data]
    if param:
        argv += ["-p", param]
    if cookie:
        argv += ["--cookie", cookie]
    if headers:
        argv += ["--headers", headers]
    if dbms:
        argv.append(f"--dbms={dbms}")
    if ignore_code:
        argv.append(f"--ignore-code={ignore_code}")
    return argv


def build_zap_plan(target_url: str, openapi_path: str = "", token: str = "",
                   max_scan_mins: int = 20, seeds: list[str] | None = None) -> str:
    """ZAP Automation Framework YAML: (replacer) -> optional openapi seed -> requestor seeds -> spider
    -> spiderAjax -> rule-limited activeScan -> URL export (for Nuclei) -> traditional-json-plus report.

    Correctness/safety fixes baked in:
      * failOnError:false + continueOnFailure:true, and the report job alwaysRun:true, so a Firefox
        crash under gVisor or a missing spec cannot skip the report (which would read as 0 findings).
      * includePaths is a Java regex -> re.escape the target; target is rstrip('/')'d (no '//b2b').
      * the auth token is NOT written into the plan; it is injected at runtime as ${ZAP_AUTH_TOKEN}
        (pass with `docker -e ZAP_AUTH_TOKEN=...`), so no secret lands in the plan file or the bundle.
      * bounded scan time; the launcher must also pass `-silent` (no update/telemetry calls)."""
    import json as _json
    import re as _re
    t = target_url.rstrip("/")
    inc = _re.escape(t) + ".*"
    jobs = []
    if token:
        jobs.append(
            "  - type: replacer\n    parameters: {deleteAllRules: false}\n    rules:\n"
            "      - {description: auth, matchType: req_header, matchString: Authorization, "
            "matchRegex: false, replacementString: 'Bearer ${ZAP_AUTH_TOKEN}'}\n")
    if openapi_path:
        jobs.append("  - type: openapi\n    parameters: {apiFile: " + _json.dumps(openapi_path)
                    + ", targetUrl: " + _json.dumps(t) + ", context: target}\n")
    for s in (seeds or []):
        jobs.append("  - type: requestor\n    parameters: {context: target}\n    requests:\n"
                    "      - {url: " + _json.dumps(s) + ", method: GET}\n")
    jobs.append("  - type: spider\n    parameters: {context: target, maxDuration: 3, maxDepth: 8}\n")
    jobs.append("  - type: spiderAjax\n    parameters: {context: target, maxDuration: 3, maxCrawlDepth: 8, "
                "numberOfBrowsers: 1, browserId: firefox-headless}\n")
    jobs.append("  - type: passiveScan-wait\n    parameters: {maxDuration: 3}\n")
    jobs.append("  - type: activeScan\n    parameters: {context: target, maxScanDurationInMins: "
                + str(max_scan_mins) + ", maxRuleDurationInMins: 4, maxAlertsPerRule: 10, threadPerHost: 4}\n"
                "    policyDefinition: {defaultStrength: Medium, defaultThreshold: Medium}\n")
    jobs.append("  - type: export\n    parameters: {context: target, type: url, source: all, "
                "fileName: /zap/wrk/zap-urls.txt}\n")
    jobs.append("  - type: report\n    parameters: {template: traditional-json-plus, reportDir: /zap/wrk, "
                "reportFile: zap-report, displayReport: false}\n    alwaysRun: true\n")
    return (
        "env:\n  contexts:\n    - name: target\n"
        "      urls: [" + _json.dumps(t) + "]\n      includePaths: [" + _json.dumps(inc) + "]\n"
        "      excludePaths: ['.*/logout.*', '.*/delete.*', '.*/reset-password.*', '.*socket.io.*']\n"
        "  parameters: {failOnError: false, continueOnFailure: true, progressToStdout: true}\njobs:\n"
        + "".join(jobs)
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
