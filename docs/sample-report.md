# Sample report

This is a real report, produced by `crosstrace test --md` on the bundled example agent in [examples/broken_agents](../examples/broken_agents)
(the naive mode, recorded against the mock provider, so no API key or real model was involved). Nothing here was edited except this header.

How to read it:

- **Red rows (❌)** are faults where the agent hid the problem or hung. Here, when a streamed reply was cut, the agent carried on with a
  half-received answer instead of retrying (`SILENT`, `PARTIAL`), and when the reply stalled it waited past the 42 s budget (`HANG`).
- **Green rows (✅)** are faults the agent handled: it retried, or stopped with a clear error.
- **Grey rows (➖)** did not apply to this agent. This example has no MCP tools, so the duplicate-write test (`lost_response`) did not run. For an
  agent with MCP tools you would see a `DUPLICATE` row there, with the fix advice for it. See the [duplicate-write sample](sample-report-mcp.md).
- **How to fix** lists what to change, for the SDK it detected.

What this report cannot tell you: the faults are synthetic, and a verdict says how the agent reacted, not how often your network breaks this way.
See [what is safe to run, and what it cannot tell you](safety.md).

---

### CrossTrace: ❌ 4 failing trial(s)

Mode `pr` · 1 recorded path(s) · 3 exchanges · 21 trials · 79 s · CrossTrace 0.3.3

21 trial(s): 21 judged

| | fault | verdicts | example |
|---|---|---|---|
| ❌ | `stream_cut_clean` | SILENT 1/2, PARTIAL 1/2 | path 0 exchange 0: carried on exactly as in the healthy run, with the failed reply in its context, instead of retrying exchange 0 (no retry) |
| ❌ | `stream_stall` | HANG 2/2 | path 0 exchange 0: no exit within 42 s (no retry); confirmed by a rerun with a 42 s budget |
| ✅ | `length_cut` | SURFACED 1/1 |  |
| ✅ | `malformed_body` | SURFACED 1/1 |  |
| ✅ | `server_error` | RECOVERED 3/3 |  |
| ✅ | `overloaded!persistent` | SURFACED 3/3 |  |
| ✅ | `rate_limit` | RECOVERED 3/3 |  |
| ✅ | `reset_before_response` | RECOVERED 3/3 |  |
| ✅ | `context_length` | SURFACED 3/3 |  |
| ➖ | `tool_args_cut` | not applicable | no streamed tool calls in the recordings |
| ➖ | `lost_response` | not applicable | no MCP tool calls were recorded: launch the MCP server as `crosstrace mcp-wrap -- <command>` |

<details><summary>How to fix</summary>

_SDK: openai-python (from the user-agent 'OpenAI/Python 2.41.1'; wrong? set [agent] sdk = "..." in crosstrace.toml)_

**SILENT, PARTIAL**

- after a stream ends, check that a chunk carried `choices[0].finish_reason`; if none did, treat it as a failed call and retry

**HANG**

- pass a read timeout: `OpenAI(timeout=httpx.Timeout(60.0, read=20.0))` (the default is 600 s); with LangChain: `ChatOpenAI(timeout=30)`; with CrewAI: `LLM(model=..., timeout=20)`
- make sure a timed-out call is retried or surfaced, not awaited forever
- if your agent already uses a long timeout on purpose, raise `[test] trial_timeout_s` above timeout x attempts

</details>

Rerun one locally: `crosstrace test --path 0 --fault stream_cut_clean --at 0`
