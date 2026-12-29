# NeverPayTwice

**Your AI agent paid an invoice. The reply got lost. It tried again. Now the supplier has been paid twice.**

NeverPayTwice sits between an AI agent and the system it acts on. When a reply goes missing, it does not guess and it does not blindly retry. It looks in the real system to see whether the action happened.

```
agent  ->  NeverPayTwice  ->  accounting system
           1. same payment as before?   give the earlier answer
           2. too large?                wait for a person
           3. no reply?                 look it up, then decide
```

It speaks MCP on both sides, so the agent and the tool server need no code changes.

## See it happen

```sh
pip install git+https://github.com/SrimanvasVeludandi/neverpaytwice
neverpaytwice demo      # a smaller version of the table below: no key, no setup
```

The same impatient client pays 100 invoices. The first try fails in one of four ways, or not at all:

| What went wrong on the first try | No gate | Remembers, cannot look | NeverPayTwice |
|---|---|---|---|
| none | all paid once | all paid once | all paid once |
| reply lost | **20 paid more than once** | all paid once | all paid once |
| request lost | all paid once | 20 not paid | all paid once |
| error after saving | **20 paid more than once** | all paid once | all paid once |
| slow save | **20 paid more than once** | all paid once | all paid once |
| **Payments made for invoices already paid** | 60 | 0 | 0 |
| Left for a person to sort out | 0 | 80 | 0 |

"Remembers, cannot look" is the common fix: keep a record and refuse a repeat. It never pays twice, but after a lost reply it cannot tell "paid" from "not paid".

The failures are ones I wrote, in equal shares, against a pretend accounting system. The table shows what each approach does when they happen, not how often they happen in real life.

## Why not just use idempotency keys?

If the system you call supports them, use them. Many do not: older accounting and ERP software, email, internal tools. I met this problem while syncing online orders into desktop accounting software, where a repeated request could create a second invoice. What worked was checking the books before every retry. This project makes that idea reusable for AI agents.

## Set it up

```yaml
upstream: {command: python, args: [my_tool_server.py]}    # or a URL
timeout: 10                            # seconds to wait for a reply
settle: 2                              # then wait this long before believing "not found"
reads: [find_payments]                 # passed straight through
writes:                                # anything not listed is blocked
  pay_invoice:
    same: [invoice]                    # same invoice = same payment
    approve_over: {amount: 50000}      # larger ones wait for a person
    look:                              # how to find out whether it happened
      tool: find_payments
      arguments: {invoice: $invoice}
      match: {invoice: $invoice, amount: $amount}
```

Point your agent at `neverpaytwice run gate.yaml` as its MCP server. Then:

```sh
neverpaytwice list          # every action and how it ended
neverpaytwice approve 2     # let a waiting payment go
neverpaytwice log           # full history, which the database refuses to edit
```

To run it with a dashboard of traces: `NEVERPAYTWICE_KEY=<16+ characters> docker compose up --build`. Kubernetes files are in [`k8s/`](k8s).

## What is tested

| When this happens | Result |
|---|---|
| The reply is lost, the request is lost, the tool errors after saving, or it saves late | Paid once |
| 20 identical requests at the same moment | Paid once |
| The gate crashes right after sending | After restart it checks the books, then answers |
| The agent hangs up while waiting | The gate still finishes its record |
| The agent changes the amount after approval | Approval no longer counts, a person is asked again |
| There is no way to look it up | It stops and asks a person, and never retries |

## Limits

- **`settle` is a judgement.** If a payment takes longer than `settle` to appear in the books, the gate can believe it did not happen, and a retry pays twice. Set it above the slowest save you have seen. A test in this repo shows this failure on purpose.
- **You decide what "the same" means.** With `same: [invoice]`, a second part-payment on one invoice is treated as a repeat. Add a field, such as the instalment number, if that is normal for you.
- The lookup must return the record it is asked for. If results come in pages and the match is on page two, the gate will miss it.
- It protects only actions that go through it. An agent with another route to the same system can still act.
- An agent that can run commands on the same machine could approve its own request. Keep the ledger where it cannot reach.
- One gate per ledger file. The ledger stores the details of each action, so protect it.

Built with AI coding tools. MIT licence.
