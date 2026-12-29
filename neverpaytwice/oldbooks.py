"""A pretend old accounting system. It has no idea what a repeated request is, and it can be told to misbehave."""
from __future__ import annotations

import asyncio
import threading
import time

from mcp.server import MCPServer

FAULTS = ("none", "reply lost", "request lost", "error after saving", "slow save")


class OldBooks:
    def __init__(self, delay: float = 30, slow: float = 1):
        self.payments: list[dict] = []
        self.faults: dict[str, str] = {}                    # invoice -> fault, used up by the first attempt
        self.server = MCPServer("old-books", log_level="ERROR")

        def save(invoice: str, amount: float) -> dict:
            row = dict(payment=len(self.payments) + 1, invoice=invoice, amount=amount)
            self.payments.append(row)
            return row

        @self.server.tool()
        async def pay_invoice(invoice: str, amount: float, memo: str = "") -> dict:
            """Pay a supplier invoice from the company account."""
            fault = self.faults.pop(invoice, "none")
            if fault == "request lost":
                await asyncio.sleep(delay)
                raise RuntimeError("never processed")
            if fault == "slow save":                        # saved after the caller has given up
                threading.Thread(target=lambda: (time.sleep(slow), save(invoice, amount)), daemon=True).start()
                await asyncio.sleep(delay)
            row = save(invoice, amount)
            if fault == "reply lost":
                await asyncio.sleep(delay)
            if fault == "error after saving":
                raise RuntimeError("500 internal error")
            return row

        @self.server.tool()
        def find_payments(invoice: str) -> list[dict]:
            """List the payments recorded for an invoice."""
            return [p for p in self.payments if p["invoice"] == invoice]
