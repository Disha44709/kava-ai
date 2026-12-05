"""Compare reading modes (rules / hybrid / AI-first) on cases with known answers.

Reports, per mode: issues found and missed, false alarms, unsupported findings
(Red Team challenges + rejected AI proposals), review rate, payment-hold
accuracy, spec accuracy, AI calls/tokens/cost and latency.

    python scripts/eval_modes.py                         # bundled cases, modes available with your key
    python scripts/eval_modes.py --stress 30 --scan 0.4  # + 30 random cases, 40% with scanned delivery notes
    python scripts/eval_modes.py --simulate              # plumbing check with a SIMULATED perfect AI (not a model!)

Real AI numbers need GEMINI_API_KEY. Set LLM_PRICE_IN_PER_M / LLM_PRICE_OUT_PER_M to estimate cost.
"""
from __future__ import annotations

import argparse
import json
import random
import shutil
import statistics
import sys
import time
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import pymupdf  # noqa: E402

from backend import llm  # noqa: E402
from backend.orchestrator import case_files, load_case, run_case  # noqa: E402

CASES = ROOT / "data" / "cases"
NOT_FALSE_ALARM = {"DELIVERY_NOTE_UNREADABLE", "PO_UNREADABLE", "MISSING_DOCUMENT", "EXTRACTION_FAILED",
                   "SHORT_DELIVERY_PENDING", "RATE_BELOW_AGREED"}


def scan_copy(src: Path, dst: Path) -> None:
    with pymupdf.open(src) as pdf:
        out = pymupdf.open()
        for page in pdf:
            pix = page.get_pixmap(dpi=200, colorspace=pymupdf.csGRAY)
            new = out.new_page(width=page.rect.width, height=page.rect.height)
            new.insert_image(new.rect, stream=pix.tobytes("png"))
        out.save(dst)


def build_stress(n: int, scan_fraction: float, seed: int, work: Path) -> list[tuple[Path, dict, dict]]:
    from stress_test import gen_invoice_case
    rng = random.Random(seed)
    out = []
    for k in range(n):
        d = work / f"stress_{k:03d}"
        expected = gen_invoice_case(rng, d)
        scans = {}
        if rng.random() < scan_fraction:
            scan_copy(d / "dn.pdf", d / "dn_scan.pdf")
            (d / "dn.pdf").rename(work / f"orig_dn_{k:03d}.pdf")
            scans[d / "dn_scan.pdf"] = work / f"orig_dn_{k:03d}.pdf"
        exp = {"invoice": [{"issue_type": t, "amount": float(a)} for t, _, a in expected], "spec": {},
               "allowed_extra": ["OVER_DELIVERY"], "hold_amount": None}
        out.append((d, exp, scans))
    return out


def score(rep, exp: dict) -> dict:
    inv = [f for a in rep.agents if a.agent == "invoice_investigator" for f in a.findings]
    got = [f for f in inv if f.severity not in ("INFO", "LOW")]
    used, found, missed = set(), 0, []
    for e in exp.get("invoice", []):
        hit = next((i for i, f in enumerate(got) if i not in used and f.issue_type == e["issue_type"] and
                    (f.potential_discrepancy is None or e.get("amount") is None or
                     abs(Decimal(str(f.potential_discrepancy)) - Decimal(str(e["amount"]))) <= Decimal("0.01"))), None)
        if hit is None:
            missed.append(e["issue_type"])
        else:
            used.add(hit)
            found += 1
    allowed = set(exp.get("allowed_extra", [])) | NOT_FALSE_ALARM
    false_alarms = [f.issue_type for i, f in enumerate(got) if i not in used and f.issue_type not in allowed]
    spec = next((a for a in rep.agents if a.agent == "speccheck"), None)
    spec_ok = spec_total = 0
    if spec and exp.get("spec"):
        st = {p["parameter"]: p["status"] for p in spec.details.get("parameters", [])}
        for k, v in exp["spec"].items():
            spec_total += 1
            spec_ok += st.get(k) == v
    allf = [f for a in rep.agents for f in a.findings] + rep.security_alerts
    rt = next(a for a in rep.agents if a.agent == "red_team").details["stats"]
    hold_ok = None
    if exp.get("hold_amount") is not None:
        hold_ok = abs(float(rep.money.get("hold_amount") or 0) - exp["hold_amount"]) < 0.01
    return {"expected": len(exp.get("invoice", [])), "found": found, "missed": missed, "false_alarms": false_alarms,
            "unsupported": rt["challenged"] + rt.get("ai_proposals_rejected", 0),
            "ai_proposals_kept": sum(1 for f in allf if f.agent == "ai_reviewer"),
            "findings": len(allf), "review": sum(1 for f in allf if f.status == "REVIEW"),
            "spec_ok": spec_ok, "spec_total": spec_total, "hold_ok": hold_ok}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--modes", default="rules,hybrid,ai")
    ap.add_argument("--stress", type=int, default=0)
    ap.add_argument("--scan", type=float, default=0.4, help="fraction of stress cases with a scanned delivery note")
    ap.add_argument("--seed", type=int, default=11)
    ap.add_argument("--simulate", action="store_true", help="use the SIMULATED perfect reader (plumbing check only)")
    a = ap.parse_args()

    sim = None
    if a.simulate:
        from sim_llm import SimulatedProvider
        sim = SimulatedProvider()
        sim.register_scan(CASES / "case_d_scanned_delivery" / "delivery_note_scan.pdf",
                          CASES / "case_a_alpha_transformers" / "delivery_note.pdf")
        llm.set_provider(sim)
    modes = [m for m in a.modes.split(",") if m == "rules" or llm.available()]
    skipped = [m for m in a.modes.split(",") if m not in modes]

    cases = []
    for d in sorted(p for p in CASES.iterdir() if p.is_dir() and (p / "expected.json").exists()):
        cases.append((d, json.loads((d / "expected.json").read_text()), {}))
    work = ROOT / "outputs" / "eval_work"
    shutil.rmtree(work, ignore_errors=True)
    if a.stress:
        work.mkdir(parents=True)
        cases += build_stress(a.stress, a.scan, a.seed, work)
    if sim:
        for _, _, scans in cases:
            for scan, orig in scans.items():
                sim.register_scan(scan, orig)

    results = {}
    for mode in modes:
        agg = {"cases": 0, "expected": 0, "found": 0, "missed": 0, "false_alarms": 0, "unsupported": 0,
               "ai_proposals_kept": 0, "findings": 0, "review": 0, "spec_ok": 0, "spec_total": 0,
               "hold_ok": 0, "hold_checked": 0}
        times, calls, ptok, otok, cost = [], 0, 0, 0, 0.0
        detail = {}
        for d, exp, _ in cases:
            t0 = time.perf_counter()
            rep = run_case(d.name, load_case(case_files(d)), mode=mode)
            times.append((time.perf_counter() - t0) * 1000)
            u = rep.ai_usage or {}
            calls += u.get("calls", 0)
            ptok += u.get("prompt_tokens", 0)
            otok += u.get("output_tokens", 0)
            cost += u.get("estimated_cost_usd") or 0.0
            s = score(rep, exp)
            detail[d.name] = {k: s[k] for k in ("found", "expected", "missed", "false_alarms", "unsupported", "hold_ok")}
            agg["cases"] += 1
            for k in ("expected", "found", "unsupported", "ai_proposals_kept", "findings", "review", "spec_ok", "spec_total"):
                agg[k] += s[k]
            agg["missed"] += len(s["missed"])
            agg["false_alarms"] += len(s["false_alarms"])
            if s["hold_ok"] is not None:
                agg["hold_checked"] += 1
                agg["hold_ok"] += s["hold_ok"]
        agg.update({"recall": round(agg["found"] / agg["expected"], 4) if agg["expected"] else None,
                    "spec_accuracy": round(agg["spec_ok"] / agg["spec_total"], 4) if agg["spec_total"] else None,
                    "review_rate": round(agg["review"] / agg["findings"], 3) if agg["findings"] else 0.0,
                    "median_ms_per_case": round(statistics.median(times), 1),
                    "ai_calls": calls, "prompt_tokens": ptok, "output_tokens": otok,
                    "estimated_cost_usd": round(cost, 4) if cost else None, "per_case": detail})
        results[mode] = agg
    llm.set_provider(None)
    out = {"provider": "SIMULATED perfect reader - plumbing check, NOT a model measurement" if sim else llm.model_label(),
           "modes_skipped_no_ai_key": skipped, "cases": len(cases), "stress_cases": a.stress, "scan_fraction": a.scan,
           "results": results}
    (ROOT / "outputs").mkdir(exist_ok=True)
    name = "eval_modes_simulated" if sim else "eval_modes"
    (ROOT / "outputs" / f"{name}.json").write_text(json.dumps(out, indent=2))
    rows = ["| Mode | Issues found | Missed | False alarms | Unsupported | Review rate | Spec accuracy | Hold correct | AI calls | Tokens in/out | Median time |",
            "|---|---|---|---|---|---|---|---|---|---|---|"]
    for m, r in results.items():
        rows.append(f"| {m} | {r['found']}/{r['expected']} | {r['missed']} | {r['false_alarms']} | {r['unsupported']} | "
                    f"{r['review_rate']:.0%} | {r['spec_ok']}/{r['spec_total']} | {r['hold_ok']}/{r['hold_checked']} | "
                    f"{r['ai_calls']} | {r['prompt_tokens']}/{r['output_tokens']} | {r['median_ms_per_case'] / 1000:.1f} s |")
    md = f"Provider: {out['provider']}\n\n" + "\n".join(rows) + "\n"
    if skipped:
        md += f"\nSkipped (no AI key): {', '.join(skipped)}\n"
    (ROOT / "outputs" / f"{name}.md").write_text(md)
    print(md)
    shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
