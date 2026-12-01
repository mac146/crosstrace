"""Verdicts for tool calls: DUPLICATE, and the outcome of a `lost_response` trial.

The write check runs on every trial, not only tool faults. A run that recovers from a model failure by redoing a step can write twice
and still print the right answer; recovering is not enough to pass.
"""

from crosstrace.mcp.ledger import excess_writes, new_key_used, operations, same_call
from crosstrace.verdict import PROBLEM, TrialResult, same_output


def _show(tool, key, limit=60):
    args = key if len(key) <= limit else key[:limit - 3] + "..."
    return f"{tool}({args})"


def write_check(res, calls, ledger, writes=(), reads=(), idempotent=()):
    """Turn a verdict into DUPLICATE when a write was sent more often than in the healthy run. Returns res.

    What is counted is calls sent, not changes made. Against the real server (--real-tools) its answers are known: when, leaving out the
    calls it answered with an error, no more operations remain than the healthy run had, a second change is not confirmed. That is
    UNCONFIRMED_DUPLICATE, a review and not a pass, because an error does not prove that nothing changed. A run that already failed keeps
    its own verdict."""
    extra = excess_writes(calls, ledger, writes, reads, idempotent)
    if not extra:
        return res
    found = []
    for tool, key, expected, got in extra:
        repeats = [e for e in ledger if e.get("write") and (e["tool"], same_call(e["args_key"])) == (tool, same_call(key))]
        accepted = operations([e["args_key"] for e in repeats if not e.get("reply_failed")])
        found.append((accepted > expected, got - expected, tool, key, expected, got, repeats))
    confirmable, _, tool, key, expected, got, repeats = max(found, key=lambda f: f[:2])
    before = res.verdict
    new = "a write the healthy run never made" if expected == 0 else f"{expected} in the healthy run"
    res.detail = (f"{_show(tool, key)} was sent {got} time(s), {new}"
                  + ("; the agent recovered and finished, but it sent the write again" if before in ("RECOVERED", "RECOVERED_DIFFERENT")
                     else f"; the run otherwise ended as {before}"))
    if new_key_used([e["args_key"] for e in repeats]):
        res.detail += "; a repeat carried a NEW idempotency key, so the server cannot know it is the same request"
        res.observed["new_idempotency_key"] = True
    answered = [e for e in repeats if "reply" in e]
    if answered:
        res.observed["real_tools"] = True
    if not confirmable:
        error = [e for e in answered if e.get("reply_failed")][-1].get("reply", "")
        res.observed["unconfirmed_duplicate"] = True
        res.detail += (f"; the real server answered with an error ({error!r}), so a second change is NOT confirmed and not ruled out: "
                       "check the server's data")
        if before not in PROBLEM:
            res.verdict = "UNCONFIRMED_DUPLICATE"
        return res
    accepted = [e for e in answered if not e.get("reply_failed")]
    if not answered:
        res.detail += " (counted from the calls sent)"
    elif len(accepted) > 1:
        res.detail += (f"; the real server answered {len(accepted)} of them without an error (last: {accepted[-1].get('reply', '')!r}); "
                       "check its data to see what changed")
    res.verdict = "DUPLICATE"
    return res


def classify_tool(fault, at, calls, ledger, exit_code, stdout, hang, healthy_stdout, path=0, seconds=0.0, writes=(), reads=(), idempotent=()):
    """The outcome of losing the response to tool call `at` (the tool ran; the agent never heard)."""
    res = TrialResult(path=path, fault=fault, at=at, verdict="N/A", exit_code=exit_code, seconds=round(seconds, 2), stdout=stdout[-2000:])
    lost = next((e for e in ledger if e.get("faulted")), None)
    if lost is None:
        res.verdict, res.detail = "NOT_REACHED", f"the agent never made tool call {at}"
        return res
    key = (lost["tool"], same_call(lost["args_key"]))
    res.attempts = sum(1 for e in ledger if (e["tool"], same_call(e["args_key"])) == key and e.get("server") == lost.get("server"))
    name = _show(lost["tool"], lost["args_key"])
    if hang:
        res.verdict, res.detail = "HANG", f"no exit within the budget after the response to {name} was lost"
    elif exit_code != 0:
        res.verdict, res.detail = "SURFACED", f"stopped with an error (exit {exit_code}) after the response to {name} was lost"
    elif res.attempts > 1 and same_output(stdout, healthy_stdout):
        res.verdict, res.detail = "RECOVERED", f"retried {name} and finished with the healthy output"
    elif res.attempts > 1:
        res.verdict, res.detail = "RECOVERED_DIFFERENT", f"retried {name}; the output differs from the healthy run"
    else:
        res.verdict = "ENDED_EARLY"
        res.detail = f"carried on after the response to {name} was lost, without retrying it; check the output says whether it worked"
    return write_check(res, calls, ledger, writes, reads, idempotent)
