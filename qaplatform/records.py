"""The record types that flow through the whole pipeline to the Postgres/Grafana sink.

Deliberately stdlib-only (hashlib + dataclasses). This lets the Tier-3 sandbox code
(qaplatform.sandbox.{run,normalize,bola}) import FindingRecord/TestRecord/fingerprint inside a
network-less, dependency-free guest, where importing qaplatform.execute.smoke (playwright,
tree-sitter) is impossible. smoke.py re-exports these names, so existing
`from qaplatform.execute.smoke import FindingRecord` call sites are unaffected and get the very
same objects.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field


@dataclass
class ComponentRecord:
    key: str
    route: str
    kind: str
    label: str
    source: str
    code_file: str = ""
    code_line: int | None = None
    handler: str = ""
    selector: str = ""
    role: str = ""
    name: str = ""
    href: str | None = None
    attrs: dict = field(default_factory=dict)
    intent: dict = field(default_factory=dict)
    action_class: str = "safe"
    conditional: bool = False
    page_url: str | None = None
    page_protected: bool = False
    visible: bool = False
    enabled: bool = True
    in_dialog: bool = False
    status: str = "untested"
    notes: str = ""
    reveal: list = field(default_factory=list)
    smoke_signals: dict = field(default_factory=dict)
    db_id: int | None = None


@dataclass
class TestRecord:
    test_key: str
    name: str
    technique: str
    category: str
    route: str
    steps: list = field(default_factory=list)
    expected: str = ""
    observed: str = ""
    status: str = "pass"
    duration_ms: int = 0
    reproduced_n: int = 0
    reproduced_m: int = 0
    component_key: str | None = None
    db_id: int | None = None


@dataclass
class FindingRecord:
    fingerprint: str
    route: str
    category: str
    severity: str
    title: str
    description: str = ""
    expected: str = ""
    observed: str = ""
    standard_ref: str = ""
    viewport: str = ""
    confidence: float = 0.9
    reproduced_n: int = 0
    reproduced_m: int = 0
    status: str = "reported"
    bucket: str = ""  # problem | review | info — set before the report (see report.html.finding_bucket)
    evidence: list = field(default_factory=list)
    component_key: str | None = None
    test_key: str | None = None


def fingerprint(*parts: str) -> str:
    return hashlib.sha1("|".join(p or "" for p in parts).encode("utf-8")).hexdigest()[:20]


def step_of(comp: "ComponentRecord") -> dict:
    return {"selector": comp.selector, "role": comp.role, "name": comp.name or comp.label,
            "file": comp.code_file or None}
