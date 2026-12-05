"""Agent 3 - Supplier Risk (delivery reliability).

Uses only the records supplied: the PO's promised date, the delivery note date
and an optional delivery-history sheet. Historical statistics are labelled as
observations, never as a forecast of what will happen.
"""
from __future__ import annotations

import math
import statistics
import time
from typing import Optional

from rapidfuzz import fuzz

from .extract import Document
from .normalize import clean, parse_date
from .schemas import AgentResult, Evidence, Finding

AGENT = "supplier_risk"


def _pct(sorted_vals: list[int], p: float) -> int:
    """Nearest-rank percentile."""
    k = max(1, math.ceil(p / 100 * len(sorted_vals)))
    return sorted_vals[k - 1]


def assess(purchase_order: Optional[Document], delivery_note: Optional[Document],
           history: Optional[Document] = None) -> AgentResult:
    t0 = time.perf_counter()
    findings: list[Finding] = []
    details: dict = {}
    supplier = None
    if purchase_order:
        kv = purchase_order.get_field("supplier", "vendor")
        supplier = clean(kv.value).replace("(synthetic supplier)", "").strip() if kv else None
    details["supplier"] = supplier

    promised_kv = purchase_order.get_field("delivery date", "required by", "delivery by", "delivery schedule") if purchase_order else None
    actual_kv = delivery_note.get_field("date", "challan date", "delivery date", "dated") if delivery_note else None
    promised = parse_date(promised_kv.value) if promised_kv else None
    actual = parse_date(actual_kv.value) if actual_kv else None
    if promised and actual:
        delay = (actual - promised).days
        details["this_order"] = {"promised": promised.isoformat(), "delivered": actual.isoformat(), "delay_days": delay}
        ev = [purchase_order.evidence(promised_kv.line, page=promised_kv.page, location=f"page {promised_kv.page}, header"),
              delivery_note.evidence(actual_kv.line, page=actual_kv.page, location=f"page {actual_kv.page}, header")]
        if delay > 0:
            findings.append(Finding(
                id="SUP-01", agent=AGENT, issue_type="LATE_DELIVERY",
                summary=f"Delivered {delay} day(s) after the PO delivery date ({promised.isoformat()} -> {actual.isoformat()}).",
                severity="MEDIUM" if delay <= 14 else "HIGH", values={"delay_days": delay},
                evidence=ev, confidence=0.95, human_review_required=False,
                recommended_action="Check the PO for liquidated-damages or delay clauses and record the delay "
                                   "against the supplier's performance."))
    else:
        details["this_order"] = None

    if history is not None and history.frames:
        rows = []
        for sheet, df in history.frames.items():
            cols = {c.lower(): c for c in df.columns}
            c_sup = next((cols[c] for c in cols if "supplier" in c or "vendor" in c), None)
            c_pro = next((cols[c] for c in cols if "promised" in c or "due" in c), None)
            c_act = next((cols[c] for c in cols if "actual" in c or "delivered" in c), None)
            if not (c_pro and c_act):
                continue
            for i, r in df.iterrows():
                if supplier and c_sup and fuzz.partial_ratio(supplier.lower(), str(r[c_sup]).lower()) < 85:
                    continue
                p, a = parse_date(r[c_pro]), parse_date(r[c_act])
                if p and a:
                    rows.append(((a - p).days, sheet, int(i) + 2, " | ".join(str(v) for v in r.tolist())))
        if rows:
            delays = sorted(d for d, *_ in rows)
            n = len(delays)
            on_time = sum(1 for d in delays if d <= 0)
            stats = {"orders": n, "on_time": on_time, "on_time_rate": round(on_time / n, 2),
                     "median_delay_days": statistics.median(delays), "mean_delay_days": round(statistics.mean(delays), 1),
                     "p10_delay_days": _pct(delays, 10), "p90_delay_days": _pct(delays, 90), "max_delay_days": delays[-1]}
            details["history"] = stats
            worst = sorted(rows, key=lambda x: -x[0])[:3]
            ev = [history.evidence(txt, sheet=sh, row=rw) for _, sh, rw, txt in worst]
            late_now = bool(details.get("this_order") and details["this_order"]["delay_days"] > 0)
            sev = "MEDIUM" if (stats["on_time_rate"] < 0.6 and late_now) else "LOW"
            findings.append(Finding(
                id=f"SUP-{len(findings) + 1:02d}", agent=AGENT, issue_type="DELIVERY_RELIABILITY_HISTORY",
                summary=(f"Historical observation from {n} past orders (not a forecast): {on_time}/{n} on time; "
                         f"median delay {stats['median_delay_days']} days; 80% of past delays fell between "
                         f"{stats['p10_delay_days']} and {stats['p90_delay_days']} days."
                         + (" Small sample: treat as indicative only." if n < 20 else "")),
                severity=sev, values=stats, evidence=ev, confidence=0.9 if n >= 8 else 0.7,
                human_review_required=False,
                recommended_action=f"For time-critical items from this supplier, plan with a buffer of about "
                                   f"{stats['p90_delay_days']} days and confirm dispatch dates in writing."))
    else:
        details["history"] = None

    status = "ISSUES_FOUND" if any(f.severity in ("MEDIUM", "HIGH") for f in findings) else "CLEAR"
    return AgentResult(agent=AGENT, status=status, findings=findings, details=details,
                       runtime_ms=round((time.perf_counter() - t0) * 1000, 1))
