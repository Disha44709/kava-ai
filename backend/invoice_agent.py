"""Agent 1 - Invoice Investigator.

Three-way match (PO <-> delivery note <-> invoice) plus the quotation:
quantities, rates, line arithmetic, totals and tax, extra charges against the
agreed terms, PO references and duplicate invoices. All money arithmetic is
done with Decimal in Python, never by a language model.
"""
from __future__ import annotations

import re
import time
from decimal import Decimal
from typing import Optional

from rapidfuzz import fuzz

from . import llm
from .extract import Document, LineItem, line_items, summary_values
from .normalize import charge_keyword, clean, norm_id, parse_number
from .schemas import AgentResult, Calculation, Evidence, Finding

AGENT = "invoice_investigator"
EXTRACTION_CONF = 0.97
TOL = Decimal("1.00")  # currency tolerance for rounding


def _f(x: Optional[Decimal]) -> Optional[float]:
    return None if x is None else float(round(Decimal(x), 2))


def _n(x: Decimal) -> str:
    """Plain number for expressions: 1450.00 -> 1450, 98.85 -> 98.85"""
    x = Decimal(x).normalize()
    return format(x, "f")


def _status(conf: float) -> str:
    return "VERIFIED" if conf >= 0.9 else ("POSSIBLE" if conf >= 0.75 else "REVIEW")


class _Builder:
    def __init__(self) -> None:
        self.findings: list[Finding] = []

    def add(self, issue_type: str, summary: str, severity: str, evidence: list[Evidence], conf: float,
            action: str, values: dict | None = None, expr: str | None = None, amount: Optional[Decimal] = None,
            dispute: bool = False, human: bool = True) -> Finding:
        calc = None
        if expr is not None and amount is not None:
            calc = Calculation(expression=expr, result=_f(amount))
        vals = dict(values or {})
        vals["counts_toward_invoice_dispute"] = dispute
        f = Finding(id=f"INV-{len(self.findings) + 1:02d}", agent=AGENT, issue_type=issue_type, summary=summary,
                    severity=severity, status=_status(conf), values=vals, evidence=evidence, calculation=calc,
                    potential_discrepancy=_f(amount) if amount is not None else None,
                    currency="INR" if amount is not None else None, confidence=min(conf, 0.99),
                    evidence_complete=all(e.extracted_text for e in evidence) and len(evidence) > 0,
                    human_review_required=human, recommended_action=action)
        self.findings.append(f)
        return f


def match_line(item: LineItem, candidates: list[LineItem]) -> tuple[Optional[LineItem], float, str]:
    """Exact item code first, then normalised description similarity. Never silently forces a weak match."""
    if item.code:
        for c in candidates:
            if c.code and norm_id(c.code) == norm_id(item.code):
                return c, 0.99, "item code"
    best, best_score = None, 0.0
    for c in candidates:
        s = fuzz.token_set_ratio(clean(item.description).lower(), clean(c.description).lower())
        if s > best_score:
            best, best_score = c, s
    if best is not None and best_score >= 90:
        return best, round(best_score / 100 * 0.93, 3), f"description similarity {best_score:.0f}%"
    if best is not None and best_score >= 70:
        return best, round(best_score / 100 * 0.7, 3), f"weak description similarity {best_score:.0f}% (needs review)"
    if llm.available() and candidates:
        idx, conf, why = llm.match_line(item.description, [c.description for c in candidates])
        if idx is not None:
            return candidates[idx], min(conf, 0.8), f"LLM-assisted match: {why}"
    return None, 0.0, "no match"


def _kv_ev(doc: Document, kv) -> Evidence:
    return doc.evidence(kv.line, page=kv.page, location=f"page {kv.page}, header field '{kv.label}'")


def _term_policy(docs: list[Document], keyword: str):
    """Look for the commercial term that governs a charge (e.g. freight) in PO first, then quotation."""
    for d in docs:
        if d is None:
            continue
        for page, sent in d.find_sentences(keyword):
            low = sent.lower()
            ev = d.evidence(sent, page=page, location=f"page {page}, terms")
            cap = re.search(r"not exceed(?:ing)?\s*(?:inr|rs\.?|₹)?\s*([\d,]+(?:\.\d+)?)", low)
            if re.search(r"\binclu(sive|ded|ding)\b", low):
                return "included", None, ev, d
            if cap:
                return "capped", parse_number(cap.group(1)), ev, d
            if re.search(r"at actuals|extra|charged|chargeable|to (your|buyer'?s) account", low):
                return "chargeable", None, ev, d
    return "not_mentioned", None, None, None


def investigate(quotation: Optional[Document], purchase_order: Optional[Document],
                delivery_note: Optional[Document], invoice: Optional[Document],
                invoice_register: Optional[Document] = None) -> AgentResult:
    t0 = time.perf_counter()
    b = _Builder()
    details: dict = {"line_matches": []}

    if invoice is None or purchase_order is None:
        missing = [n for n, d in (("invoice", invoice), ("purchase order", purchase_order)) if d is None]
        b.add("MISSING_DOCUMENT", f"Cannot run a three-way match: missing {', '.join(missing)}.", "HIGH", [],
              1.0, f"Upload the {', '.join(missing)}.")
        return AgentResult(agent=AGENT, status="REQUIRES_REVIEW", findings=b.findings, details=details,
                           runtime_ms=(time.perf_counter() - t0) * 1000)
    if delivery_note is None:
        b.add("MISSING_DOCUMENT", "No delivery note / goods receipt supplied, so billed quantities cannot be checked "
              "against what was received.", "MEDIUM", [], 1.0, "Upload the delivery note or GRN.")

    # ---- PO reference consistency --------------------------------------------
    po_kv = purchase_order.get_field("po number", "po no", "order no", "purchase order no", "po ref")
    po_no = po_kv.value if po_kv else None
    details["po_number"] = po_no
    for d, labels in ((invoice, ("po reference", "po ref", "po no", "po number", "buyer order no", "order no", "purchase order")),
                      (delivery_note, ("po reference", "po ref", "against po", "po no", "order no", "purchase order"))):
        if d is None or not po_no or (d.scanned and not d.kv):
            continue
        kv = d.get_field(*labels)
        if kv is None:
            b.add("PO_REFERENCE_MISSING", f"{d.name} does not quote a PO number.", "MEDIUM", [], 0.9,
                  "Ask the supplier to reissue with the PO reference.")
        elif norm_id(kv.value) != norm_id(po_no):
            b.add("PO_REFERENCE_MISMATCH", f"{d.name} quotes PO '{kv.value}' but the purchase order is '{po_no}'.",
                  "HIGH", [_kv_ev(d, kv), _kv_ev(purchase_order, po_kv)], 0.95,
                  "Confirm which order this document belongs to before processing.")

    inv_items = line_items(invoice)
    po_items = line_items(purchase_order)
    dn_items = line_items(delivery_note) if delivery_note else []
    q_items = line_items(quotation) if quotation else []
    details["counts"] = {"invoice_lines": len(inv_items), "po_lines": len(po_items),
                         "delivery_lines": len(dn_items), "quotation_lines": len(q_items)}
    if not inv_items:
        b.add("EXTRACTION_FAILED", f"No line-item table could be read from {invoice.name}.", "HIGH", [], 1.0,
              "Check the file, or enable the AI reader (GEMINI_API_KEY) for scans and unusual layouts.")
    if not po_items:
        b.add("PO_UNREADABLE", f"No line items could be read from {purchase_order.name}, so invoice lines cannot be "
              "matched to the order. No line was flagged as 'not on PO' because of this.", "HIGH", [], 1.0,
              "Provide a readable PO, or enable the AI reader for scans and unusual layouts.")
        inv_items = []
    if delivery_note is not None and not dn_items:
        why = "it is a scanned image with no text layer" if delivery_note.scanned else "no line-item table was recognised"
        b.add("DELIVERY_NOTE_UNREADABLE", f"{delivery_note.name} could not be read ({why}), so delivered quantities "
              "were NOT checked. Lines are not flagged as undelivered because of this.", "MEDIUM", [], 1.0,
              "Check delivered quantities by hand, or enable the AI reader (GEMINI_API_KEY) to read scans.")
        delivery_note = None

    # ---- line-by-line three-way match ----------------------------------------------
    for it in inv_items:
        po_l, po_conf, po_how = match_line(it, po_items)
        kw = charge_keyword(it.description)
        if (not it.code and kw) or (po_l is None and kw):
            _charge(b, it, kw, purchase_order, quotation)
            continue
        if po_l is None:
            amt = it.amount or ((it.qty or 0) * (it.rate or 0))
            b.add("LINE_NOT_ON_PO", f"Invoice line '{it.label}' has no matching line on the purchase order.", "HIGH",
                  [it.ev("description"), it.ev("amount")], 0.85,
                  "Hold this line; ask the supplier which PO authorises it.", {"invoice_line": it.label},
                  expr=_n(amt), amount=Decimal(amt), dispute=True)
            continue
        dn_l, dn_conf, dn_how = match_line(it, dn_items) if dn_items else (None, 1.0, "n/a")
        q_l, q_conf, q_how = match_line(it, q_items) if q_items else (None, 1.0, "n/a")
        conf = min(EXTRACTION_CONF, po_conf, dn_conf if dn_l else 1.0)
        details["line_matches"].append({"invoice_line": it.label, "po": po_how, "delivery_note": dn_how,
                                        "quotation": q_how, "confidence": round(conf, 3)})
        if conf < 0.75:
            b.add("WEAK_LINE_MATCH", f"Invoice line '{it.label}' only weakly matches PO line '{po_l.label}' ({po_how}).",
                  "MEDIUM", [it.ev("description"), po_l.ev("description")], conf,
                  "Confirm manually that these lines refer to the same item before relying on the checks below.")

        inv_q, inv_r, inv_a = it.qty, it.rate, it.amount
        po_q, po_r = po_l.qty, po_l.rate
        dn_q = dn_l.qty if dn_l else None
        agreed = po_r if po_r is not None else (q_l.rate if q_l else None)
        if delivery_note is not None and dn_l is None:
            b.add("NOT_ON_DELIVERY_NOTE", f"'{it.label}' is invoiced but does not appear on the delivery note.", "HIGH",
                  [it.ev("qty")], conf * 0.9, "Confirm receipt with site stores before paying this line.",
                  expr=f"{_n(inv_q)} * {_n(inv_r)}" if inv_r is not None else None,
                  amount=inv_q * inv_r if inv_r is not None else None, dispute=inv_r is not None)
            continue

        accepted = min(x for x in (inv_q, po_q, dn_q) if x is not None)
        # Quantity
        if dn_q is not None and inv_q > dn_q:
            amt = (inv_q - accepted) * inv_r if inv_r is not None else None
            beyond_po = f" It also exceeds the ordered {_n(po_q)}." if po_q is not None and inv_q > po_q else ""
            b.add("QTY_BILLED_ABOVE_DELIVERED",
                  f"'{it.label}': invoiced {_n(inv_q)} {it.unit} but the delivery note records {_n(dn_q)}.{beyond_po}",
                  "HIGH", [it.ev("qty"), dn_l.ev("qty"), po_l.ev("qty"), it.ev("rate")], conf,
                  "Hold the difference. Check whether a separate delivery exists; if not, request a credit note.",
                  {"ordered": _f(po_q), "delivered": _f(dn_q), "invoiced": _f(inv_q), "unit_rate": _f(inv_r)},
                  expr=f"({_n(inv_q)} - {_n(accepted)}) * {_n(inv_r)}" if amt is not None else None, amount=amt,
                  dispute=True)
        elif po_q is not None and inv_q > po_q:
            amt = (inv_q - accepted) * inv_r if inv_r is not None else None
            b.add("QTY_BILLED_ABOVE_ORDERED",
                  f"'{it.label}': invoiced {_n(inv_q)} {it.unit} against {_n(po_q)} ordered"
                  + (f" ({_n(dn_q)} delivered)." if dn_q is not None else "."),
                  "HIGH", [it.ev("qty"), po_l.ev("qty")] + ([dn_l.ev("qty")] if dn_l else []) + [it.ev("rate")], conf,
                  "Pay only the ordered quantity unless a PO amendment is approved for the extra units.",
                  {"ordered": _f(po_q), "delivered": _f(dn_q), "invoiced": _f(inv_q), "unit_rate": _f(inv_r)},
                  expr=f"({_n(inv_q)} - {_n(accepted)}) * {_n(inv_r)}" if amt is not None else None, amount=amt,
                  dispute=True)
        if dn_q is not None and po_q is not None and dn_q > po_q:
            b.add("OVER_DELIVERY", f"'{it.label}': {_n(dn_q)} delivered against {_n(po_q)} ordered.", "MEDIUM",
                  [dn_l.ev("qty"), po_l.ev("qty")], conf,
                  "Decide: return the excess or raise a PO amendment. Do not pay for it until one is approved.",
                  {"ordered": _f(po_q), "delivered": _f(dn_q)})
        elif dn_q is not None and po_q is not None and dn_q < po_q and inv_q <= dn_q:
            b.add("SHORT_DELIVERY_PENDING", f"'{it.label}': {_n(dn_q)} of {_n(po_q)} delivered; the balance is still due.",
                  "LOW", [dn_l.ev("qty"), po_l.ev("qty")], conf, "Track the balance quantity with the supplier.",
                  {"ordered": _f(po_q), "delivered": _f(dn_q)}, human=False)

        # Rate
        if inv_r is not None and agreed is not None and abs(inv_r - agreed) > Decimal("0.005"):
            diff = (inv_r - agreed) * accepted
            src = "PO" if po_r is not None else "quotation"
            ev = [it.ev("rate"), po_l.ev("rate")] + ([q_l.ev("rate")] if q_l and q_l.rate is not None else [])
            if diff > 0:
                b.add("RATE_ABOVE_AGREED", f"'{it.label}': billed at {_n(inv_r)} per {it.unit or 'unit'} but the agreed "
                      f"{src} rate is {_n(agreed)}.", "HIGH", ev, conf,
                      "Request a revised invoice at the agreed rate, or written approval of a rate revision.",
                      {"invoice_rate": _f(inv_r), "agreed_rate": _f(agreed), "accepted_qty": _f(accepted)},
                      expr=f"({_n(inv_r)} - {_n(agreed)}) * {_n(accepted)}", amount=diff, dispute=True)
            else:
                b.add("RATE_BELOW_AGREED", f"'{it.label}': billed below the agreed rate ({_n(inv_r)} vs {_n(agreed)}).",
                      "INFO", ev, conf, "No action needed; confirm it is not a different item.",
                      {"invoice_rate": _f(inv_r), "agreed_rate": _f(agreed)}, human=False)

        # PO vs quotation (procurement leakage, not an invoice error)
        if q_l is not None and q_l.rate is not None and po_r is not None and po_r - q_l.rate > Decimal("0.005"):
            diff = (po_r - q_l.rate) * po_q
            b.add("PO_RATE_ABOVE_QUOTE", f"'{it.label}': PO rate {_n(po_r)} is higher than the quoted {_n(q_l.rate)}.",
                  "MEDIUM", [po_l.ev("rate"), q_l.ev("rate")], min(conf, q_conf),
                  "Check whether a revised quotation was approved. If not, raise a PO amendment back to the quoted rate.",
                  {"po_rate": _f(po_r), "quote_rate": _f(q_l.rate), "po_qty": _f(po_q)},
                  expr=f"({_n(po_r)} - {_n(q_l.rate)}) * {_n(po_q)}", amount=diff, dispute=False)

        # Line arithmetic
        if inv_a is not None and inv_r is not None and abs(inv_q * inv_r - inv_a) > TOL:
            diff = inv_a - inv_q * inv_r
            b.add("LINE_ARITHMETIC_ERROR", f"'{it.label}': line amount {_n(inv_a)} does not equal "
                  f"{_n(inv_q)} x {_n(inv_r)} = {_n(inv_q * inv_r)}.", "HIGH",
                  [it.ev("amount"), it.ev("qty"), it.ev("rate")], EXTRACTION_CONF,
                  "Ask the supplier to correct the line total.",
                  {"printed_amount": _f(inv_a), "computed_amount": _f(inv_q * inv_r)},
                  expr=f"{_n(inv_a)} - ({_n(inv_q)} * {_n(inv_r)})", amount=diff, dispute=diff > 0)

    # ---- totals and tax ----------------------------------------------------------------
    sv = summary_values(invoice)
    printed_lines = sum((i.amount for i in inv_items if i.amount is not None), Decimal(0))
    details["invoice_totals"] = {k: _f(v[0]) for k, v in sv.items()}
    if "subtotal" in sv and inv_items:
        sub, sub_ev = sv["subtotal"]
        if abs(sub - printed_lines) > TOL:
            b.add("SUBTOTAL_MISMATCH", f"Invoice sub-total {_n(sub)} does not equal the sum of its lines {_n(printed_lines)}.",
                  "HIGH", [sub_ev], EXTRACTION_CONF, "Ask the supplier to correct the invoice totals.",
                  expr=f"{_n(sub)} - {_n(printed_lines)}", amount=sub - printed_lines, dispute=sub > printed_lines)
        if "tax" in sv and "tax_rate" in sv:
            tax, tax_ev = sv["tax"]
            rate = sv["tax_rate"][0]
            expected = (sub * rate / 100).quantize(Decimal("0.01"))
            if abs(tax - expected) > TOL:
                b.add("TAX_ARITHMETIC_ERROR", f"Tax {_n(tax)} does not equal {_n(rate)}% of {_n(sub)} = {_n(expected)}.",
                      "HIGH", [tax_ev, sub_ev], EXTRACTION_CONF, "Ask the supplier to correct the tax amount.",
                      expr=f"{_n(tax)} - ({_n(sub)} * {_n(rate)} / 100)", amount=tax - expected, dispute=tax > expected)
            details["tax_rate_percent"] = _f(rate)
            if "grand_total" in sv:
                gt, gt_ev = sv["grand_total"]
                if abs(gt - (sub + tax)) > TOL:
                    b.add("GRAND_TOTAL_MISMATCH", f"Grand total {_n(gt)} does not equal sub-total + tax = {_n(sub + tax)}.",
                          "HIGH", [gt_ev, sub_ev, tax_ev], EXTRACTION_CONF, "Ask the supplier to correct the invoice.",
                          expr=f"{_n(gt)} - ({_n(sub)} + {_n(tax)})", amount=gt - (sub + tax), dispute=gt > sub + tax)

    # ---- duplicates --------------------------------------------------------------------
    inv_kv = invoice.get_field("invoice no", "invoice number", "bill no", "invoice #")
    details["invoice_number"] = inv_kv.value if inv_kv else None
    if invoice_register is not None:
        _duplicates(b, invoice, inv_kv, po_no, sv.get("grand_total", (None, None))[0], invoice_register)

    real = [f for f in b.findings if f.severity not in ("INFO", "LOW")]
    status = "CLEAR" if not real else ("REQUIRES_REVIEW" if any(f.status == "REVIEW" for f in real) else "ISSUES_FOUND")
    return AgentResult(agent=AGENT, status=status, findings=b.findings, details=details,
                       model=llm.model_label(), runtime_ms=round((time.perf_counter() - t0) * 1000, 1))


def _charge(b: _Builder, it: LineItem, kw: str, po: Document, quote: Optional[Document]) -> None:
    amt = it.amount if it.amount is not None else (it.qty or 0) * (it.rate or 0)
    policy, cap, term_ev, term_doc = _term_policy([po, quote], kw)
    ev = [it.ev("description"), it.ev("amount")]
    if policy == "included":
        b.add("CHARGE_CONTRADICTS_TERMS", f"Invoice adds '{it.description}' ({_n(amt)}) but {term_doc.name} says "
              f"{kw} is included in the price.", "HIGH", ev + [term_ev], 0.92,
              "Reject this charge and request a revised invoice.", {"charge": it.description, "term": term_ev.extracted_text},
              expr=_n(amt), amount=amt, dispute=True)
    elif policy == "capped" and cap is not None:
        if amt > cap:
            b.add("CHARGE_ABOVE_CAP", f"'{it.description}' of {_n(amt)} exceeds the agreed cap of {_n(cap)}.", "HIGH",
                  ev + [term_ev], 0.9, "Pay up to the cap only, against proof.", {"cap": _f(cap)},
                  expr=f"{_n(amt)} - {_n(cap)}", amount=amt - cap, dispute=True)
        else:
            b.add("CHARGE_WITHIN_TERMS", f"'{it.description}' of {_n(amt)} is within the agreed cap of {_n(cap)}.",
                  "LOW", ev + [term_ev], 0.9, "Release only against proof of the actual cost (e.g. transporter bill).",
                  {"cap": _f(cap)})
    elif policy == "chargeable":
        b.add("CHARGE_PER_TERMS", f"'{it.description}' ({_n(amt)}) is chargeable under the agreed terms.", "LOW",
              ev + [term_ev], 0.85, "Verify against proof of actual cost.")
    else:
        b.add("UNAGREED_CHARGE", f"Invoice adds '{it.description}' ({_n(amt)}), which is not on the PO and is not "
              "mentioned in the PO or quotation terms.", "MEDIUM", ev, 0.85,
              "Ask the supplier for the basis of this charge before paying it.", {"charge": it.description},
              expr=_n(amt), amount=amt, dispute=True)


def _col(df_cols: list[str], *words: str) -> Optional[str]:
    for w in words:
        for c in df_cols:
            if w in c.lower():
                return c
    return None


def _duplicates(b: _Builder, invoice: Document, inv_kv, po_no, grand_total, register: Document) -> None:
    for t in register.tables:
        cols = t.header
        c_no = _col(cols, "invoice no", "invoice number", "bill no", "invoice")
        c_po = _col(cols, "po")
        c_tot = _col(cols, "grand total", "total", "amount")
        c_status = _col(cols, "status")
        if c_no is None:
            continue
        i_no, i_po = cols.index(c_no), cols.index(c_po) if c_po else None
        i_tot = cols.index(c_tot) if c_tot else None
        i_st = cols.index(c_status) if c_status else None
        for r_i, row in enumerate(t.rows):
            reg_no = row[i_no].text
            row_ev = register.evidence(" | ".join(c.text for c in row), sheet=row[i_no].sheet, row=row[i_no].row)
            status = row[i_st].text if i_st is not None else "unknown"
            if inv_kv and norm_id(reg_no) and norm_id(reg_no) == norm_id(inv_kv.value):
                b.add("DUPLICATE_INVOICE_NUMBER", f"Invoice {inv_kv.value} is already in the AP register "
                      f"(status: {status}). Paying both would pay the supplier twice.", "CRITICAL",
                      [_kv_ev(invoice, inv_kv), row_ev], 0.97,
                      "Process only one copy. Link this PDF to the existing register entry instead of creating a new one.",
                      {"register_status": status},
                      expr=_n(grand_total) if grand_total is not None else None, amount=grand_total, dispute=False)
                return
            if po_no and i_po is not None and i_tot is not None and grand_total is not None:
                tot = parse_number(row[i_tot].text)
                if norm_id(row[i_po].text) == norm_id(po_no) and tot is not None and abs(tot - grand_total) <= TOL:
                    b.add("POSSIBLE_DUPLICATE", f"A register entry ({reg_no}) has the same PO and the same total as this "
                          f"invoice.", "HIGH", [_kv_ev(invoice, inv_kv) if inv_kv else row_ev, row_ev], 0.8,
                          "Confirm with the supplier that these are two genuine invoices before paying.",
                          {"register_invoice": reg_no}, expr=_n(grand_total), amount=grand_total, dispute=False)
                    return
