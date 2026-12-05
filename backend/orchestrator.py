"""ProcureX Manager - runs the specialists, verifies them, and builds one report.

The manager never approves payments, rejects suppliers or contacts anyone. It
produces evidence, a payment-hold recommendation and a draft supplier query,
all for a person to decide on.
"""
from __future__ import annotations

import time
from decimal import Decimal
from pathlib import Path
from typing import Iterable, Optional

from . import guard, llm, red_team
from .extract import Document, load_document
from .invoice_agent import investigate
from .normalize import fmt_inr
from .schemas import ActionLogEntry, AgentResult, CaseReport, Finding
from .speccheck_agent import check
from .supplier_risk_agent import assess

ROLES = ["spec", "quotation", "purchase_order", "delivery_note", "invoice", "datasheet", "invoice_register",
         "delivery_history"]
SEV_ORDER = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "INFO": 4}


def load_case(paths: Iterable[str | Path], types: Optional[dict[str, str]] = None,
              names: Optional[dict[str, str]] = None) -> list[Document]:
    docs = []
    for p in paths:
        p = Path(p)
        key = str(p)
        docs.append(load_document(p, (types or {}).get(key) or (types or {}).get(p.name),
                                  (names or {}).get(key)))
    return docs


def case_files(case_dir: str | Path) -> list[Path]:
    d = Path(case_dir)
    return sorted([p for p in d.iterdir() if p.suffix.lower() in (".pdf", ".xlsx", ".xls", ".csv")])


def run_case(case_id: str, docs: list[Document], checks: Optional[set[str]] = None) -> CaseReport:
    t0 = time.perf_counter()
    checks = checks or {"invoice", "spec", "supplier_risk"}
    log: list[ActionLogEntry] = []

    def step(actor, action, detail="", dur=None):
        log.append(ActionLogEntry(actor=actor, action=action, detail=detail,
                                  duration_ms=round(dur, 1) if dur is not None else None))

    by_name = {d.name: d for d in docs}
    role: dict[str, Document] = {}
    for d in docs:
        step("manager", "ingest", f"{d.name} -> {d.doc_type} ({len(d.pages)} page(s)/sheet(s), {len(d.tables)} table(s))")
        if d.doc_type in ROLES and d.doc_type not in role:
            role[d.doc_type] = d
        for w in d.warnings:
            step("manager", "warning", f"{d.name}: {w}")
    missing = [r for r in ROLES[:6] if r not in role]
    if missing:
        step("manager", "missing_documents", ", ".join(missing))

    # 1. security scan before any agent reads the content
    t = time.perf_counter()
    security: list[Finding] = []
    for d in docs:
        security += guard.scan(d, start_id=len(security) + 1)
    step("injection_guard", "scan", f"{len(docs)} documents scanned, {len(security)} alert(s)", (time.perf_counter() - t) * 1000)

    agents: list[AgentResult] = []
    if "invoice" in checks:
        t = time.perf_counter()
        r = investigate(role.get("quotation"), role.get("purchase_order"), role.get("delivery_note"),
                        role.get("invoice"), role.get("invoice_register"))
        agents.append(r)
        step("invoice_investigator", "three_way_match", f"{len(r.findings)} finding(s), status {r.status}", (time.perf_counter() - t) * 1000)
    if "spec" in checks:
        t = time.perf_counter()
        r = check(role.get("spec"), role.get("datasheet"), role.get("purchase_order"))
        agents.append(r)
        c = r.details.get("counts", {})
        step("speccheck", "compare_parameters", f"{sum(c.values()) if c else 0} parameters: {c}", (time.perf_counter() - t) * 1000)
    if "supplier_risk" in checks:
        t = time.perf_counter()
        r = assess(role.get("purchase_order"), role.get("delivery_note"), role.get("delivery_history"))
        agents.append(r)
        step("supplier_risk", "delivery_reliability", f"{len(r.findings)} finding(s)", (time.perf_counter() - t) * 1000)

    # 2. independent verification of every finding
    t = time.perf_counter()
    all_f = [f for a in agents for f in a.findings] + security
    rt = red_team.review(all_f, by_name)
    agents.append(rt)
    s = rt.details["stats"]
    step("red_team", "verify", f"{s['evidence_verified']}/{s['evidence_checked']} citations confirmed, "
         f"{s['calculations_matched']}/{s['calculations_recomputed']} calculations reproduced, "
         f"{s['challenged']} challenged", (time.perf_counter() - t) * 1000)

    for a in agents:
        a.findings.sort(key=lambda f: (SEV_ORDER[f.severity], f.id))

    money = _money(agents, role)
    draft = _supplier_query(agents, role, money)
    step("manager", "report", "payment recommendation and draft supplier query prepared (not sent)")

    real = [f for f in all_f if f.severity not in ("INFO", "LOW")]
    if any(a.status == "ERROR" for a in agents):
        overall = "ERROR"
    elif not real:
        overall = "CLEAR"
    elif any(f.status == "REVIEW" for f in real):
        overall = "REQUIRES_REVIEW"
    else:
        overall = "ISSUES_FOUND"

    spec_counts = next((a.details.get("counts") for a in agents if a.agent == "speccheck"), None) or {}
    inv_issues = [f for a in agents if a.agent == "invoice_investigator" for f in a.findings if f.severity not in ("INFO", "LOW")]
    parts = []
    if money.get("hold_amount"):
        parts.append(f"Hold {fmt_inr(money['hold_amount'])} of {fmt_inr(money.get('invoice_total'))}")
    elif money.get("invoice_total") is not None and not inv_issues:
        parts.append(f"Invoice {fmt_inr(money['invoice_total'])} reconciles")
    parts.append(f"{len(inv_issues)} commercial issue(s)")
    if spec_counts:
        gaps = spec_counts.get("NON_COMPLIANT", 0) + spec_counts.get("MISSING", 0) + spec_counts.get("REVIEW", 0)
        parts.append(f"{gaps} of {sum(spec_counts.values())} spec parameters need action")
    if security:
        parts.append(f"{len(security)} security alert(s)")
    headline = " · ".join(parts)

    limitations = [
        "Scanned/image-only PDFs are not OCR'd; the system reports them instead of guessing.",
        "Line items are matched by item code, then description similarity; weak matches are sent for review.",
        "Supplier-risk statistics describe the supplied history only and are not forecasts.",
        "The system recommends; it never approves payments, rejects suppliers or sends messages.",
    ]
    if not llm.available():
        limitations.append("Running without an LLM: unusual layouts or wording may produce MISSING/REVIEW "
                           "rather than a match. Set GEMINI_API_KEY to enable match assistance.")

    return CaseReport(case_id=case_id, overall_status=overall, headline=headline,
                      documents=[{"name": d.name, "type": d.doc_type, "pages_or_sheets": len(d.pages),
                                  "tables": len(d.tables), "warnings": d.warnings} for d in docs],
                      agents=agents, money=money, security_alerts=security, supplier_query_draft=draft,
                      limitations=limitations, action_log=log, model=llm.model_label(),
                      runtime_ms=round((time.perf_counter() - t0) * 1000, 1))


def _money(agents: list[AgentResult], role: dict[str, Document]) -> dict:
    inv = next((a for a in agents if a.agent == "invoice_investigator"), None)
    if inv is None:
        return {}
    totals = inv.details.get("invoice_totals", {})
    rate = Decimal(str(inv.details.get("tax_rate_percent") or 0))
    disputed = Decimal(0)
    lines = []
    dup = None
    leakage = Decimal(0)
    for f in inv.findings:
        if f.issue_type in ("DUPLICATE_INVOICE_NUMBER", "POSSIBLE_DUPLICATE"):
            dup = f
        if f.issue_type == "PO_RATE_ABOVE_QUOTE" and f.potential_discrepancy:
            leakage += Decimal(str(f.potential_discrepancy))
        if f.values.get("counts_toward_invoice_dispute") and f.potential_discrepancy and f.potential_discrepancy > 0:
            amt = Decimal(str(f.potential_discrepancy))
            disputed += amt
            lines.append({"finding": f.id, "issue": f.issue_type, "amount_pre_tax": float(amt), "summary": f.summary})
    with_tax = (disputed * (1 + rate / 100)).quantize(Decimal("0.01"))
    total = totals.get("grand_total")
    out = {"currency": "INR", "invoice_total": total, "tax_rate_percent": float(rate),
           "disputed_pre_tax": float(disputed), "disputed_incl_tax": float(with_tax), "dispute_lines": lines,
           "po_above_quote_leakage": float(leakage)}
    if dup is not None:
        out["hold_amount"] = total
        out["release_amount"] = 0.0
        out["recommendation"] = (f"Do not pay yet: this invoice appears to be a duplicate ({dup.id}). Resolve the duplicate first; "
                                 f"after that, {fmt_inr(with_tax)} remains disputed and "
                                 f"{fmt_inr((Decimal(str(total)) - with_tax) if total else None)} is undisputed.")
        out["release_after_duplicate_resolved"] = float(Decimal(str(total)) - with_tax) if total else None
    elif disputed > 0 and total is not None:
        out["hold_amount"] = float(with_tax)
        out["release_amount"] = float(Decimal(str(total)) - with_tax)
        out["recommendation"] = (f"Hold {fmt_inr(with_tax)} (disputed amount incl. {rate.normalize()}% tax) and release "
                                 f"{fmt_inr(out['release_amount'])} after the usual approvals.")
    else:
        out["hold_amount"] = 0.0
        out["release_amount"] = total
        out["recommendation"] = "No invoice discrepancies found; proceed with the usual approvals."
    return out


def _supplier_query(agents: list[AgentResult], role: dict[str, Document], money: dict) -> Optional[str]:
    inv_r = next((a for a in agents if a.agent == "invoice_investigator"), None)
    spec_r = next((a for a in agents if a.agent == "speccheck"), None)
    items = []
    if inv_r:
        for f in inv_r.findings:
            if f.severity in ("HIGH", "CRITICAL", "MEDIUM") and f.issue_type not in ("DUPLICATE_INVOICE_NUMBER", "POSSIBLE_DUPLICATE", "MISSING_DOCUMENT", "PO_RATE_ABOVE_QUOTE", "OVER_DELIVERY"):
                amt = f" (difference {fmt_inr(f.potential_discrepancy, symbol='INR ')})" if f.potential_discrepancy else ""
                items.append(f"- {f.summary}{amt}")
    tech = []
    if spec_r:
        for f in spec_r.findings:
            if f.issue_type.startswith("SPEC_"):
                v = f.values
                tech.append(f"- {v.get('parameter')}: specification requires {v.get('requirement')}; datasheet "
                            + (f"states '{v.get('supplier_value')}'." if v.get("supplier_value") else "does not state a value."))
    if not items and not tech:
        return None
    inv = role.get("invoice")
    inv_no = inv.get_field("invoice no", "invoice number").value if inv and inv.get_field("invoice no", "invoice number") else "your invoice"
    po = role.get("purchase_order")
    po_no = po.get_field("po number", "order no").value if po and po.get_field("po number", "order no") else "our purchase order"
    body = [f"Subject: Clarifications needed - {inv_no} against {po_no}", "",
            "Dear Sir/Madam,", "",
            f"While reviewing {inv_no} against {po_no}, the delivery records and the project specification, "
            "we found the points below. Please clarify or send corrected documents.", ""]
    if items:
        body += ["Commercial:"] + items + [""]
    if tech:
        body += ["Technical (datasheet vs specification):"] + tech + [""]
    if money.get("hold_amount"):
        body += ["Payment of the disputed portion is on hold until these points are resolved.", ""]
    body += ["Regards,", "Procurement team", "",
             "[DRAFT generated by ProcureX - review and edit before sending. Not sent automatically.]"]
    return "\n".join(body)
