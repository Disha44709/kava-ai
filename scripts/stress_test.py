"""Randomised stress test: proves the agents have no built-in answers.

Generates N synthetic cases with random items, quantities, prices, column
headings, layouts and randomly planted errors (or none), runs the agents, and
scores detection against the planted ground truth: precision, recall and
exact-amount accuracy. Also generates random spec/datasheet pairs with random
compliant / non-compliant / missing / unit-converted values.

Run:  python scripts/stress_test.py --cases 100 --seed 7
"""
from __future__ import annotations

import argparse
import json
import random
import shutil
import sys
import time
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import pandas as pd  # noqa: E402
from reportlab.platypus import Paragraph  # noqa: E402

from make_sample_data import BODY, build_pdf, fmt  # noqa: E402
from backend.extract import load_document  # noqa: E402
from backend.invoice_agent import investigate  # noqa: E402
from backend.speccheck_agent import check  # noqa: E402

POOL = [("Cast resin transformer 1600 kVA", "Nos", 900000, 2500000), ("LV switchboard 3200 A", "Nos", 1500000, 5000000),
        ("XLPE armoured cable 3.5C x 240 sq mm", "m", 800, 1800), ("Perforated cable tray 450 mm", "m", 600, 1500),
        ("Busduct 2500 A, aluminium", "m", 25000, 60000), ("Diesel generator set 1500 kVA", "Nos", 9000000, 16000000),
        ("Air-cooled chiller 500 TR", "Nos", 12000000, 22000000), ("Precision air handling unit 120 kW", "Nos", 900000, 1600000),
        ("Earthing strip GI 50 x 6 mm", "m", 300, 700), ("Fire-rated cable gland 63 mm", "Nos", 400, 1200),
        ("Rack PDU 32 A three-phase", "Nos", 40000, 90000), ("VRLA battery block 12 V 200 Ah", "Nos", 20000, 45000),
        ("MCCB 400 A 4P", "Nos", 35000, 80000), ("Chilled water pipe DN200 MS", "m", 3500, 7000)]
HDR = {"sl": ["Sl", "S.No", "#"], "code": ["Item Code", "Part No.", "SKU"], "desc": ["Description", "Item", "Particulars"],
       "unit": ["Unit", "UoM"], "qty": ["Qty", "Quantity"], "rate": ["Rate (INR)", "Unit Price", "Rate"],
       "amt": ["Amount (INR)", "Amount", "Total"]}
DN_QTY = ["Qty Delivered", "Qty Supplied", "Qty Received"]
ERRORS = ["short_billed", "rate_up", "arith", "freight_included", "duplicate", "over_po"]


def gen_invoice_case(rng: random.Random, out: Path) -> list[tuple]:
    out.mkdir(parents=True, exist_ok=True)
    n = rng.randint(3, 6)
    picks = rng.sample(POOL, n)
    items = []
    for i, (desc, unit, lo, hi) in enumerate(picks):
        code = f"{''.join(rng.choice('ABCDEFGHJKLMNPQRSTUVWXYZ') for _ in range(2))}-{rng.randint(100, 999)}{i}"
        qty = rng.randint(1, 8) if unit == "Nos" and lo > 100000 else rng.randint(20, 1500)
        rate = Decimal(rng.randrange(lo, hi, 5 if hi < 10000 else 500))
        items.append([code, desc, unit, Decimal(qty), rate])
    h = {k: rng.choice(v) for k, v in HDR.items()}
    cols = [h["sl"], h["code"], h["desc"], h["unit"], h["qty"], h["rate"], h["amt"]]
    po_no = f"PO-{rng.randint(1000, 9999)}"
    inv_no = f"INV-{rng.randint(10000, 99999)}"
    planted = rng.sample(ERRORS, rng.choice([0, 1, 1, 2, 2, 3]))
    expected = []
    dn_qty = {it[0]: it[3] for it in items}
    inv_qty = {it[0]: it[3] for it in items}
    inv_rate = {it[0]: it[4] for it in items}
    inv_amt_override = {}
    targets = rng.sample(items, min(len(items), 3))
    t = iter(targets)
    if "short_billed" in planted:
        it = next(t)
        short = max(1, int(it[3] * Decimal(rng.choice(["0.1", "0.2", "0.25"]))))
        dn_qty[it[0]] = it[3] - short
        expected.append(("QTY_BILLED_ABOVE_DELIVERED", it[0], Decimal(short) * it[4]))
    if "over_po" in planted:
        it = next(t)
        extra = max(1, int(it[3] * Decimal("0.1")))
        dn_qty[it[0]] = it[3] + extra
        inv_qty[it[0]] = it[3] + extra
        expected.append(("QTY_BILLED_ABOVE_ORDERED", it[0], Decimal(extra) * it[4]))
    if "rate_up" in planted:
        it = next(t)
        bump = (it[4] * Decimal(rng.choice(["0.03", "0.05", "0.08"]))).quantize(Decimal(1))
        inv_rate[it[0]] = it[4] + bump
        accepted = min(inv_qty[it[0]], it[3], dn_qty[it[0]])
        expected.append(("RATE_ABOVE_AGREED", it[0], bump * accepted))
    if "arith" in planted:
        it = rng.choice(items)
        true_amt = inv_qty[it[0]] * inv_rate[it[0]]
        err = Decimal(rng.choice([1000, 10000, 5000, 100]))
        inv_amt_override[it[0]] = true_amt + err
        expected.append(("LINE_ARITHMETIC_ERROR", it[0], err))
    freight = None
    if "freight_included" in planted:
        freight = Decimal(rng.choice([25000, 48000, 85000, 120000]))
        expected.append(("CHARGE_CONTRADICTS_TERMS", "", freight))

    def rows(qty_map, rate_map=None, amt_map=None, with_rate=True, qty_header=None):
        hdr = cols if with_rate else [cols[0], cols[1], cols[2], cols[3], qty_header or cols[4]]
        r = [hdr]
        for i, (code, desc, unit, q, p) in enumerate(items, 1):
            qq = qty_map[code]
            pp = (rate_map or {}).get(code, p)
            row = [str(i), code, Paragraph(desc, BODY), unit, fmt(float(qq), 0)]
            if with_rate:
                row += [fmt(float(pp)), fmt(float((amt_map or {}).get(code, qq * pp)))]
            r.append(row)
        return r

    po_qty = {it[0]: it[3] for it in items}
    terms = "Prices are inclusive of freight and insurance up to site." if freight else "GST extra as applicable."
    build_pdf(out / "quotation.pdf", "Quotation", "Synthetic Supplier Co.", [("Quotation No", f"Q-{rng.randint(100, 999)}")],
              [("t", rows(po_qty)), ("p", terms)])
    build_pdf(out / "po.pdf", "Purchase Order", "Synthetic Buyer", [("PO Number", po_no), ("Delivery Date", "2026-11-20")],
              [("t", rows(po_qty)), ("p", terms)])
    build_pdf(out / "dn.pdf", "Delivery Note", "Synthetic Supplier Co.", [("Delivery Note No", "DN-1"), ("PO Reference", po_no)],
              [("t", rows(dn_qty, with_rate=False, qty_header=rng.choice(DN_QTY)))])
    inv_rows = rows(inv_qty, inv_rate, inv_amt_override)
    sub = sum(inv_amt_override.get(c, inv_qty[c] * inv_rate[c]) for c, *_ in items)
    if freight:
        inv_rows.append([str(len(items) + 1), "", Paragraph("Freight charges", BODY), "Lot", "1", fmt(float(freight)), fmt(float(freight))])
        sub += freight
    tax = (sub * Decimal("0.18")).quantize(Decimal("0.01"))
    build_pdf(out / "invoice.pdf", "Tax Invoice", "Synthetic Supplier Co.",
              [("Invoice No", inv_no), ("PO Reference", po_no)],
              [("t", inv_rows), ("t", [["Summary", "INR"], ["Sub-total", fmt(float(sub))], ["GST @ 18%", fmt(float(tax))],
                                       ["Grand total", fmt(float(sub + tax))]])])
    reg = [{"Invoice No": f"INV-{rng.randint(10000, 99999)}", "PO Reference": "PO-0001", "Grand Total (INR)": 1000.0}]
    if "duplicate" in planted:
        reg.append({"Invoice No": inv_no, "PO Reference": po_no, "Grand Total (INR)": float(sub + tax)})
        expected.append(("DUPLICATE_INVOICE_NUMBER", "", sub + tax))
    pd.DataFrame(reg).to_excel(out / "register.xlsx", index=False)
    return expected


SPEC_POOL = [  # name, datasheet name, unit, base value, requirement op
    ("Rated power", "Rated power", "kVA", 2000, ">="), ("Frequency", "Frequency", "Hz", 50, "="),
    ("Efficiency at full load", "Efficiency (full load)", "%", 98.5, ">="), ("Noise level at 1 m", "Sound pressure at 1 m", "dB(A)", 70, "<="),
    ("Overall height", "Height", "m", 2.4, "<="), ("Rated current", "Rated current", "A", 4000, ">="),
    ("Short-circuit rating", "Short-circuit withstand", "kA", 50, ">="), ("Weight", "Shipping weight", "kg", 5000, "<="),
    ("Partial discharge", "Partial discharge", "pC", 10, "<="), ("Rated voltage", "Rated voltage", "kV", 11, "=")]


def gen_spec_case(rng: random.Random, out: Path) -> dict[str, str]:
    out.mkdir(parents=True, exist_ok=True)
    params = rng.sample(SPEC_POOL, rng.randint(5, 9))
    req_rows, ds_rows, expected = [], [], {}
    for i, (name, dsname, unit, val, op) in enumerate(params, 1):
        req_txt = f"{'>= ' if op == '>=' else '<= ' if op == '<=' else ''}{val} {unit}"
        req_rows.append([str(i), name, req_txt])
        kind = rng.choice(["ok", "ok", "fail", "missing", "convert"])
        if kind == "missing":
            expected[name] = "MISSING"
            continue
        if kind == "fail" and op != "=":
            v = val * (0.9 if op == ">=" else 1.1)
            expected[name] = "NON_COMPLIANT"
        elif kind == "fail":
            v = val * 1.2
            expected[name] = "NON_COMPLIANT"
        else:
            v = val if op == "=" else val * (1.02 if op == ">=" else 0.97)
            expected[name] = "COMPLIANT"
        vtxt = f"{round(v, 3):g} {unit}"
        if kind == "convert" and unit in ("m", "kg", "kA", "kV"):
            conv = {"m": ("mm", 1000), "kg": ("t", 0.001), "kA": ("A", 1000), "kV": ("V", 1000)}[unit]
            vtxt = f"{round(v * conv[1], 3):g} {conv[0]}"
        ds_rows.append([dsname, vtxt])
    rng.shuffle(ds_rows)
    from reportlab.lib.units import mm
    build_pdf(out / "spec.pdf", "Technical Specification", "Synthetic Buyer", [("Rev", "A")],
              [("t", [["Ref", "Parameter", "Requirement"]] + req_rows, [14 * mm, 70 * mm, 80 * mm])])
    build_pdf(out / "datasheet.pdf", "Product Datasheet", "Synthetic Supplier", [("Model", "SYN-1")],
              [("t", [["Parameter", "Value"]] + ds_rows, [80 * mm, 84 * mm])])
    return expected


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", type=int, default=100)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    rng = random.Random(a.seed)
    work = ROOT / "outputs" / "stress"
    shutil.rmtree(work, ignore_errors=True)
    tp = fp = fn = amount_ok = 0
    clean_cases = clean_false_alarms = 0
    times = []
    misses, false_alarms = [], []
    for k in range(a.cases):
        d = work / f"inv_{k:03d}"
        expected = gen_invoice_case(rng, d)
        t0 = time.perf_counter()
        res = investigate(load_document(d / "quotation.pdf", "quotation"), load_document(d / "po.pdf", "purchase_order"),
                          load_document(d / "dn.pdf", "delivery_note"), load_document(d / "invoice.pdf", "invoice"),
                          load_document(d / "register.xlsx", "invoice_register"))
        times.append((time.perf_counter() - t0) * 1000)
        got = [f for f in res.findings if f.severity not in ("INFO", "LOW") and f.issue_type != "OVER_DELIVERY"]
        if not expected:
            clean_cases += 1
            clean_false_alarms += bool(got)
        used = set()
        for typ, code, amt in expected:
            hit = next((i for i, f in enumerate(got) if i not in used and f.issue_type == typ and
                        (not code or code in f.summary)), None)
            if hit is None:
                fn += 1
                misses.append((d.name, typ, code))
            else:
                used.add(hit)
                tp += 1
                if got[hit].potential_discrepancy is not None and abs(Decimal(str(got[hit].potential_discrepancy)) - amt) <= Decimal("0.01"):
                    amount_ok += 1
        for i, f in enumerate(got):
            if i not in used:
                fp += 1
                false_alarms.append((d.name, f.issue_type, f.summary[:90]))
    spec_total = spec_ok = 0
    spec_conf = {}
    for k in range(a.cases):
        d = work / f"spec_{k:03d}"
        exp = gen_spec_case(rng, d)
        res = check(load_document(d / "spec.pdf", "spec"), load_document(d / "datasheet.pdf", "datasheet"))
        got = {p["parameter"]: p["status"] for p in res.details["parameters"]}
        for name, st in exp.items():
            spec_total += 1
            g = got.get(name)
            spec_ok += g == st
            spec_conf[(st, g)] = spec_conf.get((st, g), 0) + 1
    out = {
        "cases": a.cases, "seed": a.seed,
        "invoice_agent": {"planted_issues": tp + fn, "detected": tp, "missed": fn, "false_alarms": fp,
                          "precision": round(tp / (tp + fp), 4) if tp + fp else 1.0,
                          "recall": round(tp / (tp + fn), 4) if tp + fn else 1.0,
                          "exact_amount_on_detected": round(amount_ok / tp, 4) if tp else None,
                          "clean_cases": clean_cases, "clean_cases_with_false_alarm": clean_false_alarms,
                          "median_ms_per_case": round(sorted(times)[len(times) // 2], 1)},
        "speccheck_agent": {"parameters": spec_total, "correct_status": spec_ok,
                            "accuracy": round(spec_ok / spec_total, 4),
                            "confusion": {f"{k[0]}->{k[1]}": v for k, v in sorted(spec_conf.items(), key=str)}},
        "examples_missed": misses[:10], "examples_false_alarms": false_alarms[:10],
    }
    (ROOT / "outputs").mkdir(exist_ok=True)
    (ROOT / "outputs" / "stress_test_results.json").write_text(json.dumps(out, indent=2))
    print(json.dumps(out, indent=2))
    if not a.keep:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
