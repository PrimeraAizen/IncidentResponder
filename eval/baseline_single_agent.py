"""Single-agent baseline (SPEC 10.4): one LLM agent with every analysis tool. For comparison only.

It is NOT part of the graded system: it breaks the "at most 5 tools per agent" rule on purpose,
because one agent doing everything is exactly what is compared with the 7-agent design.

What is the same as in the 7-agent evaluation:
- the model, the tools and the harness (scenarios, cooldown, noise deploys, scoring);
- the provider-failure rule;
- the domain knowledge: the sections of the agents' prompts, copied word for word.
What differs is only the architecture: no role separation, no parallel specialists, no independent Verifier.

    uv run --project agents python eval/baseline_single_agent.py                       # = make baseline (12 scenarios x 1)
    uv run --project agents python eval/baseline_single_agent.py --resume eval/results/baseline_<ts> --max-runs 5
    uv run --project agents python eval/baseline_single_agent.py --summarize eval/results/baseline_<ts>

Each run is saved to eval/results/baseline_<ts>/<scenario>_<n>.json. The comparison with the 7-agent
evaluation (on the same scenario runs) is written into docs/results.md.
"""

from __future__ import annotations

import dataclasses
import json
import statistics
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # run as a script: make the `chaos` and `eval` packages importable

import httpx  # noqa: E402
import typer  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402
from rich.console import Console  # noqa: E402

from chaos import runner  # noqa: E402
from chaos.cli import say, wait  # noqa: E402
from chaos.scenario import load_scenario  # noqa: E402
from eval.load_report import replace_section  # noqa: E402
from eval.run_all import pending_runs, run_dates, scenario_files  # noqa: E402
from eval.run_scenario import EVAL_COOLDOWN_S, LLMUnavailable, console, print_summary, provider_failure  # noqa: E402
from eval.scoring import score  # noqa: E402
from responder.agents.common import load_prompt  # noqa: E402
from responder.agents.planner import build_plan  # noqa: E402
from responder.calllog import CallLogger  # noqa: E402
from responder.config import Settings  # noqa: E402
from responder.llm import LLM, make_llm  # noqa: E402
from responder.runtime import AgentSpec, RunContext, run_agent  # noqa: E402
from responder.schemas import AgentFailure, Alert, FaultType  # noqa: E402
from responder.tools import ALL_TOOLS  # noqa: E402
from responder.tools.base import ToolContext  # noqa: E402

NAME = "single_agent"
TOOLS = [tool for name, tool in ALL_TOOLS.items() if name != "write_report"]  # all 13 analysis tools
# About what the 7 agents use together in a typical run (15 LLM + 14 tool calls): neither side gets more budget.
MAX_TOOL_CALLS, MAX_LLM_CALLS = 16, 8
MULTI_AGENT_RESULTS = ROOT / "eval" / "results" / "20261017T131212Z"  # the final 7-agent evaluation
RESULTS_MD = ROOT / "docs" / "results.md"

# The 7-agent system's domain knowledge, word for word: (prompt, section heading, title in the baseline prompt).
KNOWLEDGE = [
    ("log_analyst", "# System", "# Logs"),
    ("metrics_analyst", "# Metrics", "# Metrics"),
    ("metrics_analyst", "# The four standard checks", "# The four standard metric checks"),
    ("change_investigator", "# System", "# Changes"),
    ("diagnostician", "# How to reason", "# How to find the root cause"),
]

HEADER = f"""# Role
You are an on-call engineer investigating an alert in a microservice backend (a food-ordering shop), alone.
You have every tool: logs (Loki), metrics (Prometheus), recent changes (deploy log, git, Docker), health checks and the dependency graph.
Find the root cause: which component, which type of fault, and the commit if a change caused it.
The sections below are the team's knowledge about this system. Some of them mention other roles (specialists, a Verifier); here you do all of that work yourself.

# Budget and plan
At most {MAX_TOOL_CALLS} tool calls and {MAX_LLM_CALLS} replies in total. Time arguments are optional; they default to the investigation window.
1. First turn, all at once: `error_pattern_summary` (all services), `zscore_anomaly` with each of the four standard metric checks A–D, `deploy_events` and `docker_inspect`.
2. Then look closer where something is wrong: `git_diff` on deploys shortly before the alert, `loki_query`, `prom_query_range`, `prom_query`, `health_check`, `dependency_graph`.
3. Before you answer, check your top suspect against the time before the incident (e.g. `X / (X offset 5m)` in `prom_query`)."""

OUTPUT = """# Output
When you are done, reply with ONLY this JSON object (no prose, no markdown fences):
{"root_cause_service": "<component from the dependency graph, or none>", "fault_type": "<fault type>", "explanation": "<1-3 sentences: the causal chain from the root cause to the alert symptom>", "suspect_commit": null, "confidence": 0.0}
`suspect_commit`: the commit sha if a change is to blame, otherwise null. `confidence`: 0..1, calibrated."""


class Answer(BaseModel):
    """The single agent's result. It has the fields the scoring reads from an IncidentReport."""
    root_cause_service: str
    fault_type: FaultType
    explanation: str
    suspect_commit: str | None = None
    confidence: float = Field(ge=0, le=1)


def section(prompt: str, heading: str) -> str:
    """The part of a prompt from the line starting with `heading` up to the next '# ' heading."""
    lines = prompt.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(heading))
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("# ")), len(lines))
    return "\n".join(lines[start + 1:end]).strip()


def system_prompt() -> str:
    knowledge = [f"{title}\n{section(load_prompt(agent), heading)}" for agent, heading, title in KNOWLEDGE]
    return "\n\n".join([HEADER, *knowledge, OUTPUT])


def investigate(alert: Alert, settings: Settings, console: Console | None = None,
                llm_factory: Callable[[Settings, CallLogger], LLM] = make_llm) -> tuple[Answer | AgentFailure, Path]:
    """One investigation by the single agent. Returns its answer (or failure) and the call log path."""
    now = datetime.now(timezone.utc)
    run_id = f"{now:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}"
    plan = build_plan(alert, f"base-{now:%Y%m%d-%H%M%S}", now)  # only for its window: 5 min before the alert → now
    calllog = CallLogger(settings.logs_dir / f"run_{run_id}.jsonl", run_id, plan.incident_id, console)
    budget = dataclasses.replace(settings, max_tool_calls_per_agent=MAX_TOOL_CALLS, max_llm_calls_per_agent=MAX_LLM_CALLS)
    spec = AgentSpec(name=NAME, system_prompt=system_prompt(), tools=TOOLS, output_model=Answer)
    message = (f"Alert:\n{alert.model_dump_json(indent=1)}\n"
               f"The alert fired at {alert.started_at:%Y-%m-%dT%H:%M:%SZ}; the investigation window is "
               f"{plan.window_start:%H:%M:%S}–{plan.window_end:%H:%M:%S} UTC. Find the root cause.")
    with httpx.Client(timeout=settings.tool_timeout_s) as http:
        run = RunContext(settings=budget, llm=llm_factory(settings, calllog), calllog=calllog, http=http,
                         deadline=time.monotonic() + settings.run_timeout_s)
        tool_ctx = ToolContext(settings=settings, http=http, window_start=plan.window_start,
                               window_end=plan.window_end, incident_start=alert.started_at)
        result = run_agent(spec, message, run, tool_ctx)
    if isinstance(result, Answer):
        calllog.trace(NAME, f"answer: {result.root_cause_service} / {result.fault_type} "
                            f"(confidence {result.confidence:.2f})", "bold")
    return result, calllog.path


def run_once(scenario_id: str, repeat: int, out_dir: Path, settings: Settings) -> dict:
    scn = load_scenario(scenario_id)
    console.rule(f"[bold]{scn.id}[/] — single agent, run {repeat}")
    run = runner.run_until_alert(scn, say, wait, cooldown_s=EVAL_COOLDOWN_S)

    started = time.monotonic()
    result, log_path = investigate(Alert.model_validate(run.alert), settings, console=console)
    duration_s = round(time.monotonic() - started, 1)

    answer = result if isinstance(result, Answer) else None
    if answer is None and (error := provider_failure([result])):
        raise LLMUnavailable(f"{scn.id} run {repeat}: {error}; this run is not saved")
    commits = [e["commit"] for e in run.scenario_deploys]
    verdict = score(scn.expected, answer, commits)
    calls = [json.loads(line) for line in log_path.read_text().splitlines()]
    record = {  # same fields as a 7-agent record, so print_summary and the comparison read both
        "scenario": scn.id, "repeat": repeat, "run_id": calls[0]["run_id"] if calls else None,
        "expected": scn.expected, "scenario_commits": commits, "symptoms_ok": run.symptoms_ok,
        "alert": run.alert, "report": answer.model_dump(mode="json") if answer else None,
        "failure": None if answer else result.model_dump(mode="json"), "verdicts": [],
        "score": verdict, "investigation_s": duration_s,
        "llm_calls": sum(1 for c in calls if c["call_type"] == "llm" and c["status"] != "retry"),
        "tool_calls": sum(1 for c in calls if c["call_type"] == "tool" and c["status"] != "retry"),
        "tokens_in": sum(c["tokens_in"] or 0 for c in calls),
        "tokens_out": sum(c["tokens_out"] or 0 for c in calls),
        "call_log": str(log_path),
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{scn.id}_{repeat}.json").write_text(json.dumps(record, indent=2), encoding="utf-8")

    found = f"{answer.root_cause_service} / {answer.fault_type}" if answer else f"no answer ({result.error[:80]})"
    mark = "[green]✓ correct[/]" if verdict["correct"] else "[red]✗ wrong[/]"
    console.print(f"{mark}  {scn.id}: expected {scn.expected['root_cause_service']} / {scn.expected['fault_type']}, "
                  f"got {found}")
    return record


# ------------------------------------------------------------------ comparison (pure functions, unit-tested)

def comparison(single: list[dict], multi: list[dict]) -> tuple[list[dict], dict]:
    """Both systems on the SAME (scenario, repeat) runs: per-scenario rows and overall totals."""
    multi_by_run = {(r["scenario"], r["repeat"]): r for r in multi}
    pairs = [(s, multi_by_run[(s["scenario"], s["repeat"])]) for s in single
             if (s["scenario"], s["repeat"]) in multi_by_run]

    def stats(records: list[dict]) -> dict:
        commits = [r["score"]["commit_ok"] for r in records if r["score"]["commit_expected"]]
        return {"correct": sum(r["score"]["correct"] for r in records), "runs": len(records),
                "commit_ok": sum(bool(c) for c in commits), "commit_runs": len(commits),
                "time_s": statistics.mean(r["investigation_s"] for r in records),
                "tokens": statistics.mean(r["tokens_in"] + r["tokens_out"] for r in records),
                "calls": statistics.mean(r["llm_calls"] + r["tool_calls"] for r in records)}

    rows = []
    for scenario in dict.fromkeys(s["scenario"] for s, _ in pairs):  # keeps the scenario order
        mine = [(s, m) for s, m in pairs if s["scenario"] == scenario]
        reported = [f"{(s['report'] or {}).get('root_cause_service', '-')}/{(s['report'] or {}).get('fault_type', '-')}"
                    for s, _ in mine]
        rows.append({"scenario": scenario, "expected": mine[0][0]["expected"], "single_reported": reported,
                     "single": stats([s for s, _ in mine]), "multi": stats([m for _, m in mine])})
    totals = {"single": stats([s for s, _ in pairs]), "multi": stats([m for _, m in pairs])} if pairs else {}
    return rows, totals


def comparison_markdown(rows: list[dict], totals: dict, model: str, dates: str) -> str:
    if not rows:
        return "_No baseline runs yet._"
    s, m = totals["single"], totals["multi"]
    lines = [
        f"Run on {dates} with `{model}`, compared with the 7-agent evaluation on the same {s['runs']} scenario run(s).",
        "",
        "| | 7 agents | 1 agent |",
        "|---|---|---|",
        f"| runs correct | **{m['correct']}/{m['runs']}** | **{s['correct']}/{s['runs']}** |",
        f"| suspect commit named (deploy scenarios) | {m['commit_ok']}/{m['commit_runs']} | {s['commit_ok']}/{s['commit_runs']} |",
        f"| mean investigation time | {m['time_s']:.0f} s | {s['time_s']:.0f} s |",
        f"| mean tokens per run | {m['tokens']:,.0f} | {s['tokens']:,.0f} |",
        f"| mean LLM + tool calls per run | {m['calls']:.1f} | {s['calls']:.1f} |",
        "",
        "| scenario | expected | 7 agents correct | 1 agent correct | 1 agent reported | time s (7 / 1) | tokens (7 / 1) |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        exp = r["expected"]
        lines.append(f"| {r['scenario']} | {exp['root_cause_service']} / {exp['fault_type']} "
                     f"| {r['multi']['correct']}/{r['multi']['runs']} | {r['single']['correct']}/{r['single']['runs']} "
                     f"| {', '.join(r['single_reported'])} | {r['multi']['time_s']:.0f} / {r['single']['time_s']:.0f} "
                     f"| {r['multi']['tokens']:,.0f} / {r['single']['tokens']:,.0f} |")
    return "\n".join(lines)


def load_records(results_dir: Path) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted(results_dir.glob("s*_*.json"))]


def main(repeats: int = typer.Option(1, help="Runs per scenario."),
         only: list[str] = typer.Option(None, help="Run only these scenario ids (repeatable)."),
         resume: Path = typer.Option(None, help="Continue an interrupted baseline in this results dir."),
         max_runs: int = typer.Option(0, help="Do at most this many runs now (0 = all remaining); resume later."),
         summarize_dir: Path = typer.Option(None, "--summarize", help="Only rebuild the comparison from this dir."),
         compare_with: Path = typer.Option(MULTI_AGENT_RESULTS, help="Results dir of the 7-agent evaluation.")) -> None:
    settings = Settings.from_env()
    if summarize_dir is None:
        scenarios = only or [p.stem.split("_")[0] for p in scenario_files()]
        out_dir = resume or ROOT / "eval" / "results" / f"baseline_{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
        todo = pending_runs(scenarios, repeats, out_dir)[:max_runs or None]
        console.print(f"{len(todo)} run(s) to do now: {', '.join(f'{sc}_{r}' for sc, r in todo)}")
        try:
            for scenario_id, repeat in todo:
                run_once(scenario_id, repeat, out_dir, settings)
        except LLMUnavailable as exc:
            console.print(f"[red]✗ {exc}[/]\n  Resume later with: python eval/baseline_single_agent.py "
                          f"--repeats {repeats} --resume {out_dir}")
        finally:
            runner.reset_all(say)
            console.print(f"Results: {out_dir}")
        summarize_dir = out_dir
    single = load_records(summarize_dir)
    if not single:
        return
    print_summary(single)
    rows, totals = comparison(single, load_records(compare_with))
    RESULTS_MD.write_text(replace_section(RESULTS_MD.read_text(), "baseline",
                                          comparison_markdown(rows, totals, settings.llm_model, run_dates(single))))
    console.print(f"[green]✓[/] comparison written to {RESULTS_MD.relative_to(ROOT)}")


if __name__ == "__main__":
    typer.run(main)
