# Is it safe to run CrossTrace on my agent?

Short answer: it is safe if you point it at a **test account, a sandbox or throwaway data**. It is not safe on live keys or real records, because
your agent's own tools really run.

## What is replayed and what really runs

| Part | In `record` | In `test` and `check` |
|---|---|---|
| The model's replies | a real model answers once (your key) | replayed from the recording, offline, no key |
| Your agent's own code and tools | run for real | run for real, many times, with faults |
| MCP tools behind `crosstrace mcp-wrap` | run for real | answered from the recording; the real server is not started or called |
| Anything else your agent calls (databases, other APIs) | runs for real | runs for real |

So a `test` run of an agent whose only tools are behind the MCP wrapper causes no side effect. Any tool that is **not** behind the wrapper still runs,
and an agent that writes to a database or calls an API will do that on every trial.

## Things that do real work, only when you ask

- `crosstrace test --real-tools` (or `[mcp] real = true`) runs the real MCP servers for the lost-reply trials, so a retried write really reaches the server.
- `crosstrace api-proxy` and `--readback` send the writes to the API you point them at. **The writes really happen.**
- `--live` sends an agent's re-prompt to the real model provider with your own key. It spends money, and is capped by `--live-max-calls`.

Use a test account or a sandbox for all three. For Shopify, use a development store.

## Before you run it

1. Use test credentials. Never put a live key or real customer data in the environment the agent runs in.
2. Check what the agent's tools can reach. If one of them can send an email or move money, give it a sandbox.
3. Remember that recordings can contain prompts, model answers, and anything your tools returned. Look at a recording before you commit it, and do not
   commit recordings made with real data or real keys.

## What it cannot tell you

- A `DUPLICATE` verdict counts calls **sent**, not changes made. A server that removes repeats by key can look like a duplicate in replay; check the real
  data before quoting it.
- Some verdicts are "review", which means a guess, not a measured failure. Only measured results fail a build.
- The faults are synthetic. They show what your agent does when a reply or call breaks the way the fault breaks it, not how often your network does.
- CrossTrace is early software (v0.3) and has not been tested on anyone's production agent.

Found a wrong verdict? That is the most useful thing you can report: https://github.com/mac146/crosstrace/issues
