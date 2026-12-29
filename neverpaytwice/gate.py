"""An MCP server that stands in front of another MCP server and makes its write tools safe to retry."""
from __future__ import annotations

import hashlib
import json
import time
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from functools import partial
from typing import Any

import anyio
import yaml
from mcp import Client, StdioServerParameters
from mcp.server.lowlevel import Server
from mcp.types import CallToolResult, ListToolsResult, TextContent

from neverpaytwice.ledger import Ledger
from neverpaytwice.telemetry import tracer


class NotSent(Exception):
    """The other server could not be reached, so nothing happened."""


class NoReply(Exception):
    """The request went out and no usable reply came back. It may or may not have happened."""


@dataclass(frozen=True)
class Rule:
    same: list[str]                                        # arguments that make two calls the same business action
    look: dict | None = None                               # how to find the action in the real system
    approve: str | None = None                             # "always"
    approve_over: dict[str, float] = field(default_factory=dict)

    def __post_init__(self):
        if not self.same:
            raise ValueError("a write tool needs at least one argument under 'same'")
        if self.approve not in (None, "always"):
            raise ValueError("'approve' can only be 'always'")
        if self.look and not (self.look.get("tool") and self.look.get("match")):
            raise ValueError("'look' needs 'tool' and 'match'")

    def needs_person(self, args: dict) -> bool:
        def over(name, limit):
            try:
                return not float(args[name]) <= limit      # missing, NaN and non-numbers go to a person
            except (KeyError, TypeError, ValueError):
                return True
        return self.approve == "always" or any(over(n, x) for n, x in self.approve_over.items())


@dataclass
class Config:
    upstream: Any                                          # URL, StdioServerParameters, or an in-process server in tests
    writes: dict[str, Rule]
    reads: list[str] = field(default_factory=list)
    ledger: str = "neverpaytwice.db"
    timeout: float = 30                                    # seconds to wait for the other server
    settle: float = 5                                      # seconds after giving up before "not found" is believed

    @classmethod
    def load(cls, path: str) -> Config:
        with open(path, encoding="utf-8") as file:
            raw = yaml.safe_load(file)
        up = raw.pop("upstream")
        raw["writes"] = {name: Rule(**rule) for name, rule in raw.pop("writes").items()}
        return cls(upstream=up if isinstance(up, str) else StdioServerParameters(**up), **raw)


def say(text: str, error: bool = False) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=error)


def _equal(a: Any, b: Any) -> bool:
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a) == str(b)


def _records(value: Any):
    if isinstance(value, dict):
        yield value
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            yield from _records(item)


class Gate:
    def __init__(self, config: Config):
        self.config, self.ledger = config, Ledger(config.ledger)
        self._open: Client | None = None

    def _client(self):
        """A new connection per call for a URL, so a restarted server is picked up. One kept open for a server started by command."""
        return nullcontext(self._open) if self._open else Client(self.config.upstream)

    async def _call(self, tool: str, args: dict) -> CallToolResult:
        sent, result = False, None
        try:
            with anyio.fail_after(self.config.timeout):
                async with self._client() as client:
                    sent = True
                    result = await client.call_tool(tool, args)
        except Exception as exc:
            if result is None:
                raise (NoReply if sent else NotSent)(type(exc).__name__) from exc
        return result

    async def _finish(self, *record) -> None:               # disk writes happen off the main loop, so other calls keep moving
        await anyio.to_thread.run_sync(self.ledger.finish, *record)

    async def _happened(self, rule: Rule, args: dict) -> bool | None:
        """Ask the real system. True: found. False: not there. None: cannot tell."""
        if not rule.look:
            return None
        fill = lambda v: args.get(v[1:]) if isinstance(v, str) and v.startswith("$") else v  # noqa: E731
        try:
            reply = await self._call(rule.look["tool"], {k: fill(v) for k, v in rule.look.get("arguments", {}).items()})
            if reply.is_error:
                return None
            data = reply.structured_content
            if data is None:
                data = [json.loads(c.text) for c in reply.content if isinstance(c, TextContent)] or None
        except (NotSent, NoReply, ValueError):
            return None
        if data is None:
            return None
        wanted = {k: fill(v) for k, v in rule.look["match"].items()}
        return any(all(k in r and _equal(r[k], v) for k, v in wanted.items()) for r in _records(data))

    async def _find_out(self, rule: Rule, row: dict, why: str, wait: float) -> bool | None:
        """Wait until a slow request has had time to land, look, and write down the answer."""
        await anyio.sleep(max(0, wait))
        found = await self._happened(rule, row["args"])
        state = {True: "done", False: "failed", None: "unknown"}[found]
        text = say("Done. The reply was lost, but the record was found in the real system.").model_dump_json() if found else None
        await self._finish(row["id"], state, f"{why}; looked in the real system: {state}", text)
        return found

    async def call(self, tool: str, args: dict) -> CallToolResult:
        with tracer.start_as_current_span("gate.call") as span:
            span.set_attribute("gate.tool", tool)
            if tool in self.config.reads:
                span.set_attribute("gate.outcome", "read")
                try:
                    return await self._call(tool, args)
                except (NotSent, NoReply) as exc:
                    return say(f"The read failed ({exc}). It is safe to try again.", True)
            if tool not in self.config.writes:
                span.set_attribute("gate.outcome", "blocked")
                return say(f"'{tool}' is not listed in the gate's settings, so it was not run.", True)
            # An agent that gives up waiting must not leave the ledger half written.
            with anyio.CancelScope(shield=True):
                outcome, result = await self._write(tool, args)
            span.set_attribute("gate.outcome", outcome)
            return result

    async def _write(self, tool: str, args: dict) -> tuple[str, CallToolResult]:
        rule = self.config.writes[tool]
        if missing := [n for n in rule.same if args.get(n) in (None, "")]:
            return "refused", say(f"Not run. These details are required: {', '.join(missing)}.", True)
        same = [str(float(v)) if isinstance(v, int | float) else str(v).strip() for v in (args[n] for n in rule.same)]
        key = hashlib.sha256(json.dumps([tool, same]).encode()).hexdigest()
        lease = 3 * self.config.timeout + self.config.settle + 5
        claim = partial(anyio.to_thread.run_sync, self.ledger.claim, key, tool, args, rule.needs_person(args), lease)

        verdict, row = await claim()
        if verdict == "check":
            wait = row["sent_at"] + self.config.timeout + self.config.settle - time.time()
            found = await self._find_out(rule, row, "an earlier attempt had no clear end", wait)
            if found is None:
                return "unknown", self._unknown(row)
            verdict, row = await claim()                          # now "done", or free to send
        number, changed = row["id"], "" if row["args"] == args else " The details you sent now are different and were ignored."
        if verdict == "done":
            old = CallToolResult.model_validate_json(row["result"]) if row["result"] else say("A person confirmed this was done.")
            note = TextContent(type="text", text=f"Already done earlier, so it was not repeated.{changed}")
            return "already done", old.model_copy(update={"content": [note, *old.content]})
        if verdict == "waiting":
            return "waiting", say(f"NOT done yet. A person must approve action {number}. Tell the user, and do not try another way.{changed}")
        if verdict == "rejected":
            return "rejected", say(f"NOT done. A person rejected action {number}. Do not try again.", True)
        if verdict != "send":
            return "busy", say("The same action is already running. Ask again in a moment; it will not run twice.", True)

        try:
            result = await self._call(tool, row["args"])
            if not result.is_error:
                await self._finish(number, "done", "reply received", result.model_dump_json())
                return "done", result
            why = "the tool returned an error"
        except NotSent as exc:
            await self._finish(number, "failed", f"could not connect: {exc}")
            return "not sent", say("NOT done. The system could not be reached. It is safe to try again.", True)
        except NoReply as exc:
            why, result = f"no reply: {exc}", None
        # Counted from giving up, not from sending: the request may have arrived at the last moment.
        found = await self._find_out(rule, row, why, self.config.settle)
        if found:
            return "found", say("Done. The reply was lost, but the record was found in the real system.")
        if found is None:
            return "unknown", self._unknown(row)
        return "not done", result or say("NOT done. No reply came and no record was found. It is safe to try again.", True)

    def _unknown(self, row: dict) -> CallToolResult:
        return say(f"UNKNOWN. Action {row['id']} may or may not have happened, and it could not be checked. "
                   "Do not try again another way. Tell the user a person must look.", True)

    async def tools(self) -> ListToolsResult:
        async with self._client() as client:
            tools, cursor = [], None
            while True:
                page = await client.list_tools(cursor=cursor)
                tools += page.tools
                if not (cursor := page.next_cursor):
                    break
        shown = [t if t.name in self.config.reads else t.model_copy(update={"output_schema": None})   # the gate may answer in its own words
                 for t in tools if t.name in self.config.writes or t.name in self.config.reads]
        return ListToolsResult(tools=shown)

    def server(self) -> Server:
        async def on_list_tools(_ctx, _params):
            return await self.tools()

        async def on_call_tool(_ctx, params):
            return await self.call(params.name, params.arguments or {})

        @asynccontextmanager
        async def lifespan(_server):
            if isinstance(self.config.upstream, StdioServerParameters) and not self._open:
                # ponytail: if that server dies, calls end as "unknown" until the gate is restarted. Reconnect here if it matters.
                async with Client(self.config.upstream) as self._open:
                    await check()
                    yield {}
                self._open = None
            else:
                await check()
                yield {}

        async def check():
            names = {t.name for t in (await self.tools()).tools}
            if absent := {*self.config.writes, *self.config.reads} - names:
                raise ValueError(f"the settings name tools the server does not have: {sorted(absent)}")

        return Server("neverpaytwice", on_list_tools=on_list_tools, on_call_tool=on_call_tool, lifespan=lifespan)
