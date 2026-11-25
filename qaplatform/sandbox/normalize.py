"""Normalize ZAP / Nuclei / sqlmap output into FindingRecord (same contract as execute/sast.py).

Field paths are pinned to the real 2026 formats:
  - ZAP  : traditional-json-plus report -> site[].alerts[]{name,pluginid,riskcode,confidence,desc,
           solution,reference,cweid}, instances[]{uri,method,param,attack,evidence,request-*,response-*}
  - Nuclei: JSONL ResultEvent per line -> info.{name,severity,remediation,classification.cwe-id},
            matched-at, fuzzing_parameter, request, response, template-id, curl-command
  - sqlmap: REST /scan/<id>/log messages (or on-disk log text) carrying the canonical
            "Parameter: / Type: / Title: / Payload:" injection block (no native JSON report exists)

These parsers are pure (text/JSON in, findings out) so they're fixture-tested with no scanner running.
A confirmed exploit -> status reported / bucket problem; an unconfirmed/low-confidence alert ->
needs_review / review, so scanner noise never dilutes the headline.
"""
from __future__ import annotations

import json
import re

from qaplatform.execute.smoke import FindingRecord, fingerprint

CATEGORY = "security"

# ZAP riskcode (string) -> our severity
_ZAP_RISK = {"3": "high", "2": "medium", "1": "low", "0": "info"}
_ZAP_CONF = {"3": 0.9, "2": 0.75, "1": 0.5, "0": 0.3}


def _mk(kind, route, sev, title, desc, observed, ref, conf, evidence, confirmed) -> FindingRecord:
    status = "reported" if (confirmed and conf >= 0.7) else "needs_review"
    bucket = "problem" if (confirmed and sev in ("critical", "high", "medium") and conf >= 0.7) else (
        "info" if sev == "info" else "review")
    return FindingRecord(
        fingerprint=fingerprint("intrusive", kind, route), route=route, category=CATEGORY,
        severity=sev, title=title, description=desc, expected="The input is handled safely (no injection / proper authorization)",
        observed=observed, standard_ref=ref, confidence=conf, reproduced_n=1, reproduced_m=1,
        status=status, bucket=bucket, evidence=evidence,
    )


def _dedup(findings: list[FindingRecord]) -> list[FindingRecord]:
    seen, out = set(), []
    for f in findings:
        if f.fingerprint not in seen:
            seen.add(f.fingerprint)
            out.append(f)
    return out


def normalize_zap(report: dict | str) -> list[FindingRecord]:
    if isinstance(report, str):
        try:
            report = json.loads(report)
        except Exception:
            return []
    out: list[FindingRecord] = []
    for site in report.get("site", []) or []:
        for a in site.get("alerts", []) or []:
            sev = _ZAP_RISK.get(str(a.get("riskcode", "")), "info")
            conf = _ZAP_CONF.get(str(a.get("confidence", "")), 0.5)
            name = a.get("name") or a.get("alert") or f"ZAP {a.get('pluginid')}"
            cwe = a.get("cweid")
            ref = f"ZAP {a.get('pluginid')}" + (f" / CWE-{cwe}" if cwe and str(cwe) != "-1" else "") + (f" / {a.get('reference','').splitlines()[0]}" if a.get("reference") else "")
            instances = a.get("instances", []) or [{}]
            inst = instances[0]
            route = inst.get("uri") or site.get("@name") or "(sandbox)"
            ev = [{"type": "requests", "items": [{
                "method": inst.get("method"), "url": inst.get("uri"),
                "param": inst.get("param"), "attack": inst.get("attack"), "status": "see evidence"}]}]
            req = (inst.get("request-header", "") + inst.get("request-body", "")).strip()
            resp = (inst.get("response-header", "") + inst.get("response-body", "")).strip()
            if req or resp:
                ev.append({"type": "console", "messages": [f"REQUEST:\n{req[:1500]}", f"RESPONSE:\n{resp[:1500]}"]})
            # ZAP active alerts at Medium+ confidence are reproduced exploits; Low confidence stays review.
            confirmed = str(a.get("confidence", "")) in ("2", "3")
            out.append(_mk("zap-" + str(a.get("pluginid")), route, sev, f"{name} at {inst.get('param') or route}",
                           re.sub("<[^>]+>", "", a.get("desc", ""))[:400], f"ZAP active scan: {name} (param {inst.get('param')!r}, payload {inst.get('attack')!r})",
                           ref, conf, ev, confirmed))
    return _dedup(out)


def normalize_nuclei(jsonl: str) -> list[FindingRecord]:
    out: list[FindingRecord] = []
    for line in (jsonl or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except Exception:
            continue
        info = r.get("info", {}) or {}
        sev = (info.get("severity") or "info").lower()
        if sev not in ("critical", "high", "medium", "low", "info"):
            sev = "info"
        route = r.get("matched-at") or r.get("host") or r.get("url") or "(sandbox)"
        cwes = (info.get("classification", {}) or {}).get("cwe-id") or []
        cve = (info.get("classification", {}) or {}).get("cve-id") or []
        ref = f"Nuclei {r.get('template-id')}" + (f" / {', '.join(cwes)}" if cwes else "") + (f" / {', '.join(cve)}" if cve else "")
        param = r.get("fuzzing_parameter") or ""
        ev = [{"type": "requests", "items": [{"method": "", "url": route, "param": param}]}]
        if r.get("request") or r.get("response"):
            ev.append({"type": "console", "messages": [f"REQUEST:\n{str(r.get('request',''))[:1500]}", f"RESPONSE:\n{str(r.get('response',''))[:1500]}"]})
        if r.get("curl-command"):
            ev.append({"type": "console", "messages": [f"repro: {r['curl-command']}"]})
        # a DAST/fuzzing hit with a matcher that fired is a reproduced finding.
        confirmed = bool(r.get("is_fuzzing_result") or r.get("matcher-status")) and sev in ("critical", "high", "medium")
        conf = {"critical": 0.9, "high": 0.85, "medium": 0.7, "low": 0.5, "info": 0.4}[sev]
        out.append(_mk("nuclei-" + str(r.get("template-id")), route, sev,
                       f"{info.get('name') or r.get('template-id')} at {param or route}",
                       (info.get("description") or "")[:400],
                       f"Nuclei {r.get('template-id')} matched (param {param!r})",
                       ref, conf, ev, confirmed))
    return _dedup(out)


# sqlmap canonical injection block (from REST /scan/<id>/log messages or on-disk log text)
_SQLMAP_BLOCK = re.compile(
    r"Parameter:\s*(?P<param>.+?)\s*\((?P<place>[^)]+)\).*?"
    r"Type:\s*(?P<type>.+?)\s*(?:\n|\\n).*?"
    r"Title:\s*(?P<title>.+?)\s*(?:\n|\\n).*?"
    r"Payload:\s*(?P<payload>.+?)\s*(?:\n|\\n|$)",
    re.S,
)


def normalize_sqlmap(log_text: str, route: str = "(sandbox)") -> list[FindingRecord]:
    """Parse confirmed injection points from sqlmap's log text. Each distinct (param, place) is one
    finding. We never dump data, so the proof is the confirmed injection vector, not extracted rows."""
    out: list[FindingRecord] = []
    text = log_text or ""
    # the REST /log surface may deliver messages JSON-escaped; normalize both.
    for m in _SQLMAP_BLOCK.finditer(text):
        param = m.group("param").strip()
        place = m.group("place").strip()
        typ = m.group("type").strip()
        payload = m.group("payload").strip()
        ev = [{"type": "console", "messages": [
            f"Parameter: {param} ({place})", f"Type: {typ}", f"Payload: {payload[:400]}"]}]
        out.append(_mk(f"sqlmap-{param}-{place}", route, "high",
                       f"SQL injection in parameter '{param}' ({place})",
                       "sqlmap confirmed an injectable parameter. An attacker can read/alter the database via this input.",
                       f"sqlmap confirmed: {typ}",
                       "OWASP WSTG-INPV-05 / CWE-89 / OWASP Top-10 A03", 0.9, ev, confirmed=True))
    return _dedup(out)
