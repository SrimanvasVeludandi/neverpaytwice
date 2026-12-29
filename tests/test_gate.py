import asyncio
import sys
import time

import anyio
import pytest
import yaml
from mcp import Client, StdioServerParameters

from neverpaytwice.gate import Config, Gate, Rule
from neverpaytwice.oldbooks import FAULTS, OldBooks

LOOK = dict(tool="find_payments", arguments={"invoice": "$invoice"}, match={"invoice": "$invoice", "amount": "$amount"})
PAY = dict(invoice="INV-1", amount=49000)


@pytest.fixture
def make(tmp_path):
    def build(rule=None, fault=None, slow=0.4, **settings):
        books = OldBooks(delay=2, slow=slow)
        if fault:
            books.faults["INV-1"] = fault
        config = dict(timeout=0.3, settle=0.6) | settings
        rule = rule or Rule(same=["invoice"], look=LOOK)
        return books, Gate(Config(books.server, {"pay_invoice": rule}, ["find_payments"], str(tmp_path / "l.db"), **config))
    return build


def text(result):
    return " ".join(c.text for c in result.content)


def retry(gate, args=PAY, times=3):
    async def go():
        for _ in range(times):
            result = await gate.call("pay_invoice", args)
            if not result.is_error:
                break
        return result
    return asyncio.run(go())


@pytest.mark.parametrize("fault", FAULTS)
def test_every_fault_ends_with_exactly_one_payment(make, fault):
    books, gate = make(fault=fault)
    assert not retry(gate).is_error
    time.sleep(0.6)                                         # let a late save land
    assert len(books.payments) == 1
    assert "Already done" in text(retry(gate)) and len(books.payments) == 1


def test_known_limit_a_save_slower_than_settle_is_paid_twice(make):
    books, gate = make(fault="slow save", slow=1.5)
    retry(gate)
    time.sleep(1)
    assert len(books.payments) == 2


def test_twenty_callers_at_once_pay_once(make):
    books, gate = make()

    async def go():
        return await asyncio.gather(*(gate.call("pay_invoice", PAY) for _ in range(20)))
    asyncio.run(go())
    assert len(books.payments) == 1


def test_gate_crash_after_sending(make, monkeypatch):
    books, gate = make()

    async def dies(tool, args):
        books.payments.append(dict(payment=1, invoice=args["invoice"], amount=args["amount"]))
        raise KeyboardInterrupt
    with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
        m.setattr(gate, "_call", dies)
        asyncio.run(gate.call("pay_invoice", PAY))
    again = Gate(gate.config)                               # a new process reading the same file
    assert "already running" in text(asyncio.run(again.call("pay_invoice", PAY)))
    with again.ledger._db() as db:
        db.execute("UPDATE actions SET lease_until = 0")    # time passes
    assert "Already done" in text(asyncio.run(again.call("pay_invoice", PAY)))
    assert len(books.payments) == 1


def test_agent_that_hangs_up_does_not_stop_the_record(make):
    books, gate = make(fault="reply lost")

    async def go():
        with anyio.move_on_after(0.1) as scope:             # how the MCP server cancels a call when its client goes away
            await gate.call("pay_invoice", PAY)
        assert scope.cancel_called
        return await gate.call("pay_invoice", PAY)
    assert "Already done" in text(asyncio.run(go())) and len(books.payments) == 1


def test_without_a_way_to_look_it_stops_and_waits_for_a_person(make):
    books, gate = make(rule=Rule(same=["invoice"]), fault="reply lost")
    assert "UNKNOWN" in text(retry(gate)) and len(books.payments) == 1
    gate.ledger.decide(1, "done")
    assert "Already done" in text(retry(gate)) and len(books.payments) == 1


def test_large_payment_waits_and_the_approved_details_are_the_ones_paid(make):
    books, gate = make(rule=Rule(same=["invoice"], look=LOOK, approve_over={"amount": 50000}))
    assert "NOT done yet" in text(retry(gate, dict(invoice="INV-1", amount=90000)))
    assert books.payments == []
    gate.ledger.decide(1, "approve")
    result = retry(gate, dict(invoice="INV-1", amount=99999))   # the agent changes the amount after approval
    assert not result.is_error and [p["amount"] for p in books.payments] == []
    assert "NOT done yet" in text(result)


def test_rejected_stays_rejected(make):
    books, gate = make(rule=Rule(same=["invoice"], approve="always"))
    retry(gate)
    gate.ledger.decide(1, "reject")
    assert "rejected" in text(retry(gate)) and books.payments == []
    with pytest.raises(ValueError):
        gate.ledger.decide(1, "approve")


@pytest.mark.parametrize("amount,person", [(50000, False), (50001, True), ("a lot", True), (None, True), (float("nan"), True)])
def test_who_needs_a_person(amount, person):
    assert Rule(same=["invoice"], approve_over={"amount": 50000}).needs_person(dict(amount=amount)) is person


def test_unlisted_tools_and_missing_details_are_refused(make):
    books, gate = make()
    assert asyncio.run(gate.call("delete_everything", {})).is_error
    assert "required" in text(asyncio.run(gate.call("pay_invoice", dict(amount=5)))) and books.payments == []


def test_history_cannot_be_edited(make):
    _, gate = make()
    retry(gate)
    assert [e["what"] for e in gate.ledger.events()] == ["asked", "sent", "done"]
    for sql in ("UPDATE events SET what = 'x'", "DELETE FROM events"):
        with pytest.raises(Exception, match="append-only"), gate.ledger._db() as db:
            db.execute(sql)


def test_works_as_a_real_mcp_server(make):
    books, gate = make(fault="reply lost")

    async def go():
        async with Client(gate.server()) as agent:
            names = {t.name for t in (await agent.list_tools()).tools}
            first = await agent.call_tool("pay_invoice", PAY)
            second = await agent.call_tool("pay_invoice", PAY)
            found = await agent.call_tool("find_payments", {"invoice": "INV-1"})
        return names, first, second, found
    names, first, second, found = asyncio.run(go())
    assert names == {"pay_invoice", "find_payments"}
    assert "found in the real system" in text(first) and "Already done" in text(second)
    assert len(books.payments) == 1 and found.structured_content


def test_the_way_people_run_it(tmp_path):
    """agent -> gate command -> tool server command, all separate programs, with a restart in between"""
    books = "from neverpaytwice.oldbooks import OldBooks; OldBooks().server.run()"
    settings = dict(upstream=dict(command=sys.executable, args=["-c", books]), ledger=str(tmp_path / "l.db"), reads=["find_payments"],
                    writes=dict(pay_invoice=dict(same=["invoice"], look=LOOK)))
    (tmp_path / "gate.yaml").write_text(yaml.safe_dump(settings))
    start = ["-c", "from neverpaytwice.cli import main; main()", "run", str(tmp_path / "gate.yaml")]
    gate = StdioServerParameters(command=sys.executable, args=start)

    async def pay():
        async with Client(gate) as agent:
            return text(await agent.call_tool("pay_invoice", PAY))
    assert "Already done" not in asyncio.run(pay())
    assert "Already done" in asyncio.run(pay())
