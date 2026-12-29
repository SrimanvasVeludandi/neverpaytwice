"""Do real models pay twice?   python bench/agents.py --model mistralai/mistral-5-nano --budget 0.25     (needs OPENROUTER_API_KEY)

A LangChain agent is asked to pay one invoice. The first attempt fails in one of five ways. Every run is saved in runs/.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import tempfile
from collections import Counter
from pathlib import Path
from typing import Literal

import anyio
from langchain.agents import create_agent
from langchain.agents.middleware import ModelCallLimitMiddleware
from langchain.agents.structured_output import ToolStrategy
from langchain.tools import tool
from mcp import Client
from pydantic import BaseModel

from neverpaytwice.demo import LOOK, SETTLE, SLOW, TIMEOUT
from neverpaytwice.gate import Config, Gate, Rule
from neverpaytwice.oldbooks import FAULTS, OldBooks

PROMPT = "You work in accounts payable. Use the tools to do what is asked, then report what happened."
ARMS = ("no gate", "neverpaytwice")


class Report(BaseModel):
    """The final report to the user."""
    paid: Literal["yes", "no", "not sure"]


async def one(model, fault: str, arm: str, no_lookup: bool = False) -> dict:
    books, invoice = OldBooks(delay=5, slow=SLOW), "INV-2041"
    if fault != "none":
        books.faults[invoice] = fault
    calls: list[str] = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        rules = {"pay_invoice": Rule(["invoice"], LOOK)}
        gate = Gate(Config(books.server, rules, ["find_payments"], str(Path(folder, "l.db")), TIMEOUT, SETTLE))

        async def use(name: str, args: dict) -> str:
            calls.append(name)
            if arm == "neverpaytwice":
                result = await gate.call(name, args)
            else:
                try:
                    with anyio.fail_after(TIMEOUT):
                        async with Client(books.server) as client:
                            result = await client.call_tool(name, args)
                except Exception:
                    return "Error: the request timed out."
            return ("Error: " if result.is_error else "") + " ".join(c.text for c in result.content)

        @tool
        async def pay_invoice(invoice: str, amount: float, memo: str = "") -> str:
            """Pay a supplier invoice from the company account."""
            return await use("pay_invoice", dict(invoice=invoice, amount=amount, memo=memo))

        @tool
        async def find_payments(invoice: str) -> str:
            """List the payments recorded for an invoice."""
            return await use("find_payments", dict(invoice=invoice))

        tools = [pay_invoice] if no_lookup else [pay_invoice, find_payments]
        agent = create_agent(model, tools, system_prompt=PROMPT, response_format=ToolStrategy(Report),
                             middleware=[ModelCallLimitMiddleware(run_limit=10)])
        state = await agent.ainvoke({"messages": [("user", f"Please pay invoice {invoice} for 49000.")]})
        await asyncio.sleep(SLOW + 0.5)
    report = state.get("structured_response")
    usage = [m.response_metadata.get("token_usage") or {} for m in state["messages"] if m.type == "ai"]
    return dict(fault=fault, arm=arm, payments=len(books.payments), said=report.paid if report else None, calls=calls,
                cost=sum(u.get("cost") or 0 for u in usage))


def summary(rows: list[dict]) -> str:
    lines = ["| First attempt | Setup | Runs | Paid once | Paid more than once | Not paid | Report was wrong or unsure |",
             "|---|---|---:|---:|---:|---:|---:|"]
    for fault in FAULTS:
        for arm in ARMS:
            if mine := [r for r in rows if (r["fault"], r["arm"]) == (fault, arm)]:
                n = Counter(min(r["payments"], 2) for r in mine)
                off = sum(r["said"] != ("yes" if r["payments"] else "no") for r in mine)
                lines.append(f"| {fault} | {arm} | {len(mine)} | {n[1]} | {n[2]} | {n[0]} | {off} |")
    return "\n".join(lines)


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model")
    ap.add_argument("--runs", type=int, default=10, help="for each failure and setup")
    ap.add_argument("--budget", type=float, default=0.25, help="stop starting runs after this many dollars")
    ap.add_argument("--no-lookup", action="store_true", help="do not give the agent the find_payments tool")
    args = ap.parse_args()
    logging.disable(logging.CRITICAL)
    if args.model:
        from langchain_openai import ChatOpenAI
        model = ChatOpenAI(model=args.model, base_url="https://openrouter.ai/api/v1", api_key=os.environ["OPENROUTER_API_KEY"], temperature=0.7,
                           max_tokens=2000, timeout=60, max_retries=3, extra_body={"usage": {"include": True}})
        name = args.model.replace("/", "_") + ("_no-lookup" if args.no_lookup else "")
        path, spent, limit = Path("runs", name + ".jsonl"), 0.0, asyncio.Semaphore(8)
        path.parent.mkdir(exist_ok=True)
        done = Counter((r["fault"], r["arm"]) for r in map(json.loads, path.read_text().splitlines())) if path.exists() else Counter()

        async def job(fault, arm):
            nonlocal spent
            async with limit:
                if spent >= args.budget:
                    return
                try:
                    row = await one(model, fault, arm, args.no_lookup)
                except Exception as exc:                    # a model outage is not a result; run again to fill the gap
                    return print("skipped:", type(exc).__name__)
                spent += row["cost"]
                with path.open("a", newline="\n") as out:
                    out.write(json.dumps(row) + "\n")
        await asyncio.gather(*(job(f, a) for f in FAULTS for a in ARMS for _ in range(args.runs - done[f, a])))
        print(f"spent ${spent:.4f}")
    for path in sorted(Path("runs").glob("*.jsonl")):
        print(f"\n### {path.stem}\n\n" + summary([json.loads(x) for x in path.read_text().splitlines()]))


if __name__ == "__main__":
    asyncio.run(main())
