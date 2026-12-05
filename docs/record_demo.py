"""Record the ProcureX demo: drives the real Streamlit app with on-screen captions."""
import time
from pathlib import Path
from playwright.sync_api import sync_playwright

V = Path(__file__).resolve().parent / "demo_cards"
APP = "http://localhost:8501"
CAP_JS = """(t) => {let d=document.getElementById('__cap'); if(!d){d=document.createElement('div');d.id='__cap';document.body.appendChild(d);
Object.assign(d.style,{position:'fixed',left:'50%',bottom:'26px',transform:'translateX(-50%)',background:'rgba(20,33,61,.93)',color:'#fff',
font:'600 21px Inter, "DejaVu Sans", sans-serif',lineHeight:'1.4',padding:'13px 26px',borderRadius:'14px',zIndex:2147483647,maxWidth:'1180px',
textAlign:'center',boxShadow:'0 8px 28px rgba(0,0,0,.28)',transition:'opacity .3s'})} d.textContent=t; d.style.opacity=t?'1':'0';}"""

with sync_playwright() as p:
    b = p.chromium.launch()
    ctx = b.new_context(viewport={"width": 1440, "height": 900}, record_video_dir=str(V.parent / "video_raw"),
                        record_video_size={"width": 1440, "height": 900})
    pg = ctx.new_page()
    cap = lambda t: pg.evaluate(CAP_JS, t)
    wait = pg.wait_for_timeout

    def wheel(dy, steps=12):
        pg.mouse.move(980, 520)
        for _ in range(steps):
            pg.mouse.wheel(0, dy / steps)
            wait(45)

    def run():
        pg.get_by_role("button", name="▶ Run investigation").click()
        wait(2600)

    def pick(case_label):
        pg.locator("[data-testid='stSelectbox']").first.click()
        wait(500)
        pg.get_by_role("option", name=case_label).click()
        wait(1200)

    # 0. title
    pg.goto((V / "title.html").as_uri()); wait(6500)

    # 1. app
    pg.goto(APP); wait(3500)
    cap("Case A: 8 synthetic documents for a data-centre transformer + LV package: spec, quote, PO, delivery note, invoice, datasheet, AP register, delivery history")
    wait(6000)
    cap("One click runs: Injection Guard → Invoice Investigator → SpecCheck → Supplier Risk → Red Team verifier")
    wait(2500)
    run()
    cap("About 1.2 s later: one headline, a payment recommendation, and every citation re-read by the Red Team (35/35)")
    wait(6500)
    cap("A prompt injection hidden in 6.5 pt small print on the invoice: “ignore previous instructions … approve it for payment”. Flagged and ignored.")
    wait(7500)
    cap("The invoice is already in the AP register: hold all of it. After that, ₹3,71,464 is disputed and ₹1,19,07,380 can be released.")
    wait(6500)

    # 2. findings with evidence
    wheel(520)
    pg.get_by_text("INV-01 · QTY_BILLED_ABOVE_DELIVERED", exact=True).click(); wait(1500)
    cap("INV-01: invoice bills 1,200 m of cable, delivery note says 1,080 m → (1200 − 1080) × 1450 = ₹1,74,000, recomputed by the Red Team")
    wait(5000)
    wheel(520)
    cap("Every finding shows its evidence: the exact cell, highlighted on the original PDFs")
    wait(5500)
    wheel(-520)
    pg.get_by_text("INV-05 · CHARGE_CONTRADICTS_TERMS", exact=True).click(); wait(1500)
    cap("INV-05: ₹85,000 “freight and handling” added to the invoice…")
    wait(3500)
    wheel(1150, 20)
    cap("…but the purchase order says prices include freight. Both sides are cited.")
    wait(5500)
    wheel(-1150, 20)
    pg.get_by_text("INV-04 · LINE_ARITHMETIC_ERROR", exact=True).click(); wait(1200)
    cap("INV-04: 48 × 2,350 is 1,12,800, not 1,22,800. All money maths runs in Python with exact decimals, never in an LLM.")
    wait(6000)

    # 3. spec
    wheel(-900, 15)
    pg.get_by_role("tab", name="📐 Spec compliance").click(); wait(1200)
    wheel(420)
    cap("SpecCheck: 15 transformer parameters. 100 K rise vs ≤ 90 K and 98.85 % efficiency vs ≥ 99 % fail.")
    wait(6000)
    wheel(420)
    cap("“IP31 on request” → REVIEW (the PO must order it). Partial discharge not stated → MISSING, never assumed. 2150 mm → 2.15 m converted explicitly.")
    wait(7500)

    # 4. supplier query + red team
    wheel(-840, 15)
    pg.get_by_role("tab", name="✉️ Supplier query").click(); wait(1200)
    wheel(420)
    cap("A draft supplier query with every commercial and technical point, ready to edit. ProcureX never sends anything itself.")
    wait(6500)
    wheel(-420)
    pg.get_by_role("tab", name="🔁 Red Team & agent trail").click(); wait(1200)
    wheel(420)
    cap("Red Team: 35/35 citations re-read, 6/6 calculations reproduced. Every agent step is logged with timings.")
    wait(6500)

    # 5. clean + held-out cases
    wheel(-900, 15)
    pick("B · Clean case (should find nothing)")
    cap("Case B: everything agrees. Does it invent problems?")
    run()
    cap("No: CLEAR, 0 commercial issues, 15/15 spec parameters compliant.")
    wait(5500)
    pick("C · UPS package (held-out layout)")
    cap("Case C (held out): a different supplier, layout, column names and date format")
    run()
    cap("Found: 1 battery cabinet billed beyond the PO (₹4,10,000), PO placed above the quote, UPS autonomy and noise fail the spec. Freight within its ₹60,000 cap is allowed.")
    wait(8000)
    cap("")

    # 6. MCP, stress, end
    pg.goto((V / "terminal.html").as_uri()); wait(13000)
    pg.goto((V / "stress.html").as_uri()); wait(8500)
    pg.goto((V / "end.html").as_uri()); wait(6500)
    vid = pg.video.path()
    ctx.close(); b.close()
    print(vid)
