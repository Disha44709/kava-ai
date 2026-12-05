"""AI reader: turns an LLM's reading of a PDF into the same structures the
rules produce (header fields, line-item tables, totals, parameter tables,
terms), so every downstream agent works unchanged.

Every value the AI returns is located on its page (text layer, or OCR for
scans). Values that cannot be found are kept but marked, and any finding that
relies on them is challenged by the Red Team.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from . import llm
from .extract import KV, Cell, Document, ExtractedTable, line_items, locate, ocr_page_text, summary_values
from .normalize import clean, norm_id, parse_number

COMMERCIAL = {"quotation", "purchase_order", "delivery_note", "invoice"}
TECHNICAL = {"spec", "datasheet"}
ALLOWED_TYPES = COMMERCIAL | TECHNICAL


def needs_ai(doc: Document) -> Optional[str]:
    """Why the rules reading is not good enough for this document (None = rules are fine)."""
    if doc.kind != "pdf":
        return None
    if doc.scanned:
        return "scanned page (no text layer)"
    if doc.doc_type == "unknown":
        return "document type not recognised"
    if doc.doc_type in COMMERCIAL and not line_items(doc):
        return "no line-item table recognised"
    if doc.doc_type == "invoice" and "grand_total" not in summary_values(doc):
        return "invoice totals not recognised"
    if doc.doc_type in TECHNICAL:
        from .speccheck_agent import _rows
        if not _rows(doc, "requirement" if doc.doc_type == "spec" else "value"):
            return "no parameter table recognised"
    return None


def _s(v) -> str:
    return "" if v is None else clean(str(v))


def ai_read(doc: Document, replace: bool) -> dict:
    """Read `doc` with the LLM. replace=True (AI-first) swaps the rules reading for the AI one;
    replace=False (hybrid) adds the AI reading where the rules found nothing."""
    summary = {"document": doc.name, "ok": False, "values": 0, "located": 0, "located_by_ocr": 0, "not_found": 0,
               "unconfirmed": [], "uncheckable": 0}
    data = llm.extract_document(doc.name, Path(doc.path).read_bytes(), doc.doc_type)
    if not data:
        summary["error"] = "AI reading failed or no AI provider configured"
        return summary
    doc.ai_raw = data
    if doc.doc_type == "unknown" and data.get("doc_type") in ALLOWED_TYPES:
        doc.doc_type = data["doc_type"]

    def place(text: str, page, what: str = "value") -> Cell:
        pg = int(page) if str(page or "").isdigit() else None
        summary["values"] += 1
        found, bbox, method = locate(doc, pg, text)
        if found:
            summary["located"] += 1
            if method == "ocr":
                summary["located_by_ocr"] += 1
        elif doc.scanned and ocr_page_text(doc, pg or 1) is None:
            summary["uncheckable"] += 1
        else:
            summary["not_found"] += 1
            summary["unconfirmed"].append({"what": what, "value": clean(text), "page": pg})
        doc.ai_texts.add(clean(text))
        return Cell(text=clean(text), page=pg, bbox=bbox, source="ai")

    kv: list[KV] = []
    for f in data["fields"]:
        label, value = _s(f.get("label")), _s(f.get("value"))
        if not label or not value:
            continue
        quote = _s(f.get("quote")) or f"{label}: {value}"
        c = place(quote, f.get("page"), f"field '{label}'")
        kv.append(KV(label=label, value=value, page=c.page or 1, line=c.text, source="ai"))

    tables: list[ExtractedTable] = []
    items = [i for i in data["line_items"] if isinstance(i, dict) and _s(i.get("qty"))]
    if items:
        qty_head = "Qty Delivered" if doc.doc_type == "delivery_note" else "Qty"
        header = ["Sl", "Item Code", "Description", "Unit", qty_head, "Rate", "Amount"]
        rows = []
        for n, it in enumerate(items, 1):
            pg = it.get("page")
            label = _s(it.get("code")) or _s(it.get("description"))[:40]
            rows.append([Cell(text=str(n), page=None, source="ai")] +
                        [place(_s(it.get(k)), pg, f"{k} of line '{label}'") if _s(it.get(k)) else Cell(text="", source="ai")
                         for k in ("code", "description", "unit", "qty", "rate", "amount")])
        tables.append(ExtractedTable(page=rows[0][4].page, index=900, header=header, rows=rows))
    tots = [t for t in data["totals"] if isinstance(t, dict) and _s(t.get("value"))]
    if tots:
        rows = []
        for t in tots:
            kind = _s(t.get("kind"))
            rate = _s(t.get("rate_percent"))
            label = {"subtotal": "Sub-total", "grand_total": "Grand total"}.get(kind, f"Tax @ {rate}%" if rate else "Tax")
            rows.append([Cell(text=label, source="ai"), place(_s(t.get("value")), t.get("page"), label.lower())])
        tables.append(ExtractedTable(page=rows[0][1].page, index=901, header=["Summary", "Amount"], rows=rows))
    params = [p for p in data["parameters"] if isinstance(p, dict) and _s(p.get("name")) and _s(p.get("value"))]
    if params and doc.doc_type in TECHNICAL:
        header = ["Parameter", "Requirement" if doc.doc_type == "spec" else "Value"]
        rows = [[place(_s(p["name"]), p.get("page"), "parameter name"), place(_s(p["value"]), p.get("page"), f"value of '{_s(p['name'])}'")]
                for p in params]
        tables.append(ExtractedTable(page=rows[0][0].page, index=902, header=header, rows=rows))
    terms = [(int(t["page"]) if str(t.get("page", "")).isdigit() else 1, _s(t.get("text")))
             for t in data["terms"] if isinstance(t, dict) and _s(t.get("text"))]
    for pg, txt in terms:
        place(txt, pg, "term")

    had_rules = bool(doc.tables or doc.kv)
    if replace:
        doc.tables, doc.kv = tables, kv
        doc.blocks = [(p, t) for p, t in doc.blocks] + terms
        doc.extraction = "ai"
    else:
        if not line_items(doc) or doc.scanned:
            doc.tables = [t for t in doc.tables] + tables
        known = {k.label.lower() for k in doc.kv}
        doc.kv += [k for k in kv if k.label.lower() not in known]
        doc.blocks += terms
        doc.extraction = "rules+ai" if had_rules else "ai"
    summary["ok"] = True
    summary["doc_type"] = doc.doc_type
    summary["scanned"] = doc.scanned
    return summary


def cross_check(rules_items, doc: Document) -> list[dict]:
    """Compare the rules reading and the AI reading of the same line items (AI-first mode)."""
    ai_items = {norm_id(i.code): i for i in line_items(doc) if i.code}
    out = []
    for r in rules_items:
        a = ai_items.get(norm_id(r.code)) if r.code else None
        if a is None:
            continue
        for field in ("qty", "rate", "amount"):
            rv, av = getattr(r, field), getattr(a, field)
            if rv is not None and av is not None and parse_number(rv) != parse_number(av):
                out.append({"document": doc.name, "item": r.code, "field": field, "rules": str(rv), "ai": str(av),
                            "rules_cell": r.ev(field)})
    return out
