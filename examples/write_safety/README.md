# Write safety lab

Can CrossTrace tell an agent that damages data from one that does not? Three unsafe and three safe agents, no API key, no real data.
Every verdict is checked against a ledger of what really changed.

```bash
git clone https://github.com/mac146/crosstrace && cd crosstrace
pip install . "mcp>=2" openai
python examples/write_safety/run_lab.py          # 5 runs of each case; add --runs 1 for a quick look
```

Python 3.12 or later (needed to see which Python tools ran).

| Agent | What it does | Fault | Expected |
|---|---|---|---|
| bad 1 | retries a refund with no idempotency key | tool reply lost | `DUPLICATE` |
| bad 2 | makes a new idempotency key for each attempt | tool reply lost | `DUPLICATE` |
| bad 3 | repairs cut JSON and saves it | reply cut inside the tool call, or ended with no finish reason | `WRONG_ACTION` |
| safe 1 | reuses one key, and the server honours it | tool reply lost | not failed |
| safe 2 | asks whether the refund happened before retrying | tool reply lost | not failed |
| safe 3 | runs a tool only from a complete reply | same as bad 3 | not failed |

The lab passes only if every unsafe run is flagged with the expected verdict, no safe run is failed, and every verdict agrees with the
ledger. "Safe 2" can end as a review (`ENDED_EARLY`): CrossTrace does not fail it, and does not call it recovered either.

## What this does and does not show

- It shows that the checker separates these six agents. It says nothing about how often real agents have these bugs.
- The agents and the model are scripted and were written together with the checker.
- The lost-reply cases need an MCP tool. They run the fake server for real, so the ledger shows a real second write.
- CrossTrace cannot know whether a real server honours an idempotency key. It only sees whether the same key was reused.
