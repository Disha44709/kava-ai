"""Document ingestion with provenance.

PDFs: page text, key-value header fields and tables (with cell bounding boxes).
Excel/CSV: rows with sheet name and row number.
Every extracted value keeps where it came from so findings can cite it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import pandas as pd
import pymupdf

from .normalize import clean, map_columns, parse_number, COLUMN_SYNONYMS
from .schemas import Evidence

MAX_FILE_MB = 25
ALLOWED = {".pdf", ".xlsx", ".xls", ".csv"}


@dataclass
class Cell:
    text: str
    page: Optional[int] = None
    bbox: Optional[list[float]] = None
    sheet: Optional[str] = None
    row: Optional[int] = None


@dataclass
class ExtractedTable:
    page: Optional[int]
    index: int
    header: list[str]
    rows: list[list[Cell]]
    sheet: Optional[str] = None


@dataclass
class KV:
    label: str
    value: str
    page: int
    line: str


@dataclass
class Document:
    name: str
    path: str
    doc_type: str
    kind: str  # pdf | sheet
    pages: list[str] = field(default_factory=list)
    tables: list[ExtractedTable] = field(default_factory=list)
    kv: list[KV] = field(default_factory=list)
    frames: dict[str, pd.DataFrame] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    blocks: list[tuple[int, str]] = field(default_factory=list)  # (page, paragraph text) for PDFs

    # ---- helpers -------------------------------------------------------
    def evidence(self, text: str, page: Optional[int] = None, bbox=None, location: str | None = None,
                 sheet: str | None = None, row: int | None = None) -> Evidence:
        if location is None:
            if sheet is not None:
                location = f"sheet '{sheet}', row {row}"
            else:
                location = f"page {page}" if page else "document"
        return Evidence(document=self.name, location=location, extracted_text=clean(text), page=page,
                        bbox=bbox, sheet=sheet, row=row)

    def cell_evidence(self, cell: Cell, table: ExtractedTable, row_idx: int, col_name: str) -> Evidence:
        if cell.sheet is not None:
            return self.evidence(cell.text, sheet=cell.sheet, row=cell.row)
        loc = f"page {cell.page}, table {table.index + 1}, row {row_idx + 1}, column '{col_name}'"
        return self.evidence(cell.text, page=cell.page, bbox=cell.bbox, location=loc)

    def get_field(self, *labels: str) -> Optional[KV]:
        """Find a header field such as 'Invoice No' using label synonyms (case-insensitive prefix match)."""
        for want in labels:
            w = want.lower()
            for kv in self.kv:
                lab = kv.label.lower()
                if lab == w or lab.startswith(w):
                    return kv
        return None

    def full_text(self) -> str:
        return "\n".join(self.pages)

    def find_sentences(self, keyword: str) -> list[tuple[int, str]]:
        """Return (page, sentence) pairs mentioning keyword."""
        out = []
        chunks = self.blocks or [(i, clean(l)) for i, txt in enumerate(self.pages, 1) for l in txt.splitlines()]
        for page, blk in chunks:
            for sent in re.split(r"(?<=[.;])\s+(?=[A-Z0-9a-z(])", blk):
                if keyword.lower() in sent.lower():
                    out.append((page, sent.strip()))
        return out


DOC_TYPE_RULES = [
    ("invoice_register", ["invoice register", "ap register"], ["register"]),
    ("delivery_history", ["promised date", "actual date"], ["history"]),
    ("invoice", ["tax invoice", "invoice no", "invoice number"], ["invoice"]),
    ("delivery_note", ["delivery note", "delivery challan", "goods receipt", "grn"], ["delivery", "challan", "grn"]),
    ("purchase_order", ["purchase order", "po number", "order no"], ["purchase_order", "po"]),
    ("quotation", ["quotation", "price offer", "proposal", "offer ref"], ["quot", "offer"]),
    ("datasheet", ["datasheet", "data sheet", "technical data"], ["datasheet", "data_sheet"]),
    ("spec", ["technical specification", "specification", "requirements"], ["spec"]),
]


def classify(name: str, text: str) -> str:
    low = text.lower()[:3000]
    fname = name.lower()
    # filename hints are strong for spreadsheets
    for dtype, _, fhints in DOC_TYPE_RULES:
        if any(h in fname for h in fhints) and dtype in ("invoice_register", "delivery_history"):
            return dtype
    # title words near the top of the document: the earliest keyword wins (titles come first)
    head = low[:800]
    best: tuple[int, str] | None = None
    for dtype, words, _ in DOC_TYPE_RULES:
        for w in words:
            i = head.find(w)
            if i >= 0 and (best is None or i < best[0]):
                best = (i, dtype)
    if best:
        return best[1]
    for dtype, _, fhints in DOC_TYPE_RULES:
        if any(h in fname for h in fhints):
            return dtype
    return "unknown"


_KV_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9 .()/&'-]{1,40}?)\s*:\s*(.+?)\s*$")


def _load_pdf(path: Path, name: str) -> Document:
    doc = Document(name=name, path=str(path), doc_type="unknown", kind="pdf")
    with pymupdf.open(path) as pdf:
        t_index = 0
        for pno, page in enumerate(pdf, 1):
            text = page.get_text("text")
            doc.pages.append(text)
            for blk in page.get_text("blocks"):
                if clean(blk[4]):
                    doc.blocks.append((pno, clean(blk[4])))
            for line in text.splitlines():
                m = _KV_RE.match(line)
                if m and not re.match(r"^\d", m.group(1)):
                    doc.kv.append(KV(label=clean(m.group(1)), value=clean(m.group(2)), page=pno, line=clean(line)))
            try:
                found = page.find_tables()
            except Exception as exc:  # pragma: no cover - defensive
                doc.warnings.append(f"table detection failed on page {pno}: {exc}")
                continue
            for t in found.tables:
                data = t.extract()
                if not data or len(data) < 2:
                    continue
                header = [clean(c) for c in data[0]]
                rows: list[list[Cell]] = []
                for r_i, row in enumerate(data[1:], 1):
                    cells = []
                    try:
                        cell_boxes = t.rows[r_i].cells
                    except Exception:
                        cell_boxes = [None] * len(row)
                    for c_i, val in enumerate(row):
                        bb = cell_boxes[c_i] if c_i < len(cell_boxes) else None
                        cells.append(Cell(text=clean(val), page=pno, bbox=list(bb) if bb else None))
                    rows.append(cells)
                doc.tables.append(ExtractedTable(page=pno, index=t_index, header=header, rows=rows))
                t_index += 1
        if not any(p.strip() for p in doc.pages):
            doc.warnings.append("No text layer found (scanned or image-only PDF). ProcureX does not guess text: "
                                "run OCR first or provide a text PDF.")
    return doc


def _load_sheet(path: Path, name: str) -> Document:
    doc = Document(name=name, path=str(path), doc_type="unknown", kind="sheet")
    if path.suffix.lower() == ".csv":
        frames = {"csv": pd.read_csv(path, dtype=str)}
    else:
        frames = pd.read_excel(path, sheet_name=None, dtype=str)
    for sheet, df in frames.items():
        df = df.fillna("")
        doc.frames[sheet] = df
        header = [clean(str(c)) for c in df.columns]
        rows = []
        for i, (_, r) in enumerate(df.iterrows()):
            excel_row = i + 2  # header is row 1
            rows.append([Cell(text=clean(str(v)), sheet=sheet, row=excel_row) for v in r.tolist()])
        doc.tables.append(ExtractedTable(page=None, index=len(doc.tables), header=header, rows=rows, sheet=sheet))
        doc.pages.append(" ".join(header) + "\n" + df.to_string(index=False))
    return doc


def load_document(path: str | Path, doc_type: str | None = None, display_name: str | None = None) -> Document:
    path = Path(path)
    name = display_name or path.name
    if path.suffix.lower() not in ALLOWED:
        raise ValueError(f"{name}: unsupported file type {path.suffix}. Allowed: {sorted(ALLOWED)}")
    size_mb = path.stat().st_size / 1e6
    if size_mb > MAX_FILE_MB:
        raise ValueError(f"{name}: file is {size_mb:.1f} MB, limit is {MAX_FILE_MB} MB")
    try:
        doc = _load_pdf(path, name) if path.suffix.lower() == ".pdf" else _load_sheet(path, name)
    except Exception as exc:
        raise ValueError(f"{name}: could not be read ({exc.__class__.__name__}: {exc})") from exc
    doc.doc_type = doc_type or classify(name, doc.full_text())
    return doc


# ---- line items ------------------------------------------------------------
@dataclass
class LineItem:
    doc: Document
    table: ExtractedTable
    row_idx: int
    cells: dict[str, Cell]
    code: str
    description: str
    unit: str
    qty: Optional[object]
    rate: Optional[object]
    amount: Optional[object]

    def ev(self, col: str) -> Evidence:
        c = self.cells.get(col)
        if c is None:
            return self.doc.evidence(self.description or self.code, page=self.table.page)
        return self.doc.cell_evidence(c, self.table, self.row_idx, col)

    @property
    def label(self) -> str:
        return self.code or self.description[:60]


def line_items(doc: Document) -> list[LineItem]:
    items: list[LineItem] = []
    for t in doc.tables:
        cmap = map_columns(t.header, COLUMN_SYNONYMS)
        names = set(cmap.values())
        if "qty" not in names or not ({"code", "description"} & names):
            continue
        for r_i, row in enumerate(t.rows):
            cells = {cmap[i]: c for i, c in enumerate(row) if i in cmap}
            code = cells.get("code").text if "code" in cells else ""
            desc = cells.get("description").text if "description" in cells else ""
            qty = parse_number(cells["qty"].text) if "qty" in cells else None
            if qty is None or (not code and not desc):
                continue
            items.append(LineItem(doc=doc, table=t, row_idx=r_i, cells=cells, code=code.strip(), description=desc,
                                  unit=cells.get("unit").text if "unit" in cells else "",
                                  qty=qty,
                                  rate=parse_number(cells["rate"].text) if "rate" in cells else None,
                                  amount=parse_number(cells["amount"].text) if "amount" in cells else None))
    return items


def summary_values(doc: Document) -> dict[str, tuple[object, Evidence]]:
    """Find sub-total / tax / grand total rows in two-column summary tables or in text lines."""
    out: dict[str, tuple[object, Evidence]] = {}
    patterns = {
        "subtotal": r"^(sub[- ]?total|taxable value|net value|total before tax)",
        "tax": r"^(gst|igst|cgst|sgst|vat|tax)\b",
        "grand_total": r"^(grand total|invoice total|total amount payable|amount payable|total invoice value)",
    }
    for t in doc.tables:
        for r_i, row in enumerate(t.rows):
            if len(row) < 2:
                continue
            label = row[0].text.lower()
            for key, pat in patterns.items():
                if key not in out and re.match(pat, label):
                    val = parse_number(row[-1].text)
                    if val is not None:
                        out[key] = (val, doc.cell_evidence(row[-1], t, r_i, row[0].text))
                        rate = re.search(r"(\d+(?:\.\d+)?)\s*%", row[0].text)
                        if key == "tax" and rate:
                            out["tax_rate"] = (parse_number(rate.group(1)), doc.cell_evidence(row[0], t, r_i, "label"))
    # Fallback: label and amount as consecutive text lines (tables that the detector missed)
    for pno, text in enumerate(doc.pages, 1):
        lines = [clean(l) for l in text.splitlines() if clean(l)]
        for i, line in enumerate(lines):
            low = line.lower()
            for key, pat in patterns.items():
                if key in out or not re.match(pat, low):
                    continue
                inline = re.sub(r"^[^\d]*", "", re.sub(r"\d+(?:\.\d+)?\s*%", "", line)).strip()
                val_txt = inline if inline and parse_number(inline) is not None else (lines[i + 1] if i + 1 < len(lines) else "")
                if not re.fullmatch(r"[\d,]+(\.\d+)?", val_txt.replace("INR", "").strip()):
                    continue
                val = parse_number(val_txt)
                ev = doc.evidence(f"{line} {val_txt}" if val_txt != inline else line, page=pno,
                                  location=f"page {pno}, invoice summary '{line}'")
                out[key] = (val, ev)
                rate = re.search(r"(\d+(?:\.\d+)?)\s*%", line)
                if key == "tax" and rate:
                    out["tax_rate"] = (parse_number(rate.group(1)), doc.evidence(line, page=pno))
    return out
