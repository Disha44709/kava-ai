"""Tests for the AI reading modes, using the SIMULATED provider (no real model is called).

They prove the plumbing and the safeguards: scans are read, misreads are surfaced,
invented AI findings are rejected, and AI never changes the money.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from backend import llm  # noqa: E402
from backend.extract import _tessdata, load_document, locate  # noqa: E402
from backend.orchestrator import case_files, load_case, run_case  # noqa: E402
from sim_llm import SimulatedProvider  # noqa: E402

C = ROOT / "data" / "cases"
SCAN = C / "case_d_scanned_delivery" / "delivery_note_scan.pdf"
ORIG = C / "case_a_alpha_transformers" / "delivery_note.pdf"
HAS_OCR = _tessdata() is not None

REVIEW = [
    {"issue_type": "PAYMENT_TERMS_MISMATCH", "severity": "MEDIUM", "confidence": 0.9,
     "summary": "Invoice asks for payment within 30 days; the PO keeps 10% until commissioning.",
     "evidence": [{"document": "invoice.pdf", "page": 1, "quote": "Payment due within 30 days."},
                  {"document": "purchase_order.pdf", "page": 1,
                   "quote": "Payment: 90% against delivery and invoice, 10% after commissioning."}],
     "recommended_action": "Release at most 90% now."},
    {"issue_type": "MISSING_TEST_CERTIFICATE", "severity": "HIGH", "summary": "Invented: not in any document.",
     "evidence": [{"document": "project_spec.pdf", "page": 1,
                   "quote": "Routine test certificates shall accompany every transformer."}]},
]


@pytest.fixture
def sim():
    p = SimulatedProvider(review=REVIEW)
    p.register_scan(SCAN, ORIG)
    llm.set_provider(p)
    yield p
    llm.set_provider(None)


def _inv(rep):
    return [f for a in rep.agents if a.agent == "invoice_investigator" for f in a.findings]


def test_rules_mode_does_not_raise_false_alarms_on_a_scan():
    rep = run_case("d", load_case(case_files(C / "case_d_scanned_delivery")), mode="rules")
    types = [f.issue_type for f in _inv(rep)]
    assert "DELIVERY_NOTE_UNREADABLE" in types
    assert "NOT_ON_DELIVERY_NOTE" not in types and "PO_REFERENCE_MISSING" not in types
    assert rep.money["hold_amount"] == 12278844.0


def test_hybrid_reads_the_scan_and_recovers_short_deliveries(sim):
    rep = run_case("d", load_case(case_files(C / "case_d_scanned_delivery")), mode="hybrid")
    assert rep.mode == "hybrid"
    qty = sorted(f.potential_discrepancy for f in _inv(rep) if f.issue_type == "QTY_BILLED_ABOVE_DELIVERED")
    assert qty == [18800.0, 174000.0]
    read = {d["name"]: d["read_by"] for d in rep.documents}
    assert read["delivery_note_scan.pdf"] == "ai" and read["invoice.pdf"] == "rules"  # AI only where needed
    assert rep.money["disputed_pre_tax"] == 314800.0  # same money as the text case


@pytest.mark.skipif(not HAS_OCR, reason="Tesseract OCR not installed")
def test_ocr_confirms_ai_values_on_scan():
    d = load_document(SCAN, "delivery_note")
    assert d.scanned
    assert locate(d, 1, "1,080")[0] and locate(d, 1, "DN-KPS-1182")[0]
    assert not locate(d, 1, "9,999")[0]


def test_misread_on_scan_is_surfaced(sim):
    sim.misread = {"1,080": "1,200"}  # AI misreads delivered cable: the short delivery would vanish
    rep = run_case("d", load_case(case_files(C / "case_d_scanned_delivery")), mode="hybrid")
    flags = [f for a in rep.agents if a.agent == "ai_reader" for f in a.findings]
    if HAS_OCR:
        assert any(f.issue_type == "AI_VALUE_UNCONFIRMED" and "1,200" in f.summary for f in flags)
    else:
        assert any(f.issue_type == "AI_VALUES_NOT_CHECKABLE" for f in flags)
    assert rep.overall_status == "REQUIRES_REVIEW"


def test_ai_first_cross_checks_against_rules(sim):
    sim.misread = {"1,080": "1,200"}
    rep = run_case("a", load_case(case_files(C / "case_a_alpha_transformers")), mode="ai")
    xck = [f for a in rep.agents if a.agent == "reader_crosscheck" for f in a.findings]
    assert len(xck) == 1 and xck[0].values["rules"] == "1080" and xck[0].values["ai"] == "1200"


def test_ai_reviewer_kept_if_supported_rejected_if_invented(sim):
    rep = run_case("a", load_case(case_files(C / "case_a_alpha_transformers")), mode="hybrid")
    kept = [f for a in rep.agents if a.agent == "ai_reviewer" for f in a.findings]
    assert [f.issue_type for f in kept] == ["PAYMENT_TERMS_MISMATCH"]
    assert kept[0].confidence <= 0.7 and kept[0].human_review_required
    assert [f.issue_type for f in rep.rejected_ai_proposals] == ["MISSING_TEST_CERTIFICATE"]
    assert rep.money["disputed_pre_tax"] == 314800.0  # AI proposals never change money
    assert len(rep.security_alerts) == 1


def test_ai_mode_without_provider_falls_back_to_rules():
    llm.set_provider(None)
    rep = run_case("b", load_case(case_files(C / "case_b_clean")), mode="ai")
    assert rep.mode == "rules"
    assert any("no AI provider" in x for x in rep.limitations)


def test_gemini_provider_request_shape(monkeypatch):
    """Exercise the real google-genai request building; only the network call is stubbed."""
    from google import genai
    from google.genai import types
    seen = {}

    class FakeModels:
        def generate_content(self, model, contents, config):
            seen.update(model=model, contents=contents, config=config)

            class R:
                text = '{"doc_type": "invoice", "fields": [], "line_items": [], "totals": [], "parameters": [], "terms": []}'
                usage_metadata = type("U", (), {"prompt_token_count": 1234, "candidates_token_count": 56})()
            return R()

    class FakeClient:
        def __init__(self, api_key, http_options):
            assert isinstance(http_options, types.HttpOptions)
            self.models = FakeModels()

    monkeypatch.setattr(genai, "Client", FakeClient)
    p = llm.GeminiProvider(model="test-model", api_key="x")
    out, usage = p.generate_json("prompt", [(b"%PDF-1.4", "application/pdf")])
    assert out["doc_type"] == "invoice" and usage == {"prompt_tokens": 1234, "output_tokens": 56}
    assert isinstance(seen["config"], types.GenerateContentConfig)
    assert seen["config"].response_mime_type == "application/json" and seen["config"].temperature == 0
    assert isinstance(seen["contents"][0], types.Part) and seen["contents"][-1] == "prompt"
