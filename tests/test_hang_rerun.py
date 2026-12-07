"""A HANG is only reported after the same trial also runs past twice the budget (a busy machine must not turn a recovery into a HANG)."""
from crosstrace import runner
from crosstrace.config import FaultSpec
from crosstrace.verdict import TrialResult


def _run(monkeypatch, verdicts):
    budgets, out = [], list(verdicts)

    def fake_trial(spec, rec, f, k, timeout_s=None, **kw):
        budgets.append(timeout_s)
        return TrialResult(path=0, fault=f.name, at=k, verdict=out.pop(0), detail="d")

    monkeypatch.setattr(runner, "trial", fake_trial)
    res = runner.run_planned(lambda pi: None, [None], [(0, FaultSpec("server_error"), 0)], timeout_s=60.0)
    return res[0], budgets


def test_slow_machine_rerun_replaces_the_hang(monkeypatch):
    r, budgets = _run(monkeypatch, ["HANG", "RECOVERED"])
    assert budgets == [60.0, 120.0]
    assert r.verdict == "RECOVERED" and "machine was slow" in r.detail and r.fault == "server_error"


def test_a_real_hang_is_confirmed(monkeypatch):
    r, budgets = _run(monkeypatch, ["HANG", "HANG"])
    assert budgets == [60.0, 120.0]
    assert r.verdict == "HANG" and "confirmed by a rerun with a 120 s budget" in r.detail


def test_no_rerun_without_a_hang(monkeypatch):
    r, budgets = _run(monkeypatch, ["SILENT"])
    assert budgets == [60.0] and r.verdict == "SILENT"
