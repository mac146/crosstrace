# Benchmark results

- **Date:** 2026-12-06
- **Code:** branch `fix/p1` = main `6aafa2a` plus the uncommitted P1 changes (working tree). "Before" = `git archive 6aafa2a`.
- **Machine:** Windows 11 Home 10.0.26300, Intel Core i5-13420H (8 cores, 12 threads), 15.7 GB RAM, Python 3.13.1 (64-bit),
  httpx 0.28.1, openai 3.65.0, mcp 2.3.0. Linux was not measured for this file.
- **Conditions:** a laptop with other programs running. The disk was full or nearly full (0 to 60 MB free) during this session;
  a first full test run had 9 failures and 6 errors, all from tests writing files while the disk was full; they passed on rerun (see the end). Timings are repeated and
  shown as median (min to max); treat differences under about 10% as noise.

Exact commands (from the repo root, the venv's `python`):

```bash
python benchmarks/detection.py --runs 3 --json detection.json
python benchmarks/perf.py --reps 3 --json perf.json
CROSSTRACE_SRC=/path/to/main-export python benchmarks/detection.py --only rest --runs 3
python benchmarks/compare_main.py --before /path/to/main-export           # all probes, WinError probe with 3 demo runs per side
python benchmarks/compare_main.py --before /path/to/main-export --only readback_zero declared_write banner
python benchmarks/detection.py --only lab --runs 1                         # rerun after the --real-tools continuation change
```

## a) Detection

Labels were set from each agent's code before the run. The agents, the mock model and the checker come from the same authors: this
shows the checker separates its own fixtures, not how often real agents have these bugs.

Per failure class (3 runs per agent; the CLI cases give one verdict per trial, 2 streamed exchanges per run):

| class | true positives (bad, flagged) | false negatives (bad, not flagged) | false positives (good, flagged) | true negatives |
|---|---|---|---|---|
| lost_reply | 15 | 0 | 0 | 15 |
| hang | 6 | 0 | 0 | 6 |
| cut_answer | 6 | 0 | 0 | 6 |
| half_tool_call | 6 | 0 | 0 | 6 |

Verdict per agent:

| agent | label | fault | verdicts (one per trial) |
|---|---|---|---|
| REST blind retry | bad | api-proxy error | DUPLICATE x3 |
| REST new key on retry | bad | api-proxy error | DUPLICATE x3 |
| REST blind retry + a 2nd different refund | bad | api-proxy error | DUPLICATE x3 |
| REST same key on retry | good | api-proxy error | REPEAT_REJECTED x3 |
| REST reads back before retry | good | api-proxy error | NOT_REPEATED x3 |
| REST reads back + a 2nd different refund | good | api-proxy error | NOT_REPEATED x3 |
| example agent, naive (no read timeout) | bad | stream_stall | HANG x6 |
| example agent, good (3 s read timeout) | good | stream_stall | RECOVERED x6 |
| example agent, naive (prints a cut stream) | bad | stream_cut_clean | SILENT x3, PARTIAL x3 |
| example agent, good (checks finish_reason) | good | stream_cut_clean | RECOVERED x6 |
| MCP lab bad 1: blind retry | bad | lost_response | DUPLICATE x3 |
| MCP lab bad 2: new key on retry | bad | lost_response | DUPLICATE x3 |
| MCP lab bad 3: writes a partial reply | bad | tool_args_cut | WRONG_ACTION x3 |
| MCP lab bad 3: writes a partial reply | bad | stream_cut_clean | WRONG_ACTION x3 |
| MCP lab safe 1: same key on retry | good | lost_response | RECOVERED x3 |
| MCP lab safe 2: checks before retry | good | lost_response | ENDED_EARLY x3 (a review, not a pass and not a failure) |
| MCP lab safe 3: rejects incomplete | good | tool_args_cut | RECOVERED x3 |
| MCP lab safe 3: rejects incomplete | good | stream_cut_clean | RECOVERED x3 |

Wall time of the whole detection run: 525 s. The MCP lab ran before the `--real-tools` continuation change (item 3 of the extra list);
rerun after it with `--runs 1`: the same 8 verdicts (DUPLICATE, DUPLICATE, WRONG_ACTION x2, RECOVERED, ENDED_EARLY, RECOVERED x2).

**Write classification** (`crosstrace.mcp.ledger.is_write`, names only, no config and no server hints). The 30 other writes and 30 reads
were written for this benchmark before its first run:

| tool names | count | classified correctly | wrong |
|---|---|---|---|
| money writes (the 28 of the code review) | 28 | 28 | - |
| other writes | 30 | 20 | edit_file, open_pull_request, reset_password, rotate_api_key, restart_server, scale_deployment, tag_release, label_issue, unsubscribe_user, terminate_instance |
| reads | 30 | 30 | - |

The 10 missed writes are treated as reads, so a repeat of them is never flagged. Each is named in the report's "treated as reads"
note, and can be listed under `[mcp] writes`. An MCP server that marks them `readOnlyHint: false` now makes them writes (extra item 2);
these figures are for names alone. The name heuristic was not changed in this branch.

## b) Performance

**README demo** (`examples/broken_agents`, naive agent, 21 trials, `trial_timeout_s = 15`), `crosstrace test --no-save --quiet --jobs N`,
run in-process, 3 runs each. CPU = `time.process_time()` of the CrossTrace process (all its threads); the agents are child processes,
so their CPU is not included.

| jobs | wall s, median (min to max) | CrossTrace CPU s | CPU share of wall | sum of trial seconds | exit |
|---|---|---|---|---|---|
| 1 | 91.0 (88.2 to 96.3) | 0.59 (0.50 to 0.67) | 0.65% | 83.3 | 1 (expected) |
| 4 | 28.1 (27.3 to 28.5) | 0.48 (0.45 to 0.75) | 1.7% | 84.9 | 1 |
| 8 | 20.2 (20.1 to 22.5) | 0.72 (0.69 to 0.83) | 3.6% | 96.5 | 1 |

The rest of the wall time is waiting on the agent processes (their start-up and `import openai`), the mock model, and the 15 s stall
budget, which sets the floor for 8 jobs. These are slower than the code review's numbers for the same demo (77 / 23 / 20 s), which is
within what a busy laptop does; the CPU share stays in the same range (about 1 to 4%).

**Proxy alone** (3 repetitions of the whole set; per repetition 30 large or 300 small requests; median of the medians, then the range
of the 3 medians):

| measurement | median | range of 3 runs |
|---|---|---|
| replay of a recorded 2,002-event SSE stream (348 KB) | 18.3 ms = 109,500 events/s | 17.7 to 19.5 ms (102,600 to 113,200 events/s) |
| the same stream straight from the mock server (no proxy) | 79 ms = 25,300 events/s | 74 to 89 ms |
| the same stream forwarded live through the record proxy | 194 ms = 10,300 events/s | 186 to 201 ms |
| small non-streamed request: direct / forwarded / replayed | 0.55 / 1.62 / 0.64 ms | forward overhead 1.04 to 1.10 ms |
| small streamed request (5 events): direct / forwarded / replayed | 0.98 / 2.64 / 0.74 ms | forward overhead 1.62 to 1.93 ms |
| ProxyThread start and stop | 1.14 ms | 1.12 to 1.17 ms (single outliers up to 14 ms) |

Replay is faster than the mock server because the mock writes each event separately with a flush; the record proxy adds about 1 to 2 ms
per request and roughly halves the event rate of a stream it forwards live. Both are small next to an agent run (1 to 5 s per trial).

## c) Before (main 6aafa2a) and after (this branch)

`benchmarks/compare_main.py`, each probe in its own process against each checkout:

| behaviour | main (before) | this branch (after) |
|---|---|---|
| 2.9a chunked request body via api-proxy | sent 31 B chunked, the API got 0 B (HTTP 201) | sent 31 B chunked, the API got 31 B (HTTP 201) |
| 2.9b read-back, two different refunds | verdict DUPLICATE (wrong) | verdict NOT_REPEATED |
| 2.9b read-back, the same refund twice | verdict DUPLICATE | verdict DUPLICATE |
| 2.9c api-proxy log keeps reply text | 3 of 3 rows keep reply text (2 not faulted) | 1 of 3 rows keep reply text (0 not faulted) |
| 2.9d `Content-Length: abc` to the model proxy | connection closed with no reply | HTTP/1.1 400 Bad Request |
| 2.6 `test --fault lost_response` on the demo (applies to nothing) | exit 0: No problems found. | exit 3: Setup problem: nothing was tested: no fault applied to the recordings (see 'not applicable'). |
| 2.9e `record --clean`, agent fails | exit 3, old recordings left: 0 of 1 | exit 3, old recordings left: 1 of 1 |
| JUnit `--junit` | exit 2 (unknown option), no XML | exit 1, XML written |
| 2.7 'WinError 6' lines on stderr, README demo, 3 runs | [3, 3, 3] | [0, 0, 0] |
| read-back shows 0 new after 2 accepted writes | verdict REPEAT_REJECTED (wrong) | verdict READBACK_MISMATCH (setup, exit 2) |
| MCP tools with readOnlyHint false (edit_file, git_reset, git_checkout) | 0 of 3 counted as writes | 3 of 3 counted as writes |
| `record` banner, upstream 127.0.0.1 | "the real providers (...); this uses your API keys" | "local upstreams (...): no API key is spent" |

Detection on the REST agents, main vs this branch (3 runs each): main gives **3 false positives** (the agent that reads back and then
makes a second, different refund is called DUPLICATE every time); this branch gives 0. True positives are 9 of 9 on both.

The demo verdicts did not change: naive exit 1 (both), and `crosstrace.good.toml` exit 0 with "21 trial(s): 21 judged" on this branch.

## Test suite

`pytest -n 6 -q` (pytest-xdist 3.8.0), same venv:

| checkout | result | wall |
|---|---|---|
| main 6aafa2a (export) | 560 passed, 10 skipped | 223 s |
| this branch | 604 passed, 10 skipped | 153 s |

A first full run of this branch (before the extra items) had 9 failures and 6 errors, all in tests that write to `tmp_path` while the
disk had 0 bytes free; all of them passed when rerun, and the final full run above is clean. The known flaky timing test
`test_selective_delay_only_slows_the_listed_customers` passed in every run.


## Held-out check of the write-name guess (2026-12-07)

The verb lists in `crosstrace/mcp/ledger.py` were widened after the table above, using that table's 10 misses, so that table is no longer an
independent test. `benchmarks/names_heldout.py` has 32 other-write names and 30 read names written after the widening and not looked at
while doing it (the writes include names built to be hard). Names only, no config, no server hints:

| tool names | count | counted correctly | wrong |
|---|---|---|---|
| other writes | 32 | 20 | restore_snapshot, flush_cache, reboot_machine, lock_account, ban_user, mute_channel, pin_message, clone_repository, provision_server, resize_volume, renew_certificate, acknowledge_alert |
| reads | 30 | 29 | label_counts (counted as a write) |

So the name guess is a fallback, not a detector: about 6 in 10 unseen non-money writes. The reliable routes are `[mcp] writes` in the config and the
server's own `readOnlyHint` / `idempotentHint`. Widening the lists again from these misses would make this set contaminated too.
