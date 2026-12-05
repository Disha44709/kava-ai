"""Agent 4 - Red Team verifier.

An independent pass that does not trust the other agents. For every finding it:
  1. re-opens each cited source and confirms the quoted text is really there
     (page text for PDFs, the exact row for spreadsheets) and locates its box
  2. recomputes every calculation with Decimal arithmetic
  3. enforces the honesty rules: no evidence -> human review; unverified
     evidence or wrong arithmetic -> CHALLENGED and confidence cut
"""
from __future__ import annotations

import ast
import operator
import re
import time
from decimal import Decimal

import pymupdf

from .extract import Document
from .normalize import clean
from .schemas import AgentResult, Evidence, Finding, RedTeamReview

AGENT = "red_team"
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


def safe_eval(expr: str) -> Decimal:
    """Evaluate + - * / ( ) over numbers only, in Decimal. Anything else raises."""
    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return Decimal(str(node.value))
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -ev(node.operand)
        raise ValueError(f"disallowed expression element: {ast.dump(node)[:60]}")
    return ev(ast.parse(expr, mode="eval"))


def _squash(s: str) -> str:
    return re.sub(r"\s+", "", s or "").lower()


def _verify_evidence(e: Evidence, docs: dict[str, Document]) -> tuple[bool, str]:
    d = docs.get(e.document)
    if d is None:
        return False, f"source document '{e.document}' not in this case"
    needle = _squash(e.extracted_text)
    if not needle:
        return False, "empty quote"
    if e.sheet is not None:
        df = d.frames.get(e.sheet)
        if df is None or e.row is None or not (2 <= e.row <= len(df) + 1):
            return False, f"sheet '{e.sheet}' row {e.row} not found"
        row_text = " | ".join(str(v) for v in df.iloc[e.row - 2].tolist())
        return (_squash(row_text) == needle or needle in _squash(row_text)), "row re-read"
    pages = [e.page] if e.page else list(range(1, len(d.pages) + 1))
    for p in pages:
        if 1 <= p <= len(d.pages) and needle in _squash(d.pages[p - 1]):
            if e.bbox is None and d.kind == "pdf":
                try:
                    with pymupdf.open(d.path) as pdf:
                        hits = pdf[p - 1].search_for(clean(e.extracted_text)[:80])
                        if hits:
                            r = hits[0]
                            for h in hits[1:]:
                                if abs(h.y0 - r.y1) < 20:
                                    r |= h
                            e.bbox = [r.x0, r.y0, r.x1, r.y1]
                except Exception:
                    pass
            return True, f"found on page {p}"
    return False, "quoted text not found at the cited location"


def review(findings: list[Finding], docs: dict[str, Document]) -> AgentResult:
    t0 = time.perf_counter()
    stats = {"findings_reviewed": 0, "evidence_checked": 0, "evidence_verified": 0, "calculations_recomputed": 0,
             "calculations_matched": 0, "accepted": 0, "challenged": 0, "needs_human_review": 0}
    challenges: list[dict] = []
    for f in findings:
        stats["findings_reviewed"] += 1
        notes: list[str] = []
        ok = True
        for e in f.evidence:
            stats["evidence_checked"] += 1
            good, why = _verify_evidence(e, docs)
            e.verified = good
            if good:
                stats["evidence_verified"] += 1
            else:
                ok = False
                notes.append(f"evidence in {e.document} ({e.location}) could not be confirmed: {why}")
        if f.calculation is not None:
            stats["calculations_recomputed"] += 1
            try:
                val = safe_eval(f.calculation.expression)
                f.calculation.recomputed = float(round(val, 2))
                f.calculation.matches = abs(val - Decimal(str(f.calculation.result))) <= Decimal("0.01")
                if f.potential_discrepancy is not None and abs(val - Decimal(str(f.potential_discrepancy))) > Decimal("0.01"):
                    f.calculation.matches = False
            except Exception as exc:
                f.calculation.matches = False
                notes.append(f"calculation could not be evaluated safely: {exc}")
            if f.calculation.matches:
                stats["calculations_matched"] += 1
                notes.append(f"recomputed {f.calculation.expression} = {f.calculation.recomputed:,.2f}")
            else:
                ok = False
                notes.append("calculation does not reproduce the stated amount")
        if not f.evidence and f.issue_type not in ("MISSING_DOCUMENT", "EXTRACTION_FAILED"):
            verdict = "NEEDS_HUMAN_REVIEW"
            notes.append("finding has no source evidence; it must not be presented as verified")
            f.status = "REVIEW"
            f.evidence_complete = False
            f.human_review_required = True
        elif ok:
            verdict = "ACCEPTED"
            if f.evidence:
                notes.insert(0, f"all {len(f.evidence)} cited sources re-read and confirmed")
        else:
            verdict = "CHALLENGED"
            f.confidence = round(f.confidence * 0.6, 3)
            f.status = "REVIEW"
            f.human_review_required = True
            f.evidence_complete = False
            challenges.append({"finding": f.id, "notes": notes})
        f.red_team = RedTeamReview(verdict=verdict, notes=notes)
        stats[{"ACCEPTED": "accepted", "CHALLENGED": "challenged", "NEEDS_HUMAN_REVIEW": "needs_human_review"}[verdict]] += 1
    status = "CLEAR" if not challenges and stats["needs_human_review"] == 0 else "REQUIRES_REVIEW"
    return AgentResult(agent=AGENT, status=status, findings=[], details={"stats": stats, "challenges": challenges},
                       runtime_ms=round((time.perf_counter() - t0) * 1000, 1))
