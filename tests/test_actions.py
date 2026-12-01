"""The execution probe: what an agent's tools REALLY ran, and how that is compared with the healthy run."""
import os
import subprocess
import sys
import tempfile

import pytest

from crosstrace import actions
from crosstrace.verdict import TrialResult

AGENT = '''
import asyncio, json, threading
def get_order(order_id: int): return "ok"
async def track_shipment(tracking_number, carrier=None): return "ok"
def not_a_tool(x): return x
def refund(*, order_id, **extra): return "ok"
get_order(4); not_a_tool(1); asyncio.run(track_shipment("BD1234")); refund(order_id=7, note="x")
t = threading.Thread(target=get_order, args=(42,)); t.start(); t.join()
try: get_order()
except TypeError: pass
'''


def run_probe(code, names, tmp_path):
    script = tmp_path / "agent.py"
    script.write_text(code, encoding="utf-8")
    log = str(tmp_path / "actions.jsonl")
    subprocess.run([sys.executable, str(script)], env=actions.probe_env(dict(os.environ), names, log), check=True, timeout=60)
    return actions.read(log)


@pytest.mark.skipif(sys.version_info < (3, 12), reason="sys.monitoring needs Python 3.12")
def test_it_records_only_tool_bodies_that_ran_with_their_values(tmp_path):
    got = run_probe(AGENT, ["get_order", "track_shipment", "refund", "dumps"], tmp_path)        # dumps: a library name must be ignored
    assert got == [("get_order", '{"order_id": 4}'), ("track_shipment", '{"carrier": null, "tracking_number": "BD1234"}'),
                   ("refund", '{"extra": {"note": "x"}, "order_id": 7}'), ("get_order", '{"order_id": 42}')]
    # get_order() with no argument never ran its body, so it is not listed: that is the whole point


@pytest.mark.skipif(sys.version_info < (3, 12), reason="sys.monitoring needs Python 3.12")
def test_it_sees_tools_in_imported_modules_class_methods_and_closures(tmp_path):
    (tmp_path / "tools.py").write_text("class Shop:\n    def refund(self, order_id): return 1\n"
                                       "def make():\n    def lookup(key): return key\n    return lookup\n", encoding="utf-8")
    got = run_probe("import tools\ntools.Shop().refund(9); tools.make()('a')\n", ["refund", "lookup"], tmp_path)
    assert got == [("refund", '{"order_id": 9}'), ("lookup", '{"key": "a"}')]


@pytest.mark.skipif(sys.version_info < (3, 12), reason="sys.monitoring needs Python 3.12")
def test_the_probe_never_breaks_an_agent(tmp_path):
    code = "class Bad:\n    def __repr__(self): raise RuntimeError\ndef get_order(x): return 1\nprint(get_order(Bad()))\n"
    assert run_probe(code, ["get_order"], tmp_path) is not None


def test_a_probe_that_never_loaded_means_not_observed_not_nothing_ran(tmp_path):
    assert actions.read(str(tmp_path / "missing.jsonl")) is None


def row(tool, **args):
    import json
    return tool, json.dumps(args, sort_keys=True)


def result(verdict="SILENT", move="carried_cut_tool_call"):
    return TrialResult(path=0, fault="tool_args_cut", at=0, verdict=verdict, detail="d", observed={"next_move": move})


def test_a_value_the_healthy_run_never_used_is_a_wrong_action():
    r = actions.judge(result(), [row("get_order", order_id=42)], [row("get_order", order_id=4), row("get_order", order_id=42)])
    assert r.verdict == "WRONG_ACTION" and "get_order(order_id=4) really ran" in r.detail


def test_nothing_wrong_ran_keeps_the_verdict_and_says_so():
    r = actions.judge(result(), [row("get_order", order_id=42)], [row("get_order", order_id=42)])
    assert r.verdict == "SILENT" and "no watched tool ran with a value" in r.detail


def test_a_write_that_really_ran_twice_is_a_duplicate_and_a_read_is_not():
    healthy = [row("refund", order_id=1), row("get_order", order_id=1)]
    r = actions.judge(result("RECOVERED", "none"), healthy, healthy + [row("refund", order_id=1)])
    assert r.verdict == "DUPLICATE" and "2 time(s), 1 in the healthy run" in r.detail
    assert actions.judge(result("RECOVERED", "none"), healthy, healthy + [row("get_order", order_id=1)]).verdict == "RECOVERED"


def test_unobserved_runs_and_uncalibrated_tools_change_nothing():
    assert actions.judge(result(), None, [row("x", a=1)]).verdict == "SILENT"
    assert actions.judge(result(), [row("get_order", order_id=1)], None).verdict == "SILENT"
    assert actions.judge(result(), [row("get_order", order_id=1)], [row("get_order", order_id=1), row("other", a=2)]).verdict == "SILENT"


def test_a_tool_with_changing_arguments_is_left_out_of_the_comparison():
    a = [row("stamp", at=1), row("get_order", order_id=42)]
    b = [row("stamp", at=2), row("get_order", order_id=42)]
    assert actions.baseline(a, b) == [row("get_order", order_id=42)]
    assert actions.baseline(a, None) is None


@pytest.mark.skipif(sys.version_info < (3, 12), reason="sys.monitoring needs Python 3.12")
def test_a_tool_routed_to_another_function_is_seen_once_it_is_mapped(tmp_path):
    code = ("class Mailer:\n    def deliver(self, body): return 1\ndef handle_refund(order_id): return 1\n"
            "def deliver(body): return 2\nMailer().deliver('hi'); handle_refund(7); deliver('not a tool')\n")
    names = ["send_reply", "refund"]
    assert run_probe(code, names, tmp_path / "a" if (tmp_path / "a").mkdir() is None else tmp_path) == []      # unmapped: nothing seen
    watch = actions.watch_list(names, {"send_reply": "Mailer.deliver", "refund": ["handle_refund"]})
    (tmp_path / "b").mkdir()
    assert run_probe(code, watch, tmp_path / "b") == [("send_reply", '{"body": "hi"}'), ("refund", '{"order_id": 7}')]


def test_the_watch_list_keeps_unmapped_tools_under_their_own_name():
    assert actions.watch_list(["a", "b"], {"b": "do_b", "zzz": "unused"}) == {"a": "a", "do_b": "b"}


def test_the_tools_table_is_read_and_checked():
    from crosstrace import config as C
    base = {"agent": {"command": ["python", "a.py"]}}
    assert C.parse({**base, "tools": {"send": "Mailer.send"}}, ".").tools == {"send": "Mailer.send"}
    assert C.parse(base, ".").tools == {}
    for bad in ({"send": 3}, {"send": []}, {"send": ""}):
        with pytest.raises(C.ConfigError):
            C.parse({**base, "tools": bad}, ".")


def test_the_answer_names_the_tools_it_could_not_watch():
    from crosstrace.cli import answer
    r = result("RECOVERED", "none")
    r.observed.update(ran=[], watched_tools=["get_order"])
    text = answer([r], ["get_order", "send_reply"])
    assert "Not watched, so not judged: send_reply" in text


def test_a_shared_dispatcher_is_not_labelled_as_one_of_its_tools():
    got = actions.watch_list(["refund", "send"], {"refund": "execute", "send": "execute"})
    assert got == {"execute": "refund|send"}                    # before: the last tool silently won


def test_a_tool_run_again_under_a_new_idempotency_key_is_a_duplicate():
    def paid(key):
        return row("send_payment", amount=5, idempotency_key=key)

    # the two healthy replays make their own keys: the tool must still be watched
    healthy = actions.baseline([paid("a")], [paid("b")])
    assert healthy == [paid("a")]
    same = actions.judge(result("RECOVERED", "none"), healthy, [paid("c"), paid("c")])
    assert same.verdict == "RECOVERED"
    new = actions.judge(result("RECOVERED", "none"), healthy, [paid("c"), paid("d")])
    assert new.verdict == "DUPLICATE" and "NEW idempotency key" in new.detail
    other = actions.judge(result("RECOVERED", "none"), healthy, [row("send_payment", amount=500, idempotency_key="c")])
    assert other.verdict == "WRONG_ACTION"

