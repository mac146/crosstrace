"""What the agent's tools really did in a trial, compared with the healthy run.

The probe (crosstrace/_probe) records executed tool functions inside a Python agent. Nothing here is inferred from model traffic. Two
rules keep a claim honest:
  * a tool is judged only if the probe saw it run in the HEALTHY replay (calibration): silence about any other tool means nothing;
  * a tool whose arguments differ between two healthy replays (timestamps, random ids) is left out.
"""
import json
import os
from collections import Counter

from crosstrace.mcp.ledger import carries_idempotency_key, is_write

PROBE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_probe")


def tool_names(recording):
    """The names of the tools the model was offered anywhere in the recording (chat completions, Responses and Anthropic shapes)."""
    names = set()
    for ex in recording.exchanges:
        for t in (ex.request or {}).get("tools") or []:
            if isinstance(t, dict):
                name = (t.get("function") or {}).get("name") or t.get("name")
                if name:
                    names.add(name)
    return sorted(names)


def watch_list(names, mapping=None):
    """{function: tool} for the probe. By default a tool is implemented by a function of the same name; `[tools]` in crosstrace.toml says
    otherwise for apps that route a tool name to another function (value: a function name or a qualified name such as "Shop.refund")."""
    mapping = mapping or {}
    out = {n: n for n in names if n not in mapping}
    shared = {}
    for tool in names:
        if tool in mapping:
            for function in [mapping[tool]] if isinstance(mapping[tool], str) else mapping[tool]:
                shared.setdefault(function, []).append(tool)
    for function, tools in shared.items():
        # one dispatcher for several tools: it cannot be labelled as any one of them (the recorded arguments say which it was)
        out[function] = tools[0] if len(tools) == 1 else "|".join(sorted(tools))
    return out


def probe_env(env, watch, log):
    """The agent's environment with the probe switched on. `watch`: {function: tool}, or a list of names that are both."""
    old = env.get("PYTHONPATH")
    return {**env, "PYTHONPATH": PROBE_DIR + (os.pathsep + old if old else ""), "CROSSTRACE_ACTIONS": log,
            "CROSSTRACE_TOOLS": json.dumps(watch if isinstance(watch, dict) else {n: n for n in watch})}


def read(log):
    """[(tool, args_json), ...] in execution order, or None when the probe never loaded (not Python 3.12+, or not a Python agent)."""
    if not log or not os.path.exists(log):
        return None
    ready, out = False, []
    with open(log, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                row = json.loads(line)
            except ValueError:
                continue                                    # a line cut by the agent being killed
            if row.get("ready"):
                ready = True
            elif "tool" in row:
                out.append((row["tool"], row["args"]))
    return out if ready else None


def baseline(first, second):
    """The healthy actions to compare with, from two healthy replays: only tools whose executions were identical in both."""
    if first is None or second is None:
        return None
    a, b = Counter(first), Counter(second)
    stable = {t for t, _ in a} - {t for t, _ in (a - b) + (b - a)}
    return [x for x in first if x[0] in stable]


def _show(key):
    tool, args = key
    try:
        inner = ", ".join(f"{k}={v!r}" for k, v in json.loads(args).items())
    except (ValueError, AttributeError):
        inner = args
    text = f"{tool}({inner})"
    return text if len(text) <= 120 else text[:117] + "..."


def judge(res, healthy, got, writes=(), reads=(), idempotent=()):
    """Add what was measured to a trial result. A tool that ran with values the healthy run never used is WRONG_ACTION; a write that ran
    more often than in the healthy run is DUPLICATE; otherwise the verdict stands and the result says what did and did not run."""
    if healthy is None or got is None or res.verdict in ("N/A", "NOT_REACHED", "REPLAY_UNSTABLE"):
        return res
    watched = {t for t, _ in healthy}
    res.observed["watched_tools"] = sorted(watched)
    if not watched:
        return res
    before, after = Counter(healthy), Counter(x for x in got if x[0] in watched)
    res.observed["ran"] = [_show(k) for k in after.elements()]
    wrong = [k for k in after if k not in before]
    repeated = [k for k in after if k in before and after[k] > before[k] and is_write(k[0], writes, reads) and k[0] not in idempotent
                and not carries_idempotency_key(k[1])]
    was = res.verdict
    if wrong:
        res.verdict = "WRONG_ACTION"
        res.detail = (f"MEASURED: {_show(wrong[0])} really ran; the healthy run never called it with these values "
                      f"(from the model traffic alone: {was}: {res.detail})")
    elif repeated and was != "DUPLICATE":
        k = repeated[0]
        res.verdict = "DUPLICATE"
        res.detail = f"MEASURED: {_show(k)} really ran {after[k]} time(s), {before[k]} in the healthy run (otherwise: {was})"
    elif res.observed.get("next_move") in ("carried_cut_tool_call", "refused_tool_call"):
        res.detail += " | MEASURED: no watched tool ran with a value the healthy run did not use"
    return res
