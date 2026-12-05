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
out = {"model": llm.model_label(), "runs_per_case": RUNS, "cases": {}}
for case in sorted((ROOT / "data" / "cases").iterdir()):
    times = []
    for _ in range(RUNS):
        t0 = time.perf_counter()
        rep = run_case(case.name, load_case(case_files(case)))
        times.append((time.perf_counter() - t0) * 1000)
    out["cases"][case.name] = {"median_ms": round(statistics.median(times), 1), "min_ms": round(min(times), 1),
                               "max_ms": round(max(times), 1), "status": rep.overall_status, "headline": rep.headline}
out["llm_usage"] = llm.USAGE
(ROOT / "outputs").mkdir(exist_ok=True)
(ROOT / "outputs" / "benchmark.json").write_text(json.dumps(out, indent=2, ensure_ascii=False))
print(json.dumps(out, indent=2, ensure_ascii=False))
