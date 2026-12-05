"""Readable exports of a CaseReport (Markdown; JSON comes from the model itself)."""
from __future__ import annotations

from .normalize import fmt_inr
from .schemas import CaseReport

ICON = {"CRITICAL": "🟥", "HIGH": "🟧", "MEDIUM": "🟨", "LOW": "🟦", "INFO": "⬜"}


def to_markdown(r: CaseReport) -> str:
    L = [f"# ProcureX investigation - {r.case_id}", "",
         f"**Status:** {r.overall_status}  ", f"**Summary:** {r.headline}  ",
         f"**Generated:** {r.generated_at} · **Reading mode:** {r.mode} · **Model:** {r.model} · **Run time:** {r.runtime_ms:.0f} ms", ""]
    if r.ai_usage:
        u = r.ai_usage
        L += [f"AI usage: {u.get('calls', 0)} call(s), {u.get('prompt_tokens', 0):,} input / {u.get('output_tokens', 0):,} output tokens"
              + (f", estimated ${u['estimated_cost_usd']}" if u.get("estimated_cost_usd") is not None else "") + ".", ""]
    ai_docs = [d["name"] for d in r.documents if d.get("read_by") in ("ai", "rules+ai")]
    if ai_docs:
        L += [f"Read by AI: {', '.join(ai_docs)}.", ""]
    m = r.money
    if m:
        L += ["## Payment recommendation", "", m.get("recommendation", ""), "",
              "| | Amount |", "|---|---|",
              f"| Invoice total | {fmt_inr(m.get('invoice_total'))} |",
              f"| Disputed (pre-tax) | {fmt_inr(m.get('disputed_pre_tax'))} |",
              f"| Disputed incl. tax @ {m.get('tax_rate_percent')}% | {fmt_inr(m.get('disputed_incl_tax'))} |",
              f"| Recommended hold | {fmt_inr(m.get('hold_amount'))} |", ""]
        if m.get("po_above_quote_leakage"):
            L += [f"PO placed above the quoted price by {fmt_inr(m['po_above_quote_leakage'])} (procurement variance, "
                  "not an invoice error).", ""]
    if r.security_alerts:
        L += ["## Security alerts", ""]
        for f in r.security_alerts:
            L += [f"- {ICON[f.severity]} **{f.issue_type}** - {f.summary}",
                  f"  - Source: {f.evidence[0].document}, {f.evidence[0].location}: \"{f.evidence[0].extracted_text[:200]}\""]
        L.append("")
    for a in r.agents:
        if a.agent == "red_team":
            s = a.details["stats"]
            L += ["## Red Team verification", "",
                  f"{s['evidence_verified']}/{s['evidence_checked']} citations re-read and confirmed · "
                  f"{s['calculations_matched']}/{s['calculations_recomputed']} calculations reproduced · "
                  f"{s['accepted']} accepted, {s['challenged']} challenged, {s['needs_human_review']} need human review", ""]
            continue
        L += [f"## {a.agent.replace('_', ' ').title()} - {a.status}", ""]
        if a.agent == "speccheck" and a.details.get("parameters"):
            L += ["| Parameter | Requirement | Supplier value | Status | Comparison |", "|---|---|---|---|---|"]
            for p in a.details["parameters"]:
                L.append(f"| {p['parameter']} | {p['requirement_text']} | {p.get('supplier_value_text') or '-'} | "
                         f"**{p['status']}** | {p.get('comparison') or p['reason']} |")
            L.append("")
        if not a.findings:
            L += ["No findings.", ""]
        for f in a.findings:
            L.append(f"### {ICON[f.severity]} {f.id} · {f.issue_type} · {f.severity}")
            L.append(f"{f.summary}  ")
            if f.calculation:
                L.append(f"Calculation: `{f.calculation.expression}` = {f.calculation.result:,.2f}"
                         + (" (recomputed by Red Team ✓)" if f.calculation.matches else ""))
            L.append(f"Confidence {f.confidence:.2f} · status {f.status} · human review: "
                     f"{'yes' if f.human_review_required else 'no'} · Red Team: {f.red_team.verdict if f.red_team else '-'}  ")
            L.append(f"**Next step:** {f.recommended_action}")
            for e in f.evidence:
                L.append(f"- 📄 {e.document} - {e.location}: \"{e.extracted_text[:160]}\"" + (" ✓" if e.verified else ""))
            L.append("")
    if r.rejected_ai_proposals:
        L += ["## AI proposals rejected by the Red Team (unsupported)", ""]
        L += [f"- {f.issue_type}: {f.summary} ({'; '.join(f.red_team.notes[:1])})" for f in r.rejected_ai_proposals] + [""]
    if r.supplier_query_draft:
        L += ["## Draft supplier query (not sent)", "", "```", r.supplier_query_draft, "```", ""]
    L += ["## Limitations", ""] + [f"- {x}" for x in r.limitations] + ["", "## Action log", ""]
    for e in r.action_log:
        L.append(f"- `{e.ts}` **{e.actor}** {e.action}: {e.detail}" + (f" ({e.duration_ms} ms)" if e.duration_ms else ""))
    return "\n".join(L) + "\n"
