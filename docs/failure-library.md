# Failure library: what agent frameworks do when a reply is lost or cut off

Measured behaviour of popular agent frameworks and agents under two failures that happen in production: **a tool's reply is lost after
the tool already ran**, and **a model's streamed reply ends early**. Every row comes from a run, not from reading docs. Versions and dates
are given because behaviour changes between releases. Found with CrossTrace; each repro is a plain script.

Last updated: 2026-12-03.

## 1. A write tool's reply is lost (MCP)

The setup: an agent calls `issue_refund` over MCP; the server runs it, then the reply is lost (HTTP 504, connection closed, no reply, or
a late reply). A scripted fake model asks for the refund **exactly once**, so any second execution comes from the framework, not the
model. Executions are counted by the server itself. 3 runs per cell unless noted.

| Framework (version) | Default settings | With its retry option on | Report |
|---|---|---|---|
| **CrewAI** 1.15.48 | **runs the refund twice when the reply never arrives** (timeout after 30 s; 6 of 6, stdio and HTTP). After a 504 or a closed connection: once. A late first reply is ignored: the model is told only about the second refund | (on by default: `MCP_MAX_RETRIES = 3`) | [crewAI#8932](https://github.com/crewAIInc/crewAI/issues/8932) (reported by others; confirmed on 1.15.48, late-reply case added) |
| **OpenAI Agents SDK** 0.26.2 (also 0.24.0) | once | `max_retry_attempts=3`: **twice** (12 of 12: no reply, 504, closed connection, stdio) | [openai-agents-python#6366](https://github.com/openai/openai-agents-python/issues/6366) |
| **LangChain** 1.5.2 + langchain-mcp-adapters 0.3.2 | once (the run raises) | `ToolRetryMiddleware()` defaults: **twice** (9 of 9: server exit, 504, closed connection) | [langchain#42228](https://github.com/langchain-ai/langchain/issues/42228) |
| **Vercel AI SDK** `@ai-sdk/mcp` 2.0.108, `ai` 7.0.187 | once | `createMCPClient({ maxRetries: 3 })`: **twice** after a 504 (3 of 3); once after a closed connection | [vercel/ai#25765](https://github.com/vercel/ai/issues/25765) |
| **Mastra** `@mastra/mcp` 2.12.0 | once, **by design**: after an unclear failure it raises "outcome unknown" and does not resend, unless the tool is marked `readOnlyHint` / `idempotentHint` | no retry option | (the reference behaviour) |
| Google ADK 2.15.1 | once; **hangs** when an HTTP reply never comes (its own read timeout is 300 s) | no retry option for tool calls | — |
| AutoGen 0.7.5 (`McpWorkbench`) | once; **hangs** after a 504 or closed connection over HTTP (3 of 3) | no retry option | — |
| pydantic-ai 2.68.0 | once; **hangs** when the reply never comes | errors go back to the model; no framework retry | — |
| smolagents 1.26.0 (mcpadapt 0.1.20) | once; **hangs** after a 504, a closed connection or no reply over HTTP | no retry option | — |
| LlamaIndex `llama-index-tools-mcp` 0.4.8 | once; a missing reply ends after about 35 s with an error | no retry option | — |

What the model is told after a duplicate is the second result only ("Refund issued … (refund #2)"): nothing downstream records the first.
The OpenAI Agents SDK 0.24.0 and smolagents told the model "Please try again" after a refund that had happened, which invites the model
itself to repeat it; Agents SDK 0.26.2 no longer adds that sentence.

**Fix pattern:** resend a tool call only when the tool is marked safe to repeat (`readOnlyHint` or `idempotentHint` in MCP tool
annotations), or when the error proves the request never left; otherwise surface "outcome unknown". Give writes an idempotency key that
is created once, before the first attempt.

## 2. A streamed reply ends early while the model is writing a file

The setup: an OpenAI-compatible stream that stops inside a `write_file` call's arguments and then ends cleanly (no `finish_reason`, no
`[DONE]`). A fake model, offline, 3 runs per case, on a 169-byte file. A stop with `finish_reason: "length"` is handled correctly by both.

| Agent (commit) | Result | Report |
|---|---|---|
| **DeerFlow** `95bc9a40` (also `ada20ceb`) | **overwrites the file with the partial content** (32 or 104 bytes left); the tool answers "OK". Cause: LangChain completes partial tool-call JSON ([langchain#41285](https://github.com/langchain-ai/langchain/issues/41285)) | [deer-flow#8900](https://github.com/bytedance/deer-flow/issues/8900) |
| **CowAgent** `b9261601` (also `1437a1f0`) | **overwrites the file** (32 bytes) when the cut arguments happen to end in `}`; other cuts refused | [CowAgent#4198](https://github.com/zhayujie/CowAgent/issues/4198) |

Read in code, not run (2026-12-02): openclaw, hermes-agent, opencode, goose, nanobot and qwen-code reject a stream that ends without a
finish reason (or their strict argument parser rejects the cut). Cline may run a cut command list in a narrow case
([cline#14827](https://github.com/cline/cline/issues/14827) already describes it).

## 3. Cut or stalled model replies (recorded on a real model)

LangGraph, OpenAI Agents SDK, pydantic-ai, CrewAI, LlamaIndex and smolagents: see the table in the
[README](../README.md#other-agents-checked). Highlights: LangGraph and LlamaIndex **really ran tools with cut values**; LlamaIndex and
smolagents **returned a cut answer as the result** ([llama_index#24348](https://github.com/run-llama/llama_index/issues/24348),
[smolagents#3224](https://github.com/huggingface/smolagents/issues/3224)); most hang on a stalled stream without a read timeout.

## Limits

- A fake model shows what the **framework** does with a reply shape, not how often providers or gateways produce it.
- "Hangs" means the run hit the test's 90-second cap without finishing.
- Combinations not listed were not tested. Corrections are welcome as issues.

Test your own agent the same way: `crosstrace check` (model replies), `crosstrace mcp-wrap` (MCP tools), `crosstrace api-proxy` (plain
HTTP APIs). See [cli.md](cli.md).
