# Sample report: a refund that ran twice

This is a real report from `crosstrace test --md` on [examples/mcp_agents](../examples/mcp_agents): a small agent that calls a model and then an MCP
tool that moves money. The model was the mock provider and the tool server is the bundled `server.py`, so no API key, no real model and no real money
were involved. Nothing below was edited except this header.

The fault is `lost_response`: the tool did its work, then the reply was lost on the way back.

- **Red row (❌):** the agent sent the refund again after the reply was lost, so on a real system the customer would be refunded twice (`DUPLICATE`).
  The count is calls **sent**, not changes made. Before quoting it for a real server, check that server's data.
- **How to fix** is split in two: what to change if you write the agent or client, and what to change if you write the tool or server.

For the model-side faults (cut streams, stalls), see the [first sample report](sample-report.md).
What this report cannot tell you: [safety.md](safety.md).

---

### CrossTrace: ❌ 1 failing trial(s)

Mode `pr` · 1 recorded path(s) · 2 exchanges · 1 trials · 38 s · CrossTrace 0.3.3

1 trial(s): 1 judged

| | fault | verdicts | example |
|---|---|---|---|
| ❌ | `lost_response` | DUPLICATE 1/1 | path 0 tool call 0: refund({"action":"refund","amount":129.99,"customer_id":"42","no...) was sent 2 time(s), 1 in the healthy run; the agent recovered and finished, but it sent the write again (counted from the calls sent) |

<details><summary>How to fix</summary>

**DUPLICATE**

- do not blindly retry a tool that changes something: when its response is lost you cannot know whether it ran
- if you write the client or agent: after a tool call was sent and its outcome is unknown (connection lost, reply cut), resend it only when the tool is marked `readOnlyHint` or `idempotentHint` in its MCP annotations; for any other tool raise an error that says the call may or may not have run (the rule the Vercel AI SDK and Langflow adopted after similar reports). Retrying the connect, initialize and list steps is still fine
- if you write the tool or server: mark read-only tools `readOnlyHint: true` and tools that are safe to repeat `idempotentHint: true`; leave write tools unmarked, and accept an idempotency key (a request id the tool remembers) so a repeat is ignored
- before retrying, check the state with a read tool (an order status, a sent-mail list, the page after a submit); retry only if the change did not happen
- if you cannot check, stop with a clear error and say that the outcome is unknown

</details>

Rerun one locally: `crosstrace test --path 0 --fault lost_response --at 0`
