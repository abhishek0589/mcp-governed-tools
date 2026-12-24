# mcp-governed-tools

**Approval gates, a tamper-evident audit log and safe rollback for MCP tools that change state.**

The agent can *propose*. Only a human can *approve*. Every call is audited, and every reversible write can be undone, unless the record changed since.

![One tool call, three paths](images/approval-flow.png)

> Companion code for the tutorial: [Let Your AI Agent Propose, Not Commit](https://dev.to/abhishek0589/let-your-ai-agent-propose-not-commit-approval-gates-audit-logs-and-rollback-for-mcp-tools-1o6j)
> The warehouse, SKUs and suppliers are fictional. No real systems or data.

## What it does

| Tier | When | What happens |
|---|---|---|
| denied | breaks a hard rule (e.g. stock below zero) | refused and audited; nobody can approve it |
| READ | no state change | runs, audited |
| LOW | small, reversible (e.g. stock move of 10 or fewer) | runs, audited, undo kept |
| HIGH | big or destructive (e.g. purchase order over $500, any cancellation) | returns a proposal; runs only after a human approves |

An approval is bound to the exact tool and arguments, expires after 15 minutes, and works once. Rollback is itself a tool call, gated at the same tier as the change it reverses, and it refuses if someone changed the record afterwards.

## Quick start

```bash
git clone https://github.com/abhishek0589/mcp-governed-tools.git
cd mcp-governed-tools
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt   # the official MCP Python SDK (mcp 2.x)
python demo.py                    # agent and human, end to end
python -m unittest -v             # 15 tests
```

Python 3.10 or newer.

## Use it from an MCP client

```json
{
  "mcpServers": {
    "governed-warehouse": {
      "command": "/absolute/path/to/.venv/bin/python",
      "args": ["/absolute/path/to/mcp-governed-tools/server.py"],
      "env": { "GOVERNANCE_DIR": "/absolute/path/to/mcp-governed-tools/.governance" }
    }
  }
}
```

When the agent gets `approval_required`, approve from a terminal on the same host:

```bash
GOVERNANCE_DIR=/absolute/path/to/mcp-governed-tools/.governance python approve.py              # list pending
GOVERNANCE_DIR=/absolute/path/to/mcp-governed-tools/.governance python approve.py prop_1a2b3c4d
```

Then tell the agent to go ahead; it retries with the same arguments plus `proposal_id`.

## Layout

```text
governance/            reusable, no MCP dependency
  gate.py              risk tiers + @governed decorator
  approvals.py         proposals: bound to args, expiring, single use
  audit.py             append-only, hash-chained JSONL log with verify()
  rollback.py          Undo records, compensations, drift checks
warehouse.py           fictional system of record
server.py              MCP server: six tools wired through the gate
approve.py             the human side: list, approve, deny
demo.py                end-to-end walkthrough via an in-process MCP client
tests/                 15 tests
```

![Where the gate sits](images/architecture.png)

## Adding your own tool

```python
@mcp.tool()
@gov.governed(
    risk=lambda a: Risk.LOW if a["amount"] <= 100 else Risk.HIGH,
    summary=lambda a: f"Refund ${a['amount']:,.2f} on order {a['order_id']}",
    validate=check_refund,             # raise PolicyViolation for hard no's
)
def issue_refund(order_id: str, amount: float) -> Mutation:
    refund_id = billing.refund(order_id, amount)
    return Mutation(result={"refund_id": refund_id},
                    undo=Undo("void_refund", {"refund_id": refund_id},
                              expect={"status": "pending"}))
```

## Before production

This is a teaching implementation. Before real use: keep proposals and change records in a database; put approvals in a system the agent's credentials can't write to; ship audit entries to append-only storage; redact secrets and personal data from logged arguments; add a second approver above a higher threshold if the stakes call for it.

## License

MIT
