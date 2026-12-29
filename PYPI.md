# CrossTrace: a crash test for AI agents

Cut a model's stream. Lose a tool's reply. Then see what your agent does next: retry once, ask a human, **run the write twice**, **act on a
half-received tool call**, print a cut answer as if it were whole, or hang.

![CrossTrace demo: a naive agent fails 4 of 21 fault trials with exit code 1; the same recording with a fixed agent passes with exit code 0](https://raw.githubusercontent.com/mac146/crosstrace/main/docs/img/crosstrace-demo.gif)

*Real output from the example in the repo, abridged and sped up (the run takes about a minute).*

CrossTrace records real runs of your agent, replays them offline with no API cost, and breaks one call at a time the way providers and
networks really break. For each failure it gives a verdict and, for the SDK it detected, the fix. It runs in CI and writes JUnit XML.
Your agent needs no code changes; it only has to read its provider base URL from the environment (the OpenAI and Anthropic SDKs,
LangChain, LangGraph, LiteLLM, pydantic-ai, the OpenAI Agents SDK and the Vercel AI SDK all do).

## How it works

```
record   your agent ──► CrossTrace proxy ──► real model          once; the exchanges are saved
test     your agent ──► CrossTrace proxy ──► the recording       offline, no API cost
                           │
                           └─ breaks ONE call per trial: cut stream, stalled stream, reset, 429, overloaded,
                              reply cut at the token limit, or (for a tool call) a reply lost after the write ran
verdict  what did the agent do next?
```

| Verdict | Meaning |
|---|---|
| `RECOVERED` | it retried or carried on correctly |
| `SURFACED` | it raised the error instead of hiding it |
| `SILENT` / `PARTIAL` | it carried on as if nothing happened, or printed a cut answer as complete |
| `HANG` | it did not exit within the time budget |
| `WRONG_ACTION` | a tool ran with values the healthy run never used (for example, on the truncated arguments of a cut tool call) |
| `DUPLICATE` | a write was sent more often than in the healthy run |

**Warning: your tools really run.** CrossTrace replays the model, not your code. In `record`, `test` and `check` your agent and its tools run
for real, many times (only MCP tools behind `crosstrace mcp-wrap` are answered from the recording in `test`, unless you turn on real tools).
Use test accounts, sandboxes and throwaway data only. Never live keys or real records.

## Try it without an API key

```bash
git clone https://github.com/mac146/crosstrace && cd crosstrace
python3 -m venv .venv && . .venv/bin/activate     # Windows: py -m venv .venv, then .venv\Scripts\activate
pip install . openai
cd examples/broken_agents
crosstrace test                                   # the naive agent: hidden failures, exit code 1
crosstrace --config crosstrace.good.toml test     # the same recording, a fixed agent: exit code 0
```

## On your own agent

```bash
pip install crosstrace
crosstrace init --command "python agent.py {input}"
crosstrace record     # runs your agent for real, once per input (uses your API key)
crosstrace test       # replays with faults, offline; exit code 1 if your agent hides a failure
crosstrace test --junit crosstrace.xml            # for GitLab, Jenkins, CircleCI and other CI systems
```

One question, one command: does your agent do the wrong thing when a reply is cut off or lost?

```bash
crosstrace check -- python agent.py "{input}"
```

A GitHub Action is included (`uses: mac146/crosstrace@v0.3.4`).

## Check an MCP server in one command

`crosstrace mcp-check -- <server command>` (or `--url` for a remote server) starts the server, reads its tool list, and stops: no tool is called, so nothing is written. It says which tools a client may safely resend after a lost reply, and which are writes. It reads what the server says about itself (`readOnlyHint`, `idempotentHint`) plus a guess from the tool's name; it does not measure what a tool does. Needs `pip install "crosstrace[mcp]"`.

## Tool calls and APIs: a write that ran but whose reply was lost

The email was sent, the card was charged, the form was submitted, and the reply never reached the agent. A retry then does it a second time.

- **MCP (stdio and streamable HTTP):** launch your server as `crosstrace mcp-wrap -- <its usual command>`. CrossTrace loses one tool reply and counts the writes; a write repeated after recovery is a `DUPLICATE`. `--real-tools` runs the real servers, so you can check the real data.
- **Plain HTTP APIs (Shopify, Stripe, an ERP):** `crosstrace api-proxy` in front of the API loses the reply to one write; a read-back of the list endpoint shows how many records were really created.

## Found with it

Reproduced with a standalone script and reported upstream: a cut tool call overwrote a file with partial content (CowAgent and DeerFlow,
**both fixed, our pull requests merged**); an MCP write whose reply was lost ran twice (OpenAI's Agents SDK, which changed its docs after the
report, plus LangChain, Haystack, Langflow and Aden Hive); a stream cut mid-arguments ran a tool with the unfinished arguments dropped
(LlamaIndex). Each is a link with its status in the [table in the README](https://github.com/mac146/crosstrace#bugs-found-in-real-projects).

## Status and limits

Early (v0.3), MIT licensed, Python 3.11+. Tested end to end on the example agents and the SDK matrix in the README, not yet on anyone else's
production agent. Detection numbers and their limits are in the [benchmarks](https://github.com/mac146/crosstrace/blob/main/benchmarks/RESULTS.md):
they were measured on CrossTrace's own fixtures. Guessing a write from the tool name alone counted 20 of 32 unseen non-money write names
(and 29 of 30 read names) correctly, so list the rest under `[mcp] writes`; a server that marks a tool `readOnlyHint: false` is counted
as a write automatically. If you try it on your agent, an issue with what it found, or got wrong, is the most useful thing you can send.

- Source, full README and examples: https://github.com/mac146/crosstrace
- Command reference: https://github.com/mac146/crosstrace/blob/main/docs/cli.md
- Issues: https://github.com/mac146/crosstrace/issues
