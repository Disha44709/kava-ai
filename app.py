"""ProcureX - Streamlit demo UI.   Run:  streamlit run app.py"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pymupdf
import streamlit as st

from backend.extract import load_document
from backend.normalize import fmt_inr
from backend.orchestrator import case_files, resolve_mode, run_case
from backend.report import to_markdown
from backend import llm

ROOT = Path(__file__).resolve().parent
CASES = ROOT / "data" / "cases"
DOC_TYPES = ["auto", "spec", "quotation", "purchase_order", "delivery_note", "invoice", "datasheet",
             "invoice_register", "delivery_history"]
SEV_COLOR = {"CRITICAL": "#B42318", "HIGH": "#D9480F", "MEDIUM": "#B08800", "LOW": "#1C6DD0", "INFO": "#667085"}
SPEC_COLOR = {"COMPLIANT": "#1A7F37", "NON_COMPLIANT": "#B42318", "MISSING": "#B08800", "REVIEW": "#6941C6"}

st.set_page_config(page_title="ProcureX", page_icon="🔎", layout="wide")
st.markdown("""
<style>
.block-container {padding-top: 3.2rem; max-width: 1400px;}
.px-title {font-size: 2.0rem; font-weight: 800; letter-spacing: -0.02em; margin-bottom: 0;}
.px-sub {color: #667085; margin-top: 0.1rem;}
.px-kpi {border: 1px solid #E4E7EC; border-radius: 12px; padding: 12px 14px; background: #FFFFFF;}
.px-kpi .l {font-size: 0.72rem; color: #667085; text-transform: uppercase; letter-spacing: .04em; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;}
.px-kpi .v {font-size: 1.25rem; font-weight: 750; margin-top: 2px; white-space: nowrap;}
.px-badge {display:inline-block; padding: 1px 8px; border-radius: 999px; color: white; font-size: .72rem; font-weight: 700;}
.px-alert {border-left: 5px solid #B42318; background: #FEF3F2; padding: 10px 14px; border-radius: 8px; margin: 8px 0;}
.px-head {border-radius: 12px; padding: 12px 16px; background: #F2F4F7; font-size: 1.05rem; font-weight: 650;}
.px-ok {color: #1A7F37; font-weight: 700;}
</style>""", unsafe_allow_html=True)


def badge(text: str, color: str) -> str:
    return f'<span class="px-badge" style="background:{color}">{text}</span>'


def kpi(col, label: str, value: str, color: str = "#101828"):
    col.markdown(f'<div class="px-kpi"><div class="l">{label}</div><div class="v" style="color:{color}">{value}</div></div>',
                 unsafe_allow_html=True)


def clear_uploaded_files():
    st.session_state["upload_widget_generation"] += 1
    st.session_state.pop("report", None)
    st.session_state.pop("docs", None)


@st.cache_data(show_spinner=False)
def render_region(path: str, page: int, boxes: tuple, zoom: float = 2.0) -> bytes:
    """Render the part of a PDF page around the evidence boxes, with the boxes highlighted."""
    with pymupdf.open(path) as pdf:
        pg = pdf[page - 1]
        for b in boxes:
            r = pymupdf.Rect(b) + (-2, -2, 2, 2)
            pg.draw_rect(r, color=(0.85, 0.2, 0.1), fill=(1, 0.85, 0.2), fill_opacity=0.35, width=1.6)
        if boxes:
            y0 = max(0, min(b[1] for b in boxes) - 110)
            y1 = min(pg.rect.height, max(b[3] for b in boxes) + 110)
            clip = pymupdf.Rect(0, y0, pg.rect.width, y1)
        else:
            clip = pg.rect
        return pg.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip).tobytes("png")


# ---------------- sidebar: choose input ----------------
with st.sidebar:
    st.markdown("### 🔎 ProcureX")
    st.caption("Evidence-backed procurement investigation for construction")
    mode = st.radio("Documents", ["Sample case", "Upload files"], horizontal=True)
    files: list[tuple[Path, str | None, str]] = []
    if mode == "Sample case":
        labels = {"case_a_alpha_transformers": "A · Project Alpha transformers (issues)",
                  "case_b_clean": "B · Clean case (should find nothing)",
                  "case_c_ups_heldout": "C · UPS package (held-out layout)",
                  "case_d_scanned_delivery": "D · Scanned delivery note"}
        case = st.selectbox("Case", sorted(p.name for p in CASES.iterdir() if p.is_dir()),
                            format_func=lambda x: labels.get(x, x))
        for p in case_files(CASES / case):
            files.append((p, None, p.name))
        st.caption(" · ".join(p.name for p, _, _ in files))
        case_id = case
    else:
        st.session_state.setdefault("upload_widget_generation", 0)
        ups = st.file_uploader("PDF / XLSX / CSV", type=["pdf", "xlsx", "xls", "csv"],
                               accept_multiple_files=True,
                               key=f"uploaded_files_{st.session_state['upload_widget_generation']}")
        if ups:
            st.button("Clear uploads & results", on_click=clear_uploaded_files, width="stretch")
        tmp = Path(tempfile.gettempdir()) / "procurex_uploads"
        tmp.mkdir(exist_ok=True)
        for u in ups or []:
            dest = tmp / u.name
            dest.write_bytes(u.getbuffer())
            t = st.selectbox(f"Type of {u.name}", DOC_TYPES, key=f"t_{u.name}")
            files.append((dest, None if t == "auto" else t, u.name))
        case_id = "uploaded case"
    checks = st.multiselect("Specialists", ["invoice", "spec", "supplier_risk"], default=["invoice", "spec", "supplier_risk"])
    ai_ok = llm.available()
    mode_labels = {"rules": "Rules only", "hybrid": "Hybrid: AI reads what rules can't", "ai": "AI-first reading"}
    opts = list(mode_labels) if ai_ok else ["rules"]
    mode = st.radio("Reading mode", opts, index=opts.index(resolve_mode(None)) if resolve_mode(None) in opts else 0,
                    format_func=lambda m: mode_labels[m])
    if not ai_ok:
        st.caption("Set GEMINI_API_KEY to enable the hybrid and AI-first modes.")
    ai_review = st.checkbox("AI Reviewer (open-ended issues)", value=ai_ok and mode != "rules", disabled=not ai_ok or mode == "rules")
    go = st.button("▶ Run investigation", type="primary", use_container_width=True, disabled=not files)
    st.divider()
    st.caption(f"Model: {llm.model_label()}")
    st.caption("Recommends only: never approves payments, rejects suppliers or sends messages.")

st.markdown('<div class="px-title">ProcureX</div><div class="px-sub">Quotation · PO · delivery note · invoice · '
            'datasheet → verified findings with the exact source, ready for a human decision</div>', unsafe_allow_html=True)
st.write("")

if go:
    with st.status("Running investigation…", expanded=True) as status:
        docs = []
        for p, t, name in files:
            try:
                docs.append(load_document(p, t, name))
                st.write(f"📄 {name} → **{docs[-1].doc_type}**")
            except ValueError as e:
                st.error(str(e))
        st.write(("🤖 AI reader → " if mode != "rules" else "") + "🛡️ Injection guard → 🧾 Invoice Investigator → "
                 "📐 SpecCheck → 🚚 Supplier Risk → " + ("💡 AI Reviewer → " if ai_review and mode != "rules" else "") + "🔁 Red Team")
        rep = run_case(case_id, docs, set(checks), mode=mode, ai_review=ai_review)
        st.session_state["report"] = rep
        st.session_state["docs"] = {d.name: d.path for d in docs}
        status.update(label=f"Done in {rep.runtime_ms:.0f} ms", state="complete", expanded=False)

rep = st.session_state.get("report")
if rep is None:
    st.info("Pick a sample case (or upload documents) and press **Run investigation**.")
    st.stop()
paths = st.session_state["docs"]

# ---------------- headline ----------------
st.markdown(f'<div class="px-head">{rep.headline}</div>', unsafe_allow_html=True)
mode_txt = {"rules": "Rules only", "hybrid": "Hybrid", "ai": "AI-first"}.get(rep.mode, rep.mode)
ai_docs = [d["name"] for d in rep.documents if d.get("read_by") in ("ai", "rules+ai")]
u = rep.ai_usage or {}
st.caption(f"Reading mode: **{mode_txt}**" + (f" · AI read: {', '.join(ai_docs)}" if ai_docs else "")
           + (f" · AI calls {u.get('calls', 0)}, tokens {u.get('prompt_tokens', 0):,} in / {u.get('output_tokens', 0):,} out"
              + (f", ≈ ${u['estimated_cost_usd']}" if u.get("estimated_cost_usd") is not None else "") if u else "")
           + f" · {rep.runtime_ms / 1000:.1f} s")
st.write("")
m = rep.money
inv = next((a for a in rep.agents if a.agent == "invoice_investigator"), None)
spec = next((a for a in rep.agents if a.agent == "speccheck"), None)
rt = next(a for a in rep.agents if a.agent == "red_team")
s = rt.details["stats"]
c = st.columns(6)
kpi(c[0], "Invoice total", fmt_inr(m.get("invoice_total")) if m else "-")
kpi(c[1], "Recommended hold", fmt_inr(m.get("hold_amount")) if m else "-", "#B42318" if m and m.get("hold_amount") else "#1A7F37")
kpi(c[2], "Disputed incl. tax", fmt_inr(m.get("disputed_incl_tax")) if m else "-")
n_inv = len([f for f in (inv.findings if inv else []) if f.severity not in ("INFO", "LOW")])
kpi(c[3], "Commercial issues", str(n_inv), "#D9480F" if n_inv else "#1A7F37")
sc = spec.details.get("counts", {}) if spec else {}
gaps = sc.get("NON_COMPLIANT", 0) + sc.get("MISSING", 0) + sc.get("REVIEW", 0)
kpi(c[4], "Spec gaps", f"{gaps}/{sum(sc.values())}" if sc else "-", "#D9480F" if gaps else "#1A7F37")
kpi(c[5], "Citations verified", f"{s['evidence_verified']}/{s['evidence_checked']}", "#1A7F37")

for a in rep.security_alerts:
    st.markdown(f'<div class="px-alert">🛑 <b>Prompt-injection attempt blocked</b> - {a.summary}<br>'
                f'<i>"{a.evidence[0].extracted_text[:220]}"</i> ({a.evidence[0].document}, {a.evidence[0].location})</div>',
                unsafe_allow_html=True)
if m and m.get("recommendation"):
    st.markdown(f"**💰 Payment recommendation:** {m['recommendation']}")

tabs = st.tabs(["🧾 Findings & evidence", "📐 Spec compliance", "✉️ Supplier query", "🔁 Red Team & agent trail", "{ } JSON"])

# ---------------- findings ----------------
with tabs[0]:
    all_f = [f for a in rep.agents for f in a.findings] + rep.security_alerts
    if not all_f:
        st.success("No findings. All documents agree.")
    else:
        left, right = st.columns([5, 6])
        with left:
            sev_filter = st.multiselect("Severity", list(SEV_COLOR), default=["CRITICAL", "HIGH", "MEDIUM", "LOW"])
            shown = [f for f in all_f if f.severity in sev_filter]
            opts = {f"{f.id} · {f.issue_type}": f for f in shown}
            pick = st.radio("Findings", list(opts), label_visibility="collapsed") if opts else None
        with right:
            if pick:
                f = opts[pick]
                st.markdown(badge(f.severity, SEV_COLOR[f.severity]) + " " + badge(f.status, "#475467") + " " +
                            badge(f"Red Team: {f.red_team.verdict}" if f.red_team else "unverified",
                                  "#1A7F37" if f.red_team and f.red_team.verdict == "ACCEPTED" else "#B42318") +
                            f" &nbsp; confidence **{f.confidence:.2f}**", unsafe_allow_html=True)
                st.markdown(f"**{f.summary}**")
                if f.calculation:
                    ok = " ✓ recomputed by Red Team" if f.calculation.matches else ""
                    st.code(f"{f.calculation.expression} = {f.calculation.result:,.2f}{ok}", language=None)
                if f.potential_discrepancy and f.issue_type in ("DUPLICATE_INVOICE_NUMBER", "POSSIBLE_DUPLICATE"):
                    st.markdown(f"Exposure if paid twice: **{fmt_inr(f.potential_discrepancy, decimals=2)}** (full invoice)")
                elif f.potential_discrepancy and f.issue_type == "PO_RATE_ABOVE_QUOTE":
                    st.markdown(f"Procurement variance vs quote: **{fmt_inr(f.potential_discrepancy, decimals=2)}** (pre-tax)")
                elif f.potential_discrepancy:
                    st.markdown(f"Potential discrepancy: **{fmt_inr(f.potential_discrepancy, decimals=2)}** (pre-tax)")
                st.markdown(f"➡️ **Next step:** {f.recommended_action}  \n"
                            f"Human review required: **{'yes' if f.human_review_required else 'no'}**")
                st.markdown("**Evidence**")
                for e in f.evidence:
                    tick = "✅" if e.verified else ("❔" if e.verified is None else "⚠️")
                    tags = (" · read by AI" if e.read_by == "ai" else "") + (" · confirmed by OCR" if e.verified_by == "ocr" else "")
                    st.caption(f"{tick} {e.document} · {e.location}{tags}")
                    path = paths.get(e.document)
                    if path and path.endswith(".pdf") and e.page:
                        boxes = (tuple(e.bbox),) if e.bbox else tuple()
                        st.image(render_region(path, e.page, boxes), use_container_width=True)
                    else:
                        st.code(e.extracted_text, language=None)

# ---------------- spec ----------------
with tabs[1]:
    if spec and spec.details.get("parameters"):
        dm = spec.details.get("datasheet_model")
        if dm:
            st.markdown(f"Datasheet model **{dm['model']}** matches PO line: _{dm['po_line']}_ ✓")
        cols = st.columns(4)
        for col, k in zip(cols, ["COMPLIANT", "NON_COMPLIANT", "MISSING", "REVIEW"]):
            kpi(col, k.replace("_", " ").title(), str(sc.get(k, 0)), SPEC_COLOR[k])
        st.write("")
        rows = ["| Parameter | Requirement | Supplier value | Status | Why |", "|---|---|---|---|---|"]
        for p in spec.details["parameters"]:
            rows.append(f"| {p['parameter']} | {p['requirement_text']} | {p.get('supplier_value_text') or '—'} | "
                        f"{badge(p['status'], SPEC_COLOR[p['status']])} | {p.get('comparison') or p['reason']} |")
        st.markdown("\n".join(rows), unsafe_allow_html=True)
    else:
        st.info("SpecCheck not run or no parameters found.")

# ---------------- supplier query ----------------
with tabs[2]:
    if rep.supplier_query_draft:
        st.caption("Draft only. ProcureX never sends messages; edit and send it yourself.")
        st.text_area("Draft", rep.supplier_query_draft, height=420)
    else:
        st.success("Nothing to query with the supplier.")
    if m and m.get("dispute_lines"):
        st.markdown("**Disputed amounts (pre-tax)**")
        for d in m["dispute_lines"]:
            st.markdown(f"- {d['finding']} · {d['issue']}: {fmt_inr(d['amount_pre_tax'])}")

# ---------------- red team & log ----------------
with tabs[3]:
    cc = st.columns(4)
    kpi(cc[0], "Citations re-read", f"{s['evidence_verified']}/{s['evidence_checked']}", "#1A7F37")
    kpi(cc[1], "Calculations reproduced", f"{s['calculations_matched']}/{s['calculations_recomputed']}", "#1A7F37")
    kpi(cc[2], "Accepted", str(s["accepted"]), "#1A7F37")
    kpi(cc[3], "Challenged", str(s["challenged"]), "#B42318" if s["challenged"] else "#1A7F37")
    st.write("")
    if rep.rejected_ai_proposals:
        with st.expander(f"🚫 {len(rep.rejected_ai_proposals)} AI proposal(s) rejected as unsupported"):
            for f in rep.rejected_ai_proposals:
                st.markdown(f"- **{f.issue_type}**: {f.summary}  \n  _{'; '.join(f.red_team.notes[:2])}_")
    st.markdown("**Agent trail**")
    st.dataframe([{"time (UTC)": e.ts[11:23], "agent": e.actor, "action": e.action, "detail": e.detail,
                   "ms": e.duration_ms} for e in rep.action_log], use_container_width=True, hide_index=True)
    st.markdown("**Limitations**")
    for x in rep.limitations:
        st.markdown(f"- {x}")

with tabs[4]:
    js = rep.model_dump_json(indent=2)
    d1, d2 = st.columns(2)
    d1.download_button("⬇ Download JSON", js, file_name=f"{rep.case_id}_procurex.json", mime="application/json")
    d2.download_button("⬇ Download report (Markdown)", to_markdown(rep), file_name=f"{rep.case_id}_procurex.md")
    st.json(json.loads(js), expanded=1)
