"""Agent 5 - AI Reviewer (open-ended).

The rule-based agents only find issue types they were written for. The AI
Reviewer reads the whole case and proposes ADDITIONAL issues (payment or
warranty terms that differ, escalation clauses, missing certificates, expired
validity...). Its proposals:
  * must quote the documents exactly, with document and page
  * are verified by the Red Team; unsupported proposals are rejected and counted
  * never carry money and never change the payment hold
  * are always POSSIBLE / human review, confidence capped at 0.7
"""
from __future__ import annotations

import re
import time

from . import llm
from .extract import Document
from .normalize import clean
from .schemas import AgentResult, Evidence, Finding

AGENT = "ai_reviewer"
MAX_CONF = 0.7


def review(docs: list[Document], known: list[Finding]) -> AgentResult:
    t0 = time.perf_counter()
    if not llm.available():
        return AgentResult(agent=AGENT, status="SKIPPED", details={"reason": "no AI provider configured"},
                           model=llm.model_label())
    texts: dict[str, list[str]] = {}
    for d in docs:
        if d.kind == "pdf" and d.scanned and d.ai_raw:
            # scanned page: give the reviewer what the AI reader saw (still quoted data)
            texts[d.name] = ["\n".join(f"{k.label}: {k.value}" for k in d.kv) + "\n" +
                             "\n".join(t for _, t in d.blocks)]
        else:
            texts[d.name] = d.pages
    known_lines = [f"{f.issue_type}: {f.summary[:140]}" for f in known]
    raw = llm.review_case(texts, known_lines)
    names = {d.name for d in docs}
    findings: list[Finding] = []
    known_types = {f.issue_type for f in known}
    for i, r in enumerate(raw, 1):
        if not isinstance(r, dict):
            continue
        it = re.sub(r"[^A-Z0-9_]", "", str(r.get("issue_type", "AI_OBSERVATION")).upper()) or "AI_OBSERVATION"
        if it in known_types:
            continue
        ev = []
        for e in r.get("evidence") or []:
            if not isinstance(e, dict) or e.get("document") not in names or not clean(str(e.get("quote", ""))):
                continue
            pg = int(e["page"]) if str(e.get("page", "")).isdigit() else None
            ev.append(Evidence(document=e["document"], location=f"page {pg or '?'} (quoted by AI reviewer)",
                               extracted_text=clean(str(e["quote"]))[:400], page=pg, read_by="ai"))
        sev = str(r.get("severity", "MEDIUM")).upper()
        sev = sev if sev in ("LOW", "MEDIUM", "HIGH") else "MEDIUM"
        try:
            conf = min(float(r.get("confidence", 0.6)), MAX_CONF)
        except (TypeError, ValueError):
            conf = 0.6
        findings.append(Finding(
            id=f"AIR-{len(findings) + 1:02d}", agent=AGENT, issue_type=it,
            summary=clean(str(r.get("summary", "")))[:400] or it, severity=sev, status="POSSIBLE",
            values={"counts_toward_invoice_dispute": False, "proposed_by": "AI reviewer"},
            evidence=ev, confidence=max(0.0, conf), evidence_complete=bool(ev), human_review_required=True,
            recommended_action=clean(str(r.get("recommended_action", "Review with the supplier.")))[:300]))
    return AgentResult(agent=AGENT, status="ISSUES_FOUND" if findings else "CLEAR", findings=findings,
                       details={"proposals": len(raw)}, model=llm.model_label(),
                       runtime_ms=round((time.perf_counter() - t0) * 1000, 1))
