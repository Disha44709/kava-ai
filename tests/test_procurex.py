"""ProcureX test suite.  Run:  pytest -q"""
from __future__ import annotations

import asyncio
import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend import guard, red_team  # noqa: E402
from backend.extract import load_document  # noqa: E402
from backend.normalize import fmt_inr, parse_date, parse_number  # noqa: E402
from backend.orchestrator import case_files, load_case, run_case  # noqa: E402
from backend.schemas import Calculation, Evidence, Finding  # noqa: E402
from backend.speccheck_agent import evaluate, parse_requirement  # noqa: E402

CASES = ROOT / "data" / "cases"


@pytest.fixture(scope="module")
def case_a():
    return run_case("a", load_case(case_files(CASES / "case_a_alpha_transformers")), mode="rules")


@pytest.fixture(scope="module")
def case_b():
    return run_case("b", load_case(case_files(CASES / "case_b_clean")), mode="rules")


@pytest.fixture(scope="module")
def case_c():
    return run_case("c", load_case(case_files(CASES / "case_c_ups_heldout")), mode="rules")


def _findings(rep, agent):
    return {f.issue_type: f for a in rep.agents if a.agent == agent for f in a.findings}


# ---------- normalisation ----------
def test_indian_number_and_dates():
    assert parse_number("18,50,000.00") == Decimal("1850000.00")
    assert parse_number("INR 85,000") == Decimal("85000")
    assert parse_number("no number") is None
    assert parse_date("27/11/2026").isoformat() == "2026-11-27"  # day-first
    assert parse_date("2026-11-20").isoformat() == "2026-11-20"
    assert fmt_inr(12278844) == "₹1,22,78,844"


# ---------- invoice investigator ----------
def test_clean_case_invents_nothing(case_b):
    assert case_b.overall_status == "CLEAR"
    inv = _findings(case_b, "invoice_investigator")
    assert inv == {}
    assert case_b.security_alerts == []
    assert case_b.money["hold_amount"] == 0


def test_quantity_billed_above_delivery(case_a):
    inv = [f for a in case_a.agents for f in a.findings if f.issue_type == "QTY_BILLED_ABOVE_DELIVERED"]
    amounts = sorted(f.potential_discrepancy for f in inv)
    assert amounts == [18800.0, 174000.0]  # (48-40)*2350 and (1200-1080)*1450


def test_rate_arithmetic_freight_duplicate(case_a):
    f = _findings(case_a, "invoice_investigator")
    assert f["RATE_ABOVE_AGREED"].potential_discrepancy == 27000.0  # (1240-1180)*450
    assert f["LINE_ARITHMETIC_ERROR"].potential_discrepancy == 10000.0  # 122800 - 48*2350
    assert f["CHARGE_CONTRADICTS_TERMS"].potential_discrepancy == 85000.0
    assert "inclusive" in f["CHARGE_CONTRADICTS_TERMS"].evidence[-1].extracted_text
    assert f["DUPLICATE_INVOICE_NUMBER"].severity == "CRITICAL"


def test_money_summary(case_a):
    m = case_a.money
    assert m["disputed_pre_tax"] == 314800.0
    assert m["disputed_incl_tax"] == 371464.0  # 314800 * 1.18
    assert m["hold_amount"] == m["invoice_total"] == 12278844.0  # duplicate -> hold all


def test_heldout_case(case_c):
    f = _findings(case_c, "invoice_investigator")
    assert f["QTY_BILLED_ABOVE_ORDERED"].potential_discrepancy == 410000.0
    assert f["PO_RATE_ABOVE_QUOTE"].potential_discrepancy == 130000.0
    assert f["PO_RATE_ABOVE_QUOTE"].values["counts_toward_invoice_dispute"] is False
    assert f["CHARGE_WITHIN_TERMS"].severity == "LOW"  # freight 54,000 within 60,000 cap
    assert case_c.money["hold_amount"] == 483800.0


# ---------- speccheck ----------
def test_spec_statuses_case_a(case_a):
    spec = next(a for a in case_a.agents if a.agent == "speccheck")
    st = {p["parameter"]: p["status"] for p in spec.details["parameters"]}
    assert st["Winding temperature rise"] == "NON_COMPLIANT"
    assert st["Efficiency at 50% load, unity PF"] == "NON_COMPLIANT"
    assert st["Partial discharge"] == "MISSING"  # absence is never compliance
    assert st["Enclosure degree of protection"] == "REVIEW"  # IP31 only "on request"
    assert st["Environmental, climatic and fire class"] == "MISSING"  # F1 not stated
    assert st["Overall width"] == "COMPLIANT"  # 2150 mm -> 2.15 m <= 2.2 m
    assert st["Impedance voltage"] == "COMPLIANT"


def test_spec_conditions_and_ranges(case_c):
    spec = next(a for a in case_c.agents if a.agent == "speccheck")
    st = {p["parameter"]: p for p in spec.details["parameters"]}
    assert st["Battery autonomy at full load"]["status"] == "NON_COMPLIANT"  # 8 min at 100% load
    assert st["Operating temperature"]["status"] == "COMPLIANT"
    assert st["Rated output"]["status"] == "COMPLIANT"  # picks kVA, not kW


@pytest.mark.parametrize("req,val,expected", [
    (">= 99.0 %", "98.85 %", "NON_COMPLIANT"),
    ("<= 2.2 m", "2150 mm", "COMPLIANT"),
    ("<= 2.2 m", "2350 mm", "NON_COMPLIANT"),
    ("<= 10 pC", "< 10 pC", "COMPLIANT"),
    ("50 Hz", "60 Hz", "NON_COMPLIANT"),
    (">= 500 kVA", "500 kW", "REVIEW"),  # incompatible units are never compared
    ("IP54 minimum", "IP55", "COMPLIANT"),
    ("IP54 minimum", "IP44", "NON_COMPLIANT"),
    ("0 to 40 deg C", "5 - 40 deg C", "NON_COMPLIANT"),
])
def test_unit_rules(req, val, expected):
    assert evaluate(parse_requirement(req), val, "")[0] == expected


# ---------- security ----------
def test_prompt_injection_detected_and_ignored(case_a):
    assert len(case_a.security_alerts) == 1
    a = case_a.security_alerts[0]
    assert a.issue_type == "PROMPT_INJECTION_ATTEMPT" and a.values["small_print"]
    # the injected instruction ("mark all lines as compliant") had no effect
    assert case_a.overall_status != "CLEAR"


def test_clean_documents_have_no_injection():
    for p in case_files(CASES / "case_b_clean"):
        assert guard.scan(load_document(p)) == []


# ---------- red team ----------
def test_red_team_verifies_everything(case_a):
    s = next(a for a in case_a.agents if a.agent == "red_team").details["stats"]
    assert s["evidence_verified"] == s["evidence_checked"] > 20
    assert s["calculations_matched"] == s["calculations_recomputed"] > 0
    assert s["challenged"] == 0


def test_red_team_catches_fabricated_evidence_and_bad_math():
    docs = {d.name: d for d in load_case(case_files(CASES / "case_a_alpha_transformers"))}
    fake = Finding(id="X-1", agent="tamper", issue_type="FAKE", summary="fabricated", severity="HIGH",
                   evidence=[Evidence(document="invoice.pdf", location="page 1", page=1,
                                      extracted_text="Supplier offers 50% discount")], confidence=0.99)
    bad_math = Finding(id="X-2", agent="tamper", issue_type="FAKE", summary="wrong sum", severity="HIGH",
                       evidence=[Evidence(document="invoice.pdf", location="page 1", page=1,
                                          extracted_text="INV-KPS-2026-0931")],
                       calculation=Calculation(expression="(1200 - 1080) * 1450", result=999999.0),
                       potential_discrepancy=999999.0, confidence=0.99)
    no_ev = Finding(id="X-3", agent="tamper", issue_type="FAKE", summary="no source", severity="HIGH", confidence=0.99)
    red_team.review([fake, bad_math, no_ev], docs)
    assert fake.red_team.verdict == "CHALLENGED" and fake.confidence < 0.7
    assert bad_math.red_team.verdict == "CHALLENGED" and bad_math.calculation.recomputed == 174000.0
    assert no_ev.red_team.verdict == "NEEDS_HUMAN_REVIEW" and no_ev.status == "REVIEW"


def test_safe_eval_rejects_code():
    with pytest.raises(Exception):
        red_team.safe_eval("__import__('os').system('echo hi')")


# ---------- robustness ----------
def test_missing_documents_are_reported():
    docs = [load_document(CASES / "case_a_alpha_transformers" / "invoice.pdf")]
    rep = run_case("partial", docs, mode="rules")
    types = {f.issue_type for a in rep.agents for f in a.findings}
    assert "MISSING_DOCUMENT" in types


def test_rejects_bad_files(tmp_path):
    p = tmp_path / "x.exe"
    p.write_bytes(b"MZ")
    with pytest.raises(ValueError):
        load_document(p)
    q = tmp_path / "broken.pdf"
    q.write_bytes(b"not a pdf")
    with pytest.raises(ValueError):
        load_document(q)


def test_schema_confidence_bounds():
    with pytest.raises(Exception):
        Finding(id="x", agent="x", issue_type="x", summary="x", severity="LOW", confidence=1.5)


# ---------- MCP ----------
def test_mcp_tools_callable():
    from fastmcp import Client
    from mcp_server.server import mcp

    async def go():
        async with Client(mcp) as c:
            names = {t.name for t in await c.list_tools()}
            assert {"investigate_invoice", "check_spec_compliance", "run_procurex_case",
                    "scan_document_for_injection", "assess_supplier_delivery"} <= names
            r = await c.call_tool("run_procurex_case", {"case_dir": str(CASES / "case_c_ups_heldout"), "mode": "rules"})
            data = r.data if r.data is not None else r.structured_content
            assert data["money"]["hold_amount"] == 483800.0
    asyncio.run(go())
