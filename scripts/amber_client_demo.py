"""Act as Amber: connect to the ProcureX MCP server over stdio and call its tools.

This is a real MCP round trip (a separate server process, JSON-RPC over stdio),
showing another agent can discover and call the specialists.

Run:  python scripts/amber_client_demo.py [case_dir]
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

from fastmcp import Client
from fastmcp.client.transports import StdioTransport

ROOT = Path(__file__).resolve().parents[1]


def _data(result):
    if getattr(result, "data", None) is not None:
        return result.data
    return json.loads(result.content[0].text)


async def main(case_dir: Path) -> None:
    transport = StdioTransport(command=sys.executable, args=["-m", "mcp_server.server"], cwd=str(ROOT))
    async with Client(transport) as amber:
        tools = await amber.list_tools()
        print(f"[amber] connected to ProcureX MCP server; {len(tools)} tools available:")
        for t in tools:
            print(f"   - {t.name}")

        t0 = time.perf_counter()
        inv = _data(await amber.call_tool("investigate_invoice", {
            "invoice_path": str(case_dir / "invoice.pdf"),
            "purchase_order_path": str(case_dir / "purchase_order.pdf"),
            "delivery_note_path": str(case_dir / "delivery_note.pdf"),
            "quotation_path": str(case_dir / "supplier_quotation.pdf"),
            "invoice_register_path": str(case_dir / "invoice_register.xlsx")}))
        print(f"\n[amber] investigate_invoice -> {inv['status']} in {(time.perf_counter() - t0) * 1000:.0f} ms")
        for f in inv["findings"]:
            amt = f" | {f['potential_discrepancy']:,.0f} INR" if f.get("potential_discrepancy") else ""
            print(f"   {f['id']} {f['issue_type']:<28} conf {f['confidence']:.2f} | red team {f['red_team']['verdict']}{amt}")

        spec = _data(await amber.call_tool("check_spec_compliance", {
            "spec_path": str(case_dir / "project_spec.pdf"),
            "datasheet_path": str(case_dir / "supplier_datasheet.pdf"),
            "purchase_order_path": str(case_dir / "purchase_order.pdf")}))
        print(f"\n[amber] check_spec_compliance -> {spec['status']} {spec['details']['counts']}")

        sec = _data(await amber.call_tool("scan_document_for_injection", {"path": str(case_dir / "invoice.pdf")}))
        print(f"\n[amber] scan_document_for_injection(invoice.pdf) -> safe={sec['safe']}, alerts={len(sec['alerts'])}")

        rep = _data(await amber.call_tool("run_procurex_case", {"case_dir": str(case_dir)}))
        print(f"\n[amber] run_procurex_case -> {rep['overall_status']}")
        print(f"   {rep['headline']}")
        print(f"   {rep['money'].get('recommendation')}")
        out = ROOT / "outputs" / f"{case_dir.name}_via_mcp.json"
        out.parent.mkdir(exist_ok=True)
        out.write_text(json.dumps(rep, indent=2, ensure_ascii=False))
        print(f"\n[amber] full JSON report saved to {out.relative_to(ROOT)}")


if __name__ == "__main__":
    case = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "data" / "cases" / "case_a_alpha_transformers"
    asyncio.run(main(case.resolve()))
