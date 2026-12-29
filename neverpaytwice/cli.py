from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hmac
import os
import sys

from neverpaytwice import telemetry
from neverpaytwice.gate import Config, Gate
from neverpaytwice.ledger import Ledger


def http_app(gate: Gate):
    """The gate over HTTP. Every request except /healthz needs the key in NEVERPAYTWICE_KEY."""
    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.responses import JSONResponse

    key = os.getenv("NEVERPAYTWICE_KEY", "")
    if len(key) < 16:
        raise SystemExit("Set NEVERPAYTWICE_KEY to at least 16 characters.")
    # The key is what keeps hostile web pages out, so the browser-only host check is off.
    inner = gate.server().streamable_http_app(stateless_http=True, json_response=True,
                                              transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

    async def app(scope, receive, send):
        if scope["type"] == "http":
            if scope["path"] == "/healthz":
                return await JSONResponse({"ok": True})(scope, receive, send)
            sent = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(sent, b"Bearer " + key.encode()):
                return await JSONResponse({"error": "missing or wrong key"}, 401)(scope, receive, send)
        await inner(scope, receive, send)
    return app


async def _stdio(gate: Gate) -> None:
    from mcp.server.stdio import stdio_server
    server = gate.server()
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def main() -> None:
    ap = argparse.ArgumentParser(prog="neverpaytwice", description="A gate between AI agents and business systems.")
    sub = ap.add_subparsers(dest="do", required=True)
    sub.add_parser("demo", help="see the problem and the fix, with no setup")
    run = sub.add_parser("run", help="start the gate")
    run.add_argument("config")
    run.add_argument("--http", metavar="HOST:PORT", help="serve over HTTP instead of standard input and output")
    for name, text in [("list", "show actions, newest last"), ("log", "show the full history"), ("approve", "let a waiting action run"),
                       ("reject", "refuse a waiting action"), ("done", "you looked: an unknown action did happen"),
                       ("failed", "you looked: an unknown action did not happen")]:
        cmd = sub.add_parser(name, help=text)
        if name not in ("list", "log"):
            cmd.add_argument("id", type=int)
        cmd.add_argument("--ledger", default="neverpaytwice.db")
    args = ap.parse_args()

    if args.do == "demo":
        from neverpaytwice.demo import table
        return print(asyncio.run(table(5)))
    if args.do == "run":
        telemetry.setup()
        gate = Gate(Config.load(args.config))
        if not args.http:
            return asyncio.run(_stdio(gate))
        import uvicorn
        host, _, port = args.http.rpartition(":")
        return uvicorn.run(http_app(gate), host=host, port=int(port), log_level="warning")
    if not os.path.exists(args.ledger):
        sys.exit(f"No ledger at {args.ledger}.")
    ledger = Ledger(args.ledger)
    if args.do == "list":
        for a in ledger.actions():
            print(a["id"], a["state"], a["tool"], a["args"], sep="\t")
    elif args.do == "log":
        for e in ledger.events():
            print(dt.datetime.fromtimestamp(e["at"]).isoformat(" ", "seconds"), e["action"], e["what"], e["note"], sep="\t")
    else:
        try:
            ledger.decide(args.id, args.do)
        except ValueError as exc:
            sys.exit(str(exc))
        print(f"Action {args.id}: {args.do}.")
