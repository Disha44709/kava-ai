"""Agent 2 - SpecCheck.

Compares every requirement in the project specification with the supplier's
datasheet and labels it COMPLIANT, NON_COMPLIANT, MISSING or REVIEW.

Rules that keep it honest:
  * absence of evidence is never compliance (-> MISSING)
  * values are only compared after an explicit, tested unit conversion;
    incompatible units -> REVIEW
  * a value that complies only with an optional variant ("IP31 on request")
    -> REVIEW, because the order must include that option
  * a value given for several conditions ("8 min at 100% load; 18 min at 50%")
    is compared at the condition the requirement names
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from rapidfuzz import fuzz

from . import llm
from .extract import Cell, Document, ExtractedTable, line_items
from .normalize import SPEC_COLUMN_SYNONYMS, clean, map_columns, norm_id, norm_param
from .schemas import AgentResult, Evidence, Finding, SpecParameterResult

AGENT = "speccheck"

# unit -> (dimension, factor to base unit)
UNITS: dict[str, tuple[str, Decimal]] = {
    "mm": ("length", Decimal("0.001")), "cm": ("length", Decimal("0.01")), "m": ("length", Decimal(1)),
    "km": ("length", Decimal(1000)), "in": ("length", Decimal("0.0254")),
    "va": ("apparent_power", Decimal(1)), "kva": ("apparent_power", Decimal(1000)), "mva": ("apparent_power", Decimal(10) ** 6),
    "w": ("active_power", Decimal(1)), "kw": ("active_power", Decimal(1000)), "mw": ("active_power", Decimal(10) ** 6),
    "v": ("voltage", Decimal(1)), "kv": ("voltage", Decimal(1000)),
    "a": ("current", Decimal(1)), "ka": ("current", Decimal(1000)),
    "hz": ("frequency", Decimal(1)), "khz": ("frequency", Decimal(1000)),
    "%": ("percent", Decimal(1)),
    "k": ("temperature_difference", Decimal(1)),
    "degc": ("temperature", Decimal(1)),
    "s": ("time", Decimal(1)), "sec": ("time", Decimal(1)), "min": ("time", Decimal(60)),
    "h": ("time", Decimal(3600)), "hr": ("time", Decimal(3600)),
    "dba": ("sound", Decimal(1)), "db": ("sound", Decimal(1)),
    "pc": ("charge", Decimal(1)), "nc": ("charge", Decimal(1000)),
    "kg": ("mass", Decimal(1)), "t": ("mass", Decimal(1000)),
    "pa": ("pressure", Decimal(1)), "kpa": ("pressure", Decimal(1000)), "mpa": ("pressure", Decimal(10) ** 6),
    "bar": ("pressure", Decimal(100000)),
}
_UNIT_ALTS = sorted(UNITS.keys(), key=len, reverse=True)
_QTY_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*(" + "|".join(re.escape(u) for u in _UNIT_ALTS) + r")?(?![a-z0-9])")
INSULATION_ORDER = ["Y", "A", "E", "B", "F", "H", "N", "R"]


def _prep(text: str) -> str:
    s = clean(text).lower()
    s = (s.replace("≥", ">=").replace("≤", "<=").replace("±", "+/-").replace("°c", " degc").replace("º c", " degc")
         .replace("deg c", "degc").replace("db(a)", "dba").replace("db (a)", "dba"))
    s = re.sub(r"\bnot less than\b|\bat least\b", ">=", s)
    s = re.sub(r"\bnot more than\b|\bnot exceeding\b|\bup to\b", "<=", s)
    return s


@dataclass
class Q:
    value: Decimal
    unit: Optional[str]

    @property
    def dim(self) -> Optional[str]:
        return UNITS[self.unit][0] if self.unit else None

    def base(self) -> Decimal:
        return self.value * (UNITS[self.unit][1] if self.unit else 1)

    def show(self) -> str:
        u = {"degc": "°C", "dba": "dB(A)", "kva": "kVA", "kv": "kV", "kw": "kW", "hz": "Hz", "pc": "pC", "k": "K",
             "va": "VA", "v": "V", "a": "A", "ka": "kA"}.get(self.unit or "", self.unit or "")
        return f"{format(self.value.normalize(), 'f')} {u}".strip()


def _quantities(s: str) -> list[Q]:
    out = []
    for m in _QTY_RE.finditer(s):
        out.append(Q(Decimal(m.group(1)), m.group(2)))
    return out


@dataclass
class Requirement:
    kind: str  # numeric | range | ip | class | set | enum | unknown
    op: Optional[str] = None
    q: Optional[Q] = None
    lo: Optional[Q] = None
    hi: Optional[Q] = None
    tokens: Optional[list[str]] = None
    note: str = ""


def parse_requirement(text: str, parameter: str = "") -> Requirement:
    s = _prep(text)
    ip = re.search(r"\bip\s?(\d)(\d|x)\b", s)
    if ip:
        return Requirement(kind="ip", tokens=[ip.group(1), ip.group(2)],
                           op="<=" if re.search(r"max", s) else ">=",
                           note="IP rating: each digit must be at least the required digit")
    cls = re.search(r"class\s+([yaebfhnr])\b", s)
    if cls and ("insulation" in parameter.lower() or "insulation" in s):
        return Requirement(kind="class", tokens=[cls.group(1).upper()], op=">=",
                           note="Insulation classes ordered Y<A<E<B<F<H<N<R")
    tol = re.search(r"(-?\d+(?:\.\d+)?)\s*(%|[a-z]+)?\s*\+/-\s*(\d+(?:\.\d+)?)\s*(%|[a-z]+)?", s)
    if tol:
        centre = Decimal(tol.group(1))
        unit = tol.group(2) if tol.group(2) in UNITS else None
        t = Decimal(tol.group(3))
        relative = tol.group(4) == "%"
        delta = centre * t / 100 if relative else t
        note = "tolerance read as relative (±{}% of {})".format(t, centre) if relative else "absolute tolerance"
        return Requirement(kind="range", lo=Q(centre - delta, unit), hi=Q(centre + delta, unit), note=note)
    rng = re.search(r"(-?\d+(?:\.\d+)?)\s*([a-z%]+)?\s*(?:to|-|–)\s*(-?\d+(?:\.\d+)?)\s*([a-z%]+)?", s)
    if rng and not re.match(r"^\s*(>=|<=|<|>)", s):
        u2 = rng.group(4) if rng.group(4) in UNITS else None
        u1 = rng.group(2) if rng.group(2) in UNITS else u2
        return Requirement(kind="range", lo=Q(Decimal(rng.group(1)), u1), hi=Q(Decimal(rng.group(3)), u2 or u1))
    qs = _quantities(s)
    op = None
    m = re.match(r"^\s*(>=|<=|<|>|=)", s)
    if m:
        op = m.group(1)
    elif re.search(r"\b(minimum|min\.?|or (more|higher|better|above))\b", s):
        op = ">="
    elif re.search(r"\b(maximum|max\.?|or (less|lower|below))\b", s):
        op = "<="
    if qs and (op or re.fullmatch(r"\s*-?\d+(\.\d+)?\s*[a-z%]*\s*", s)):
        return Requirement(kind="numeric", op=op or "=", q=qs[0])
    toks = [t.strip().upper() for t in re.split(r"[,/;]| and ", clean(text)) if t.strip()]
    if len(toks) > 1 and all(re.fullmatch(r"[A-Z0-9.+-]{1,8}", t) for t in toks):
        return Requirement(kind="set", tokens=toks, note="all listed classes must be stated")
    if re.fullmatch(r"[A-Za-z0-9.+/-]{1,15}", clean(text)):
        return Requirement(kind="enum", tokens=[clean(text).upper()])
    return Requirement(kind="unknown")


def _split_options(text: str) -> tuple[str, list[str]]:
    """'IP21 standard, IP31 on request' -> ('IP21 standard', ['IP31']); 'AN (AF optional)' -> ('AN', ['AF'])"""
    options = []
    s = text
    for m in re.finditer(r"\(([^)]*?)\s*\b(optional|on request|option)\b\s*\)", s, flags=re.I):
        options.append(m.group(1).strip())
    s = re.sub(r"\(([^)]*?)\s*\b(optional|on request|option)\b\s*\)", "", s, flags=re.I)
    parts = [p.strip() for p in s.split(",")]
    base_parts = []
    for p in parts:
        if re.search(r"\b(optional|on request|as option)\b", p, flags=re.I):
            options.append(re.sub(r"\b(optional|on request|as option)\b", "", p, flags=re.I).strip())
        else:
            base_parts.append(p)
    return ", ".join(base_parts).strip(), [o for o in options if o]


def _pick_condition(value: str, context: str) -> tuple[Optional[str], str]:
    parts = [p.strip() for p in re.split(r";", value) if p.strip()]
    if len(parts) <= 1:
        return value, ""
    ctx = context.lower()
    wanted = None
    if re.search(r"full load|100\s*%", ctx):
        wanted = r"full load|100\s*%"
    else:
        m = re.search(r"(\d+)\s*%\s*load", ctx)
        if m:
            wanted = rf"{m.group(1)}\s*%"
    if wanted:
        hits = [p for p in parts if re.search(wanted, p.lower())]
        if len(hits) == 1:
            return hits[0], f"used the value stated for the required condition ('{hits[0]}')"
    return None, "datasheet gives several values for different conditions and none matches the requirement's condition"


def _cmp(op: str, a: Decimal, b: Decimal) -> bool:
    eps = Decimal("1e-9") * max(abs(b), 1)
    return {">=": a >= b - eps, "<=": a <= b + eps, ">": a > b, "<": a < b, "=": abs(a - b) <= eps}[op]


def evaluate(req: Requirement, value_text: str, context: str) -> tuple[str, str, Optional[str], float]:
    """Return (status, reason, comparison, confidence) for one value string (no options)."""
    s = _prep(value_text)
    if req.kind == "ip":
        m = re.search(r"\bip\s?(\d)(\d|x)\b", s)
        if not m:
            return "REVIEW", "no IP rating found in the supplier value", None, 0.6
        ok = all(r == "x" or (v != "x" and _cmp(req.op, Decimal(v), Decimal(r)))
                 for v, r in zip([m.group(1), m.group(2)], req.tokens))
        cmpx = f"IP{m.group(1)}{m.group(2)} vs required IP{''.join(req.tokens)} ({req.op})"
        return ("COMPLIANT" if ok else "NON_COMPLIANT"), req.note, cmpx, 0.93
    if req.kind == "class":
        m = re.search(r"(?:class\s*)?\b([yaebfhnr])\b", s)
        if not m:
            return "REVIEW", "no insulation class found in the supplier value", None, 0.6
        got, want = m.group(1).upper(), req.tokens[0]
        ok = INSULATION_ORDER.index(got) >= INSULATION_ORDER.index(want)
        return ("COMPLIANT" if ok else "NON_COMPLIANT"), req.note, f"class {got} vs minimum class {want}", 0.93
    if req.kind == "set":
        got = {t.strip().upper() for t in re.split(r"[,/;]| and ", clean(value_text)) if t.strip()}
        missing = [t for t in req.tokens if t not in got]
        if not missing:
            return "COMPLIANT", "all required classes stated", f"{sorted(got)} ⊇ {req.tokens}", 0.93
        return "MISSING", f"datasheet does not state: {', '.join(missing)}", f"{sorted(got)} vs required {req.tokens}", 0.9
    if req.kind == "enum":
        got = re.split(r"[\s(,]", clean(value_text).upper())[0]
        ok = norm_id(got) == norm_id(req.tokens[0])
        return ("COMPLIANT" if ok else "NON_COMPLIANT"), "exact value required", f"{got} vs {req.tokens[0]}", 0.9
    if req.kind in ("numeric", "range"):
        chosen, cnote = _pick_condition(value_text, context)
        if chosen is None:
            return "REVIEW", cnote, None, 0.6
        sv = _prep(chosen)
        target_dim = (req.q or req.lo).dim
        bound = re.match(r"^\s*(<=|>=|<|>)", sv)
        vrange = re.search(r"(-?\d+(?:\.\d+)?)\s*([a-z%]+)?\s*(?:to|-|–)\s*(-?\d+(?:\.\d+)?)\s*([a-z%]+)?", sv)
        qs = [q for q in _quantities(sv) if q.dim == target_dim] or (
            [q for q in _quantities(sv) if q.unit is None] if target_dim is None else [])
        if not qs:
            dims = {q.dim for q in _quantities(sv)}
            return "REVIEW", f"supplier value has no {target_dim or 'numeric'} quantity to compare" + (
                f" (found {', '.join(sorted(d or 'unitless' for d in dims))})" if dims else ""), None, 0.6
        conv = ""
        if req.kind == "range":
            if vrange:
                u2 = vrange.group(4) if vrange.group(4) in UNITS else None
                u1 = vrange.group(2) if vrange.group(2) in UNITS else u2
                lo_v, hi_v = Q(Decimal(vrange.group(1)), u1), Q(Decimal(vrange.group(3)), u2 or u1)
                if lo_v.dim != target_dim or hi_v.dim != target_dim:
                    return "REVIEW", "supplier range is in different units from the requirement", None, 0.6
                ok = lo_v.base() <= req.lo.base() and hi_v.base() >= req.hi.base()
                return ("COMPLIANT" if ok else "NON_COMPLIANT"), "supplier range must cover the required range" + (
                    "; " + cnote if cnote else ""), f"{lo_v.show()} to {hi_v.show()} covers {req.lo.show()} to {req.hi.show()}: {ok}", 0.9
            v = qs[0]
            ok = req.lo.base() <= v.base() <= req.hi.base()
            return ("COMPLIANT" if ok else "NON_COMPLIANT"), (req.note or "value must lie within the range") + (
                "; " + cnote if cnote else ""), f"{req.lo.show()} <= {v.show()} <= {req.hi.show()}: {ok}", 0.93
        v = qs[0]
        if v.unit != req.q.unit and v.unit and req.q.unit:
            conv = f" (converted {v.show()} = {format((v.base() / UNITS[req.q.unit][1]).normalize(), 'f')} {req.q.unit})"
        if bound:
            vop = bound.group(1)
            upper = vop in ("<", "<=")
            if req.op in ("<=", "<") and upper and v.base() <= req.q.base():
                return "COMPLIANT", "supplier states an upper bound within the limit", f"{vop} {v.show()} vs {req.op} {req.q.show()}", 0.88
            if req.op in (">=", ">") and not upper and v.base() >= req.q.base():
                return "COMPLIANT", "supplier states a lower bound meeting the minimum", f"{vop} {v.show()} vs {req.op} {req.q.show()}", 0.88
            return "REVIEW", "supplier gives only a bound that does not settle the requirement", f"{vop} {v.show()} vs {req.op} {req.q.show()}", 0.6
        ok = _cmp(req.op, v.base(), req.q.base())
        comparison = f"{v.show()}{conv} {req.op} {req.q.show()}: {ok}"
        return ("COMPLIANT" if ok else "NON_COMPLIANT"), ("unit conversion applied" if conv else "same units") + (
            "; " + cnote if cnote else ""), comparison, 0.95 if not cnote else 0.88
    return "REVIEW", "requirement could not be interpreted automatically", None, 0.5


@dataclass
class Row:
    name: str
    text: str
    name_cell: Cell
    text_cell: Cell
    table: ExtractedTable
    row_idx: int


def _rows(doc: Document, value_key: str) -> list[Row]:
    out = []
    for t in doc.tables:
        cmap = map_columns(t.header, SPEC_COLUMN_SYNONYMS)
        inv = {v: k for k, v in cmap.items()}
        if "parameter" not in inv or value_key not in inv:
            # two-column tables without a recognised header: treat as name | value
            if len(t.header) == 2 and value_key == "value":
                inv = {"parameter": 0, "value": 1}
            else:
                continue
        for r_i, row in enumerate(t.rows):
            if max(inv["parameter"], inv[value_key]) >= len(row):
                continue
            n, v = row[inv["parameter"]], row[inv[value_key]]
            if n.text and v.text:
                out.append(Row(n.text, v.text, n, v, t, r_i))
    return out


def _match(reqs: list[Row], vals: list[Row]) -> dict[int, tuple[int, float, str]]:
    pairs = []
    for i, r in enumerate(reqs):
        a = norm_param(r.name)
        for j, v in enumerate(vals):
            b = norm_param(v.name)
            score = fuzz.token_set_ratio(a, b)
            if min(len(a.split()), len(b.split())) == 1 and len(a.split()) != len(b.split()):
                score *= 0.85
            pairs.append((score, fuzz.ratio(a, b), i, j))
    pairs.sort(reverse=True)
    used_r, used_v, out = set(), set(), {}
    for score, _, i, j in pairs:
        if score < 65 or i in used_r or j in used_v:
            continue
        conf = 0.97 if score >= 90 else (0.9 if score >= 80 else 0.65)
        out[i] = (j, conf, f"name similarity {score:.0f}%")
        used_r.add(i)
        used_v.add(j)
    if llm.available():
        free = [j for j in range(len(vals)) if j not in used_v]
        for i, r in enumerate(reqs):
            if i in out or not free:
                continue
            idx, conf, why = llm.match_parameter(r.name, [vals[j].name for j in free])
            if idx is not None:
                out[i] = (free[idx], min(conf, 0.75), f"LLM-assisted match: {why}")
                free.pop(idx)
    return out


def check(spec: Optional[Document], datasheet: Optional[Document], purchase_order: Optional[Document] = None) -> AgentResult:
    t0 = time.perf_counter()
    findings: list[Finding] = []
    results: list[SpecParameterResult] = []
    if spec is None or datasheet is None:
        missing = [n for n, d in (("project specification", spec), ("supplier datasheet", datasheet)) if d is None]
        findings.append(Finding(id="SPC-01", agent=AGENT, issue_type="MISSING_DOCUMENT",
                                summary=f"SpecCheck needs the {' and the '.join(missing)}.", severity="HIGH",
                                status="REVIEW", confidence=1.0, evidence_complete=False,
                                recommended_action=f"Upload the {' and '.join(missing)}."))
        return AgentResult(agent=AGENT, status="REQUIRES_REVIEW", findings=findings,
                           runtime_ms=(time.perf_counter() - t0) * 1000)

    reqs = _rows(spec, "requirement")
    vals = _rows(datasheet, "value")
    matches = _match(reqs, vals)
    for i, r in enumerate(reqs):
        req = parse_requirement(r.text, r.name)
        req_ev = spec.cell_evidence(r.text_cell, r.table, r.row_idx, "Requirement")
        name_ev = spec.cell_evidence(r.name_cell, r.table, r.row_idx, "Parameter")
        if i not in matches:
            results.append(SpecParameterResult(parameter=r.name, requirement_text=r.text, status="MISSING",
                                               reason="parameter not stated in the supplier datasheet; absence is not compliance",
                                               confidence=0.9, evidence=[name_ev, req_ev]))
            continue
        j, mconf, mhow = matches[i]
        v = vals[j]
        val_ev = datasheet.cell_evidence(v.text_cell, v.table, v.row_idx, "Value")
        base, options = _split_options(v.text)
        context = f"{r.name} {r.text}"
        status, reason, comparison, pconf = evaluate(req, base or v.text, context)
        if options:
            opt_results = [evaluate(req, o, context) for o in options]
            if status == "COMPLIANT":
                reason += f"; optional variant(s) noted: {', '.join(options)}"
            elif any(o[0] == "COMPLIANT" for o in opt_results):
                status, pconf = "REVIEW", 0.7
                reason = (f"standard offer does not comply ({comparison}); complies only with optional variant "
                          f"'{', '.join(options)}' - confirm the PO explicitly orders it")
        if mconf < 0.75 and status != "REVIEW":
            reason = f"{reason}; parameter match is uncertain ({mhow}), check manually"
            status = "REVIEW"
        conf = round(min(mconf, pconf), 3)
        results.append(SpecParameterResult(parameter=r.name, requirement_text=r.text, supplier_parameter=v.name,
                                           supplier_value_text=v.text, status=status, reason=reason,
                                           comparison=comparison, confidence=conf, evidence=[req_ev, val_ev]))

    # Is the datasheet for the product that was ordered?
    model_note = None
    if purchase_order is not None:
        model_kv = datasheet.get_field("model", "product", "type")
        codes = {norm_id(li.code): li for li in line_items(purchase_order) if li.code}
        if model_kv:
            li = codes.get(norm_id(model_kv.value))
            ev_model = datasheet.evidence(model_kv.line, page=model_kv.page, location=f"page {model_kv.page}, header")
            if li is None:
                findings.append(Finding(
                    id="SPC-00", agent=AGENT, issue_type="DATASHEET_MODEL_NOT_ON_PO",
                    summary=f"Datasheet is for model '{model_kv.value}', which does not appear on the purchase order.",
                    severity="HIGH", status="REVIEW", evidence=[ev_model], confidence=0.85,
                    recommended_action="Get the datasheet for the model actually ordered before checking compliance."))
            else:
                model_note = {"model": model_kv.value, "po_line": li.description,
                              "evidence": [ev_model.model_dump(), li.ev("code").model_dump()]}

    sev = {"NON_COMPLIANT": "HIGH", "MISSING": "MEDIUM", "REVIEW": "MEDIUM"}
    action = {"NON_COMPLIANT": "Raise a technical query / deviation request to the supplier; do not approve the submittal as is.",
              "MISSING": "Ask the supplier for the value or a test certificate; treat as not demonstrated until then.",
              "REVIEW": "Engineer to review and decide; record the decision."}
    for k, res in enumerate(results, 1):
        if res.status == "COMPLIANT":
            continue
        findings.append(Finding(
            id=f"SPC-{len(findings) + 1:02d}", agent=AGENT, issue_type=f"SPEC_{res.status}",
            summary=f"{res.parameter}: required {res.requirement_text}; supplier "
                    + (f"states '{res.supplier_value_text}'" if res.supplier_value_text else "does not state it")
                    + f" -> {res.status}. {res.reason}.",
            severity=sev[res.status], status="VERIFIED" if res.status != "REVIEW" else "REVIEW",
            values={"parameter": res.parameter, "requirement": res.requirement_text,
                    "supplier_value": res.supplier_value_text, "comparison": res.comparison},
            evidence=res.evidence, confidence=res.confidence,
            evidence_complete=res.status != "MISSING" or len(res.evidence) > 0,
            recommended_action=action[res.status]))
    counts = {s: sum(1 for r in results if r.status == s) for s in ("COMPLIANT", "NON_COMPLIANT", "MISSING", "REVIEW")}
    if not results:
        status = "REQUIRES_REVIEW"
        findings.append(Finding(id="SPC-99", agent=AGENT, issue_type="EXTRACTION_FAILED",
                                summary="No requirement/parameter tables could be read.", severity="HIGH",
                                status="REVIEW", confidence=1.0, evidence_complete=False,
                                recommended_action="Check the spec and datasheet are text PDFs with parameter tables."))
    elif counts["NON_COMPLIANT"] or counts["MISSING"]:
        status = "ISSUES_FOUND"
    elif counts["REVIEW"]:
        status = "REQUIRES_REVIEW"
    else:
        status = "CLEAR"
    return AgentResult(agent=AGENT, status=status, findings=findings,
                       details={"parameters": [r.model_dump() for r in results], "counts": counts,
                                "datasheet_model": model_note},
                       model=llm.model_label(), runtime_ms=round((time.perf_counter() - t0) * 1000, 1))
