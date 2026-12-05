"""SIMULATED AI provider, for tests and offline plumbing checks only.

It does not call any model. For "read" it returns what a perfect reader would
return, derived from the text PDF (for a scan, from the original text PDF it
was made from, registered with `register_scan`). Options let a test make it
misread a value or invent an issue, to prove the safeguards catch it.
Numbers measured with this provider say nothing about a real model.
"""
from __future__ import annotations

import hashlib
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.extract import line_items, load_document, summary_values  # noqa: E402
from backend.normalize import clean  # noqa: E402

TERM_WORDS = ("freight", "payment", "warranty", "delivery:", "validity", "gst", "exclusion", "inclusive", "price")


class SimulatedProvider:
    name = "simulated"
    model = "perfect-reader (no real model)"

    def __init__(self, misread: dict | None = None, review: list | None = None):
        self._scans: dict[str, Path] = {}
        self.misread = misread or {}  # {"1,080": "1,200"}: return a wrong value
        self.review = review if review is not None else []
        self.calls = 0

    def register_scan(self, scan_pdf: Path, original_text_pdf: Path) -> None:
        self._scans[hashlib.sha256(Path(scan_pdf).read_bytes()).hexdigest()] = Path(original_text_pdf)

    def generate_json(self, prompt, files=None):
        self.calls += 1
        usage = {"prompt_tokens": len(prompt) // 4 + (2000 if files else 0), "output_tokens": 500}
        if files:
            return self._read(files[0][0], prompt), usage
        if "ADDITIONAL issues" in prompt:
            return {"findings": self.review}, usage
        return {"index": -1, "confidence": 0}, usage

    def _read(self, pdf: bytes, prompt: str) -> dict:
        src = self._scans.get(hashlib.sha256(pdf).hexdigest())
        if src is None:
            tmp = Path(tempfile.mkdtemp()) / "doc.pdf"
            tmp.write_bytes(pdf)
            src = tmp
        m = re.search(r"Read the attached document \(\"([^\"]+)\"\)", prompt)
        d = load_document(src, display_name=m.group(1) if m else src.name)
        mis = lambda v: self.misread.get(v, v)  # noqa: E731
        out = {"doc_type": d.doc_type, "fields": [], "line_items": [], "totals": [], "parameters": [], "terms": []}
        for kv in d.kv:
            out["fields"].append({"label": kv.label, "value": kv.value, "page": kv.page, "quote": kv.line})
        for it in line_items(d):
            g = lambda k: it.cells[k].text if k in it.cells else None  # noqa: E731
            out["line_items"].append({"page": it.table.page, "code": g("code"), "description": g("description"),
                                      "unit": g("unit"), "qty": mis(g("qty")), "rate": g("rate"), "amount": g("amount")})
        for k, (val, ev) in summary_values(d).items():
            if k in ("subtotal", "tax", "grand_total"):
                rate = summary_values(d).get("tax_rate", (None,))[0] if k == "tax" else None
                out["totals"].append({"kind": k, "value": ev.extracted_text.split()[-1], "page": ev.page,
                                      "rate_percent": str(rate) if rate is not None else None})
        from backend.speccheck_agent import _rows
        for r in _rows(d, "requirement") or _rows(d, "value"):
            out["parameters"].append({"page": r.table.page, "name": r.name, "value": r.text})
        for page, blk in d.blocks:
            for sent in re.split(r"(?<=[.;])\s+", blk):
                if any(w in sent.lower() for w in TERM_WORDS) and len(sent) > 20:
                    out["terms"].append({"page": page, "text": clean(sent)})
        return out
