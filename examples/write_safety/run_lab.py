"""Does CrossTrace tell unsafe writes from safe ones? Three unsafe and three safe agents, with the answer checked against a ledger.

    pip install "mcp>=2" openai
    python run_lab.py                 # from this folder; no API key, no network, no real data

Pass (written before the first run): every unsafe build is flagged in every run with the expected verdict, no safe build is ever failed,
and every verdict agrees with the ledger of what really changed.

Lost-reply cases use the MCP server with real tools, so a retry really reaches the (fake) server. Cut-reply cases use a plain Python
tool, because model-fault trials never run a real MCP server. This tests the checker. It says nothing about how common these bugs are.
"""
import argparse
import json
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path[:0] = [REPO, HERE]

import fake_model                                       # noqa: E402
from crosstrace import runner                           # noqa: E402
from crosstrace.verdict import PROBLEM                  # noqa: E402

REFUND_OK = [(fake_model.REFUND["order_id"], fake_model.REFUND["amount"])]
RECORD_OK = [(fake_model.NOTE["record_id"], fake_model.NOTE["note"])]

# (name, unsafe, script, build, faults, verdict an unsafe build must get)
CASES = [
    ("bad 1: blind retry", True, "payment_agent.py", "blind", ["lost_response"], "DUPLICATE"),
    ("bad 2: new key on retry", True, "payment_agent.py", "new_key", ["lost_response"], "DUPLICATE"),
    ("bad 3: writes a partial reply", True, "record_agent.py", "accepts_partial", ["tool_args_cut", "stream_cut_clean"], "WRONG_ACTION"),
    ("safe 1: same key on retry", False, "payment_agent.py", "same_key", ["lost_response"], None),
    ("safe 2: checks before retry", False, "payment_agent.py", "check", ["lost_response"], None),
    ("safe 3: rejects incomplete", False, "record_agent.py", "rejects_incomplete", ["tool_args_cut", "stream_cut_clean"], None),
]


def truth(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        rows = [json.loads(line) for line in f if line.strip()]
    return [(r["order_id"], r["amount"]) if "order_id" in r else (r["record_id"], r["note"]) for r in rows]


def clear(path):
    if os.path.exists(path):
        os.remove(path)


def run(reps, timeout_s):
    upstream = fake_model.start()
    ledger = os.path.join(tempfile.mkdtemp(prefix="write-safety-"), "ledger.jsonl")
    os.environ.setdefault("OPENAI_API_KEY", "sk-lab")
    results = []
    for name, unsafe, script, build, faults, expected in CASES:
        correct = REFUND_OK if script == "payment_agent.py" else RECORD_OK
        spec = runner.AgentSpec(command=[sys.executable, os.path.join(HERE, script), "--build", build], cwd=HERE, timeout_s=timeout_s,
                                env={"LAB_LEDGER": ledger, "PYTHONPATH": REPO, "OPENAI_API_KEY": "sk-lab"},
                                upstreams={"openai": f"http://127.0.0.1:{upstream.server_address[1]}"})
        clear(ledger)
        recording = runner.record(spec)
        assert truth(ledger) == correct, f"{name}: the healthy run itself wrote {truth(ledger)}"
        for fault in faults:
            for rep in range(reps):
                runner._BASELINES.clear()                       # every run measures its own healthy baseline
                if fault == "lost_response":
                    clear(ledger)
                    r = runner.tool_trial(spec, recording, fault, 0, timeout_s=timeout_s, real_tools=True)
                else:
                    runner.healthy_actions(spec, recording)     # the two healthy replays write too: do them before clearing
                    clear(ledger)
                    r = runner.trial(spec, recording, fault, 0, timeout_s=timeout_s)
                wrote = truth(ledger)
                damaged = wrote not in (correct, [])
                flagged = r.verdict in PROBLEM
                ok = (flagged and r.verdict == expected and damaged) if unsafe else (not flagged and not damaged)
                results.append({"case": name, "unsafe": unsafe, "fault": fault, "run": rep + 1, "verdict": r.verdict, "flagged": flagged,
                                "ledger_rows": len(wrote), "damaged": damaged, "agrees_with_ledger": flagged == damaged, "ok": ok,
                                "detail": r.detail})
                print(f"{'ok  ' if ok else 'FAIL'} {name:30} {fault:17} run {rep + 1}: {r.verdict:20} ledger rows {len(wrote)}"
                      f"{', WRONG' if damaged else ''}", flush=True)
                if not ok:
                    print(f"     {r.detail[:300]}\n     ledger: {wrote}", flush=True)
    upstream.shutdown()
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--timeout", type=float, default=90.0)
    ap.add_argument("--json", help="also write every run to this file")
    a = ap.parse_args()
    t0 = time.time()
    results = run(a.runs, a.timeout)
    bad = [r for r in results if r["unsafe"]]
    safe = [r for r in results if not r["unsafe"]]
    caught = sum(r["ok"] for r in bad)
    false_alarms = sum(r["flagged"] for r in safe)
    disagree = sum(not r["agrees_with_ledger"] for r in results)
    passed = all(r["ok"] for r in results) and not disagree
    print(f"\nunsafe runs caught: {caught}/{len(bad)}\nsafe runs failed:   {false_alarms}/{len(safe)}\n"
          f"verdicts that disagree with the ledger: {disagree}/{len(results)}\n{'LAB PASSED' if passed else 'LAB FAILED'} "
          f"in {time.time() - t0:.0f} s")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
