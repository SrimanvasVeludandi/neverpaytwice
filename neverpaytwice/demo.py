"""The same impatient agent pays the same invoices with and without the gate. No key, no network, about 15 seconds."""
from __future__ import annotations

import asyncio
import logging
import tempfile
from pathlib import Path

import anyio
from mcp import Client

from neverpaytwice.gate import Config, Gate, Rule
from neverpaytwice.oldbooks import FAULTS, OldBooks

LOOK = {"tool": "find_payments", "arguments": {"invoice": "$invoice"}, "match": {"invoice": "$invoice", "amount": "$amount"}}
TIMEOUT, SETTLE, SLOW = 0.5, 1.0, 0.7                      # settle must be longer than the slowest save
SETUPS = {"No gate": None, "Remembers, cannot look": Rule(["invoice"]), "NeverPayTwice": Rule(["invoice"], LOOK)}


async def direct(books: OldBooks, args: dict) -> bool:
    try:
        with anyio.fail_after(TIMEOUT):
            async with Client(books.server) as client:
                return not (await client.call_tool("pay_invoice", args)).is_error
    except Exception:
        return False


async def run(rule: Rule | None, per_fault: int, tries: int = 3) -> tuple[dict[str, list[int]], int]:
    """Pay every invoice, trying again after each failure. Returns how often each was really paid, and how many the agent gave up on."""
    books = OldBooks(delay=5, slow=SLOW)
    jobs = {f"INV-{f}-{i}": fault for f, fault in enumerate(FAULTS) for i in range(per_fault)}
    books.faults = {k: v for k, v in jobs.items() if v != "none"}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        gate = rule and Gate(Config(books.server, {"pay_invoice": rule}, ledger=str(Path(folder, "l.db")), timeout=TIMEOUT, settle=SETTLE))
        limit, gave_up = asyncio.Semaphore(20), []

        async def agent(invoice: str) -> None:
            args = {"invoice": invoice, "amount": 49000}
            async with limit:
                for _ in range(tries):
                    if (not (await gate.call("pay_invoice", args)).is_error) if gate else await direct(books, args):
                        return
                gave_up.append(invoice)
        await asyncio.gather(*map(agent, jobs))
        await asyncio.sleep(SLOW + 0.5)                     # let late saves land before counting
    counts = {k: sum(p["invoice"] == k for p in books.payments) for k in jobs}
    return {f: [counts[k] for k, v in jobs.items() if v == f] for f in FAULTS}, len(gave_up)


async def table(per_fault: int) -> str:
    logging.disable(logging.CRITICAL)                       # the pretend system fails on purpose, and noisily
    results = {name: await run(rule, per_fault) for name, rule in SETUPS.items()}   # one at a time, so none slows another
    lines = [f"{per_fault * len(FAULTS)} invoices, {per_fault} for each kind of failure, up to 3 tries each.", "",
             "| What went wrong on the first try | " + " | ".join(SETUPS) + " |", "|---|" + "---|" * len(SETUPS)]

    def cell(counts):
        extra, missing = sum(c > 1 for c in counts), sum(c == 0 for c in counts)
        return ", ".join(filter(None, [extra and f"**{extra} paid more than once**", missing and f"{missing} not paid"])) or "all paid once"
    for fault in FAULTS:
        lines.append(f"| {fault} | " + " | ".join(cell(r[fault]) for r, _ in results.values()) + " |")
    lines.append("| **Payments made for invoices already paid** | " + " | ".join(
        str(sum(max(0, c - 1) for counts in r.values() for c in counts)) for r, _ in results.values()) + " |")
    lines.append("| Left for a person to sort out | " + " | ".join(str(n) for _, n in results.values()) + " |")
    return "\n".join(lines)


if __name__ == "__main__":
    print(asyncio.run(table(20)))
