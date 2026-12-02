"""Single-agent baseline: same knowledge as the agents, runs end to end with the fake LLM, fair comparison."""

import dataclasses
import json
from datetime import datetime, timedelta, timezone

from eval.baseline_single_agent import (KNOWLEDGE, NAME, TOOLS, Answer, comparison, comparison_markdown,
                                        investigate, section, system_prompt)
from eval.scoring import score
from responder.agents.common import load_prompt
from responder.config import Settings
from responder.llm import FakeLLM
from responder.schemas import Alert


def test_baseline_has_every_analysis_tool_but_no_report_writer():
    names = {t.name for t in TOOLS}
    assert len(names) == 13 and "write_report" not in names
    assert {"zscore_anomaly", "error_pattern_summary", "git_diff", "health_check", "dependency_graph"} <= names


def test_prompt_contains_the_agents_knowledge_word_for_word():
    prompt = system_prompt()
    for agent, heading, _ in KNOWLEDGE:
        assert section(load_prompt(agent), heading) in prompt
    assert prompt.count("# Output") == 1          # only the baseline's own output format, none of the agents'
    assert "histogram_quantile(0.95, sum by (le, service, route)" in prompt  # standard check A
    assert "slow_query, with root_cause_service \"postgres\"" in prompt     # a taxonomy rule from the tuning


def test_section_stops_at_the_next_heading():
    text = "# A\none\n# B\ntwo\n# C\nthree"
    assert section(text, "# B") == "two" and section(text, "# C") == "three"


def test_single_agent_runs_end_to_end_with_the_fake_llm(tmp_path):
    settings = dataclasses.replace(Settings.from_env(), llm_provider="fake", logs_dir=tmp_path / "logs",
                                   data_dir=tmp_path / "data", reports_dir=tmp_path / "reports")
    answer = {"root_cause_service": "payment", "fault_type": "latency", "explanation": "x", "confidence": 0.8}
    script = {NAME: {"tool_calls": [("dependency_graph", {})], "final": answer}}
    alert = Alert(alert_name="HighLatency", service="gateway", severity="critical",
                  started_at=datetime.now(timezone.utc) - timedelta(minutes=2), summary="p95 > 1s")

    result, log_path = investigate(alert, settings, llm_factory=lambda _settings, log: FakeLLM(log, scripts=script))

    assert isinstance(result, Answer) and result.root_cause_service == "payment"
    calls = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert [(c["agent"], c["call_type"]) for c in calls] == [(NAME, "llm"), (NAME, "tool"), (NAME, "llm")]
    assert score({"root_cause_service": "payment", "fault_type": "latency"}, result, [])["correct"]


def record(scenario: str, repeat: int, correct: bool, seconds: float, tokens: int) -> dict:
    return {"scenario": scenario, "repeat": repeat, "expected": {"root_cause_service": "x", "fault_type": "latency"},
            "report": {"root_cause_service": "x", "fault_type": "latency"},
            "score": {"correct": correct, "commit_expected": False, "commit_ok": None},
            "investigation_s": seconds, "tokens_in": tokens, "tokens_out": 0, "llm_calls": 5, "tool_calls": 10}


def test_comparison_uses_only_the_runs_both_systems_did():
    single = [record("s01", 1, True, 30, 50_000), record("s02", 1, False, 60, 70_000)]
    multi = [record("s01", 1, True, 20, 40_000), record("s01", 2, False, 99, 1),   # repeat 2: no baseline run
             record("s02", 1, True, 40, 40_000)]
    rows, totals = comparison(single, multi)
    assert [r["scenario"] for r in rows] == ["s01", "s02"]
    assert (totals["multi"]["correct"], totals["multi"]["runs"]) == (2, 2)     # s01 run 2 is left out
    assert (totals["single"]["correct"], totals["single"]["runs"]) == (1, 2)
    assert totals["single"]["time_s"] == 45 and totals["multi"]["tokens"] == 40_000
    table = comparison_markdown(rows, totals, "m", "2026-11-02")
    assert "| runs correct | **2/2** | **1/2** |" in table
    assert comparison_markdown([], {}, "m", "-") == "_No baseline runs yet._"
