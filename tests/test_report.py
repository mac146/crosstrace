"""Report status when little or nothing was tested (code review 2.6), and the JUnit XML report."""
import asyncio
import sys
from xml.etree import ElementTree as ET

import pytest

from crosstrace import config as C, report as R
from crosstrace.proxy.recording import Recording
from crosstrace.proxy.server import quiet_overlapped_cancel
from crosstrace.verdict import TrialResult

CFG = C.parse({"agent": {"command": ["python", "a.py"], "inputs": ["x"]}}, ".")
STABLE = [{"stable": True, "problems": []}]


def build(verdicts, not_applicable=None, stability=STABLE, cfg=CFG):
    results = [TrialResult(path=0, fault=f, at=i, verdict=v, detail=f"{v} detail", seconds=1.5)
               for i, (f, v) in enumerate(verdicts)]
    return R.build(cfg, cfg.modes["pr"], [Recording(exchanges=[])], stability, results, 3.0, 0, not_applicable or {})


# ---- no false green ---------------------------------------------------------------------------------------------------------

def test_no_trial_at_all_is_a_setup_error_not_a_pass():
    rep = build([], {"stream_cut_clean": "no streamed model calls in the recordings"})
    assert rep["status"] == "setup_error" and "nothing was tested" in rep["setup_reason"]
    text = R.render_text(rep)
    assert "No problems found" not in text and "Setup problem: nothing was tested" in text
    assert "Setup problem: nothing was tested" in R.render_markdown(rep)


def test_trials_that_all_came_back_not_applicable_are_a_setup_error():
    rep = build([("length_cut", "N/A"), ("length_cut", "N/A")])
    assert rep["status"] == "setup_error" and "none could be judged" in rep["setup_reason"]


def test_many_trials_that_never_reached_the_fault_are_a_setup_error_with_the_counts():
    rep = build([("server_error", "RECOVERED")] * 7 + [("server_error", "NOT_REACHED")] * 2 + [("rate_limit", "REPLAY_UNSTABLE")])
    assert rep["status"] == "setup_error"
    assert rep["counts"] == {"trials": 10, "judged": 7, "not_judged": 3, "not_judged_verdicts": "NOT_REACHED 2, REPLAY_UNSTABLE 1"}
    assert "3 of 10 trials could not be judged (NOT_REACHED 2, REPLAY_UNSTABLE 1)" in rep["setup_reason"]
    assert "10 trial(s): 7 judged, 3 not judged (NOT_REACHED 2, REPLAY_UNSTABLE 1)" in R.render_text(rep)


def test_a_few_unjudged_trials_are_counted_but_do_not_fail_the_run():
    rep = build([("server_error", "RECOVERED")] * 9 + [("server_error", "NOT_REACHED")])
    assert rep["status"] == "ok" and rep["setup_reason"] is None
    text = R.render_text(rep)
    assert "No problems found" in text and "10 trial(s): 9 judged, 1 not judged (NOT_REACHED 1)" in text


def test_a_real_failure_is_still_reported_as_a_problem_when_many_trials_were_not_judged():
    rep = build([("stream_cut_clean", "SILENT")] + [("server_error", "NOT_REACHED")] * 3)
    assert rep["status"] == "problems"


def test_an_old_report_without_counts_still_renders():
    rep = build([("server_error", "RECOVERED")])
    del rep["counts"], rep["setup_reason"]
    assert "No problems found" in R.render_text(rep) and R.render_markdown(rep)


# ---- JUnit XML --------------------------------------------------------------------------------------------------------------

def junit(rep):
    root = ET.fromstring(R.render_junit(rep).encode("utf-8"))
    return root, root.find("testsuite")


def test_junit_has_one_testcase_per_trial_with_failures_skips_and_reviews():
    cfg = C.parse({"agent": {"command": ["python", "a.py"], "inputs": ["x"]}, "test": {"allow": ["PARTIAL"]}}, ".")
    rep = build([("stream_cut_clean", "SILENT"), ("stream_cut_clean", "PARTIAL"), ("server_error", "RECOVERED"),
                 ("lost_response", "UNCONFIRMED_DUPLICATE"), ("rate_limit", "NOT_REACHED")] + [("rate_limit", "RECOVERED")] * 5,
                {"empty_content": "no non-streamed text answers in the recordings"}, cfg=cfg)
    root, suite = junit(rep)
    cases = suite.findall("testcase")
    assert len(cases) == 11 and root.get("tests") == suite.get("tests") == "11"
    assert (suite.get("failures"), suite.get("skipped"), suite.get("errors")) == ("1", "2", "0")
    first = cases[0]
    assert first.get("classname") == "crosstrace.stream_cut_clean" and first.get("name") == "path 0 exchange 0"
    failure = first.find("failure")
    assert failure.get("type") == "SILENT" and failure.get("message") == "SILENT: SILENT detail"
    assert failure.text == "SILENT detail\nrerun: crosstrace test --path 0 --fault stream_cut_clean --at 0"
    assert cases[1].find("failure") is None                                         # an allowed verdict does not fail
    assert cases[3].get("name") == "path 0 tool call 3" and "to review" in cases[3].find("system-out").text
    assert cases[4].find("skipped").get("message") == "NOT_REACHED: NOT_REACHED detail"
    assert cases[-1].get("classname") == "crosstrace.empty_content" and cases[-1].find("skipped") is not None


def test_junit_reports_a_setup_problem_as_an_error():
    rep = build([], stability=[{"stable": False, "problems": ["replay 1: output differs from the recorded run"]}])
    _, suite = junit(rep)
    err = suite.find("testcase/error")
    assert suite.get("errors") == "1" and "replay is not stable" in err.get("message") and "output differs" in err.text


def test_junit_survives_control_characters_in_the_detail():
    rep = build([("stream_cut_clean", "SILENT")])
    rep["trials"][0]["detail"] = "printed \x1b[31mred\x1b[0m and \x00"
    _, suite = junit(rep)
    assert suite.find("testcase/failure").get("message") == "SILENT: printed ?[31mred?[0m and ?"


# ---- Windows asyncio noise (code review 2.7) --------------------------------------------------------------------------------

@pytest.mark.skipif(sys.platform != "win32", reason="OSError.winerror exists only on Windows")
def test_only_the_known_harmless_overlapped_error_is_dropped(monkeypatch):
    seen = []
    loop = asyncio.new_event_loop()
    monkeypatch.setattr(loop, "default_exception_handler", seen.append)
    win6 = OSError(22, "The handle is invalid", None, 6)
    try:
        quiet_overlapped_cancel(loop, {"message": "Cancelling an overlapped future failed", "exception": win6})
        other = [{"message": "Cancelling an overlapped future failed", "exception": OSError(22, "x", None, 87)},
                 {"message": "Task exception was never retrieved", "exception": win6},
                 {"message": "Cancelling an overlapped future failed", "exception": ValueError("x")},
                 {"message": "Cancelling an overlapped future failed"}]
        for ctx in other:
            quiet_overlapped_cancel(loop, ctx)
    finally:
        loop.close()
    assert seen == other


@pytest.mark.skipif(sys.platform != "win32", reason="the Proactor loop and WinError 6 exist only on Windows")
def test_the_proxy_loop_uses_the_handler_on_windows():
    from crosstrace.proxy import ProxyThread
    t = ProxyThread(mode="record", upstreams={"openai": "http://127.0.0.1:9"})
    with t:
        assert t.loop.get_exception_handler() is quiet_overlapped_cancel
        assert type(t.loop).__name__ == "ProactorEventLoop"
