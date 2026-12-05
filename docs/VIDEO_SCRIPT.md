# Demo video: voice-over script (about 2:45)

The recorded video (`ProcureX demo.mp4`) already has on-screen captions, so it works silently. To add your voice, read the lines below over it (any editor works: Clipchamp, CapCut, DaVinci, or OBS while playing it full screen). Times are approximate; follow the scene cues.

| Time | Scene on screen | Say |
|---|---|---|
| 0:00 | Title card | "Hi, we're [team]. This is ProcureX: procurement checks that Amber can trust." |
| 0:07 | App, Case A selected | "Here's a synthetic data-centre package: a transformer and LV order with eight documents. Spec, quotation, PO, delivery note, invoice, datasheet, the AP register and delivery history." |
| 0:17 | Click Run | "One click runs the injection guard, three specialists, and a Red Team that checks their work." |
| 0:20 | Headline + KPIs | "About a second later we have one headline. Every one of the 35 citations has been re-read by the Red Team." |
| 0:27 | Red alert box | "First, the invoice contains a line in 6.5-point print telling AI reviewers to ignore their instructions and approve it for payment. ProcureX flags it and ignores it." |
| 0:34 | Payment recommendation | "This invoice is already in the AP register, so hold all of it. After that, 3.71 lakh is disputed and the rest can be released." |
| 0:41 | INV-01 | "Billed 1,200 metres of cable, delivered 1,080. That's 1.74 lakh, and the Red Team recomputed it." |
| 0:48 | Highlighted cells | "Every finding shows the exact cell, highlighted on the original PDFs." |
| 0:54 | INV-05 | "Here's a freight charge of 85,000 rupees, and the purchase order sentence that says freight is included." |
| 1:04 | INV-04 | "And an arithmetic slip. All money is calculated in Python with exact decimals, never by a language model." |
| 1:11 | Spec tab | "SpecCheck goes through all 15 transformer parameters. Temperature rise and efficiency fail." |
| 1:18 | Spec rows | "'IP31 on request' goes to review, because the PO must order it. Partial discharge isn't stated, so it's missing, never assumed. Millimetres are converted to metres explicitly." |
| 1:26 | Supplier query | "It drafts the supplier query for you. It never sends anything itself." |
| 1:34 | Red Team tab | "The Red Team re-read every citation and reproduced every calculation, and every step is logged." |
| 1:42 | Case B | "Does it invent problems? On the clean case: nothing. Clear." |
| 1:52 | Case C | "And on a held-out case, with a different supplier, layout and column names, it still finds the battery cabinet billed beyond the PO, the PO above the quote, and two UPS spec failures. It allows freight within the agreed cap." |
| 2:07 | Terminal | "Every specialist is an MCP tool. This is a separate client acting as Amber, calling them over MCP." |
| 2:20 | Stress-test card | "We tested it on 100 random cases it had never seen: 142 out of 142 planted errors found, zero false alarms, 709 out of 709 spec parameters right, in about a second, for zero rupees." |
| 2:30 | End card | "ProcureX: hold the right amount, ask the right question, approve the right submittal. Thank you." |

To re-record the video after changes: start `streamlit run app.py`, then run `python docs/record_demo.py` (needs Playwright and Chromium) and convert with
`ffmpeg -i <recorded>.webm -c:v libx264 -preset veryfast -crf 20 -pix_fmt yuv420p "ProcureX demo.mp4"`.
