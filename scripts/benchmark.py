"""Measure end-to-end latency per case (load + all agents + Red Team).  Run: python scripts/benchmark.py"""
from __future__ import annotations

import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend import llm  # noqa: E402
from backend.orchestrator import case_files, load_case, run_case  # noqa: E402

RUNS = 10
MODE = sys.argv[sys.argv.index("--mode") + 1] if "--mode" in sys.argv else "rules"
out = {"model": llm.model_label(), "mode": MODE, "runs_per_case": RUNS if MODE == "rules" else 1, "cases": {}}
for case in sorted((ROOT / "data" / "cases").iterdir()):
    times = []
    usage = []
    for _ in range(out["runs_per_case"]):
        t0 = time.perf_counter()
        rep = run_case(case.name, load_case(case_files(case)), mode=MODE)
        usage.append(rep.ai_usage)
        times.append((time.perf_counter() - t0) * 1000)
    out["cases"][case.name] = {"median_ms": round(statistics.median(times), 1), "min_ms": round(min(times), 1),
                               "max_ms": round(max(times), 1), "status": rep.overall_status, "headline": rep.headline,
                               "ai_usage": usage[-1]}
(ROOT / "outputs").mkdir(exist_ok=True)
(ROOT / "outputs" / "benchmark.json").write_text(json.dumps(out, indent=2, ensure_ascii=False))
print(json.dumps(out, indent=2, ensure_ascii=False))
