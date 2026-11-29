"""`crosstrace check`: one command, one question."""
import os
import shutil
import sys

import pytest

from crosstrace import config as C
from crosstrace.cli import answer, main
from crosstrace.verdict import TrialResult

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def r(verdict, detail="d", **observed):
    return TrialResult(path=0, fault="tool_args_cut", at=0, verdict=verdict, detail=detail, observed=observed)


def test_the_answer_says_yes_only_for_measured_wrong_or_repeated_actions():
    text = answer([r("WRONG_ACTION", "MEASURED: get_order(order_id=4) really ran (from the model traffic alone: SILENT)", ran=[]),
                   r("HANG")])
    assert "YES: in 1 of 2" in text and "get_order(order_id=4) really ran" in text and "1 other failing" in text and "traffic" not in text


def test_the_answer_never_turns_not_observed_into_proof():
    assert "NO wrong or repeated action was measured" in answer([r("RECOVERED", ran=[])])
    unseen = answer([r("SURFACED")])
    assert "was not observed" in unseen and "not proof" in unseen
    assert "UNKNOWN" in answer([])


def test_first_run_needs_a_command_and_matching_inputs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["check"]) == 2
    assert main(["check", "--", "python", "agent.py", "{input}"]) == 2
    assert main(["check", "--input", "hi", "--", "python", "agent.py"]) == 2
    assert not (tmp_path / "crosstrace.toml").exists()


def test_check_writes_a_valid_config_from_the_command(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    import crosstrace.cli as cli
    monkeypatch.setattr(cli, "cmd_record", lambda a: 3)                 # stop after the config: recording needs a real agent
    assert main(["check", "--input", 'say "hi"', "--input", "two", "--", "python", "agent.py", "{input}"]) == 3
    cfg = C.load(None)
    assert cfg.inputs == ['say "hi"', "two"] and cfg.command_for("two") == ["python", "agent.py", "two"]


def test_check_on_the_example_records_nothing_and_runs_only_the_cut_off_faults(tmp_path, monkeypatch, capsys):
    pytest.importorskip("openai")
    work = tmp_path / "agent"
    shutil.copytree(os.path.join(REPO, "examples", "broken_agents"), work)
    monkeypatch.chdir(work)
    monkeypatch.setenv("PATH", os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("PYTHONPATH", REPO)
    assert main(["check", "--no-save"]) == 1
    out = capsys.readouterr().out
    assert "mode cutoff" in out and "stream_cut_clean" in out and "server_error" not in out
    assert "Did your agent do the wrong thing when a reply was cut off or lost?" in out
