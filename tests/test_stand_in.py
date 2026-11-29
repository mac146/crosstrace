"""What runs because of CrossTrace's own stand-in reply is shown, never blamed on the agent."""
import json

from crosstrace import actions, runner
from crosstrace.verdict import TrialResult


def _log(tmp_path, rows):
    path = tmp_path / "a.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in [{"ready": True}] + rows))
    return str(path)


def _row(args, t):
    return {"tool": "create_order", "args": args, "t": t}


def _judge(got):
    res = TrialResult(path=0, fault="length_cut", at=1, verdict="SILENT", detail="d")
    return actions.judge(res, [("create_order", "{\"n\": 1}")], got)


def test_a_run_after_the_stand_in_is_not_a_wrong_action(tmp_path):
    got = actions.read(_log(tmp_path, [_row("{\"n\": 1}", 10.0), _row("{\"n\": 9}", 30.0)]), until=20.0)
    res = _judge(got)
    assert res.verdict == "SILENT" and "not judged: 1 watched execution" in res.detail
    assert res.observed["ran_after_stand_in"] == ["create_order(n=9)"]


def test_a_wrong_run_before_the_stand_in_is_still_caught(tmp_path):
    got = actions.read(_log(tmp_path, [_row("{\"n\": 9}", 10.0)]), until=20.0)
    assert _judge(got).verdict == "WRONG_ACTION"


def test_a_repeated_write_after_the_stand_in_is_not_a_duplicate(tmp_path):
    got = actions.read(_log(tmp_path, [_row("{\"n\": 1}", 10.0), _row("{\"n\": 1}", 30.0)]), until=20.0)
    assert _judge(got).verdict == "SILENT"


def test_without_a_stand_in_everything_counts(tmp_path):
    got = actions.read(_log(tmp_path, [_row("{\"n\": 1}", 10.0), _row("{\"n\": 1}", 30.0)]))
    assert _judge(got).verdict == "DUPLICATE"


def test_only_stand_in_replies_start_the_clock():
    live = [{"how": "in_order", "t": 1.0}, {"how": "continued", "live": True, "t": 2.0}]
    assert actions.stand_in_since(live) is None
    assert actions.stand_in_since(live + [{"how": "continued", "t": 3.0}]) == 3.0


def test_mcp_calls_after_the_stand_in_are_left_out():
    ledger = [{"tool": "send", "t": 1.0}, {"tool": "send", "t": 5.0}]
    assert runner._own_calls(ledger, [{"how": "continued", "t": 3.0}]) == ledger[:1]
    assert runner._own_calls(ledger, [{"how": "in_order", "t": 3.0}]) == ledger
