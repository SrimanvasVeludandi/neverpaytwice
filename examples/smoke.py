"""Check a running gate from outside with a real MCP client.   python examples/smoke.py http://localhost:8080"""
import asyncio
import os
import sys

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client


async def main(url: str) -> None:
    async with httpx2.AsyncClient() as http:
        assert (await http.post(f"{url}/mcp", json={})).status_code == 401
    key = {"Authorization": f"Bearer {os.environ['NEVERPAYTWICE_KEY']}"}
    async with httpx2.AsyncClient(headers=key, timeout=30) as http, Client(streamable_http_client(f"{url}/mcp", http_client=http)) as agent:
        for _ in range(3):
            result = await agent.call_tool("pay_invoice", {"invoice": "INV-LOST", "amount": 49000})
            print("agent sees:", " ".join(c.text for c in result.content if c.type == "text"))
        paid = (await agent.call_tool("find_payments", {"invoice": "INV-LOST"})).structured_content["result"]
        big = await agent.call_tool("pay_invoice", {"invoice": "INV-BIG", "amount": 90000})
        assert len(paid) == 1, paid
        assert "NOT done yet" in big.content[0].text
    print("paid once, and the large payment is waiting for a person")


asyncio.run(main(sys.argv[1]))
