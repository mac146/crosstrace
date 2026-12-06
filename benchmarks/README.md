# Benchmarks

Three scripts, all local: the mock model (`mockservices/`), the example agents (`examples/broken_agents`, `examples/write_safety`) and a
fake REST shop. No API key, no network. Results, with machine and commit: [RESULTS.md](RESULTS.md).

| script | what it measures |
|---|---|
| `detection.py` | Known-bad and known-good agents per failure class (lost reply, half-received tool call, hang on stall, cut answer printed as final): true positives, false negatives, false positives, and the verdict for each trial. Also write classification (`is_write`) over 28 money tool names, 30 other write names and 30 read names. |
| `perf.py` | Wall time of the README demo with 1, 4 and 8 jobs; CrossTrace's own CPU time against wall time; proxy SSE throughput; per-request overhead against a direct call; proxy start and stop. |
| `compare_main.py` | The behaviours this branch changes, on main and on this branch side by side. |

```bash
pip install -r requirements-dev.txt "mcp>=2" openai      # the MCP lab needs mcp and Python 3.12+
python benchmarks/detection.py --runs 3 --json detection.json
python benchmarks/perf.py --reps 3 --json perf.json
git archive 6aafa2a | tar -x -C /tmp/ct-main             # an export of main to compare with
python benchmarks/compare_main.py --before /tmp/ct-main
```

`CROSSTRACE_SRC=/path/to/checkout` makes `detection.py` and `perf.py` measure another checkout.

What these numbers do not show: the agents, the mock model and the checker were written by the same people, so the detection table
measures CrossTrace against its own fixtures, not how common these bugs are in real agents. Timings depend on the machine and on what
else runs on it; each is repeated and reported as median with min and max.
