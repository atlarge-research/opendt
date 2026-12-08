"""The simulation-based decision maker, as it decided: every evaluation (simulator/recommendations.jsonl), with what
it saw (the workers taking jobs, the jobs waiting, running, and forecast; the load and the horizon), every scenario
it simulated and its share of jobs within the goal, what it recommended and why, and what came of it.

What came of an up or a down the simulator sent to the scale API is in simulator/applied.jsonl (by the evaluation's
time): applied to which workers, refused by a rail and why, unchanged, or failed. A run before that file existed
still shows the changes dc-vitro made for it (vitro/decisions.jsonl, by the request id the simulator sent).
"""

from functools import lru_cache
from pathlib import Path

import pandas as pd

from api.twin import record

# the scenarios of every evaluation have a column of their own, so a plot can follow them: up to up+3
SCENARIOS = ("down", "same", "up", "up+2", "up+3")
# what came of an evaluation, as the decision maker's history names it
OUTCOMES = {
    "applied": "Applied",
    "refused": "Refused",
    "unchanged": "Unchanged",
    "failed": "Failed",
    "unknown": "Unknown (timed out)",
}
HISTORY_COLUMNS = [
    "timestamp",
    "until",
    "repeats",
    "recommended",
    "decision",
    "outcome",
    "outcome_detail",
    "workers_taking_jobs",
    "recommended_workers",
    "jobs_waiting",
    "jobs_running",
    "jobs_forecast",
    "load_workers",
    "workers_needed",
    "workers_floor",
    "horizon_s",
    "horizon_why",
    "forecast_method",
    "kept_up_s",
    *(f"share_{name.replace('+', '_')}" for name in SCENARIOS),
    "reason",
]


def label(action: str | None, step: int | None = 1) -> str:
    """A scenario as the reasons name it: down, same, up, up+2, ...; none without a recommendation."""
    if action is None:
        return "none"
    return action + (f"+{step}" if action == "up" and (step or 1) > 1 else "")


def lines(path: Path) -> list[dict]:
    """The records of a JSONL file, read once per version of it; none without the file."""
    if not path.exists():
        return []
    stat = path.stat()
    return read(path, stat.st_mtime_ns, stat.st_size)


@lru_cache(maxsize=4)
def read(path: Path, mtime: int, size: int) -> list[dict]:
    with path.open("rb") as file:
        return [found for found in map(record, file) if found]


def outcomes(run_dir: Path) -> dict[str, dict]:
    """What came of each up or down sent, by the evaluation's time: the simulator's record of it, or else (an older
    run) the changes dc-vitro made for its request id."""
    found = {}
    for change in lines(run_dir / "vitro" / "decisions.jsonl"):
        request = change.get("request_id") or ""
        if (
            change.get("decider") == "simulator"
            and request.startswith("simulator-")
            and change.get("node")
        ):
            time = request.removeprefix("simulator-")
            earlier = found.get(time, {"outcome": "applied", "nodes": [], "dry_run": False})
            found[time] = earlier | {
                "nodes": [*earlier["nodes"], change["node"]],
                "dry_run": earlier["dry_run"] or bool(change.get("dry_run")),
            }
    for made in found.values():
        made["detail"] = ", ".join(made["nodes"])
    for applied in lines(run_dir / "simulator" / "applied.jsonl"):
        found[applied.get("time")] = applied
    return found


def described(evaluation: dict, made: dict | None, sends: bool) -> tuple[str, str]:
    """What came of an evaluation, and its detail: Kept (a same), None (no recommendation), Applied, Refused,
    Unchanged, or Failed (an up or down sent), Recommended (only, not sent: no scale API configured), or Sent (no
    outcome recorded: not answered yet, or a run from before the simulator recorded them)."""
    recommended = evaluation.get("recommended")
    if recommended is None:
        return "None", ""
    if recommended == "same":
        return "Kept", "no change needed"
    if made:
        detail = made.get("detail") or ""
        if made.get("dry_run") and made.get("outcome") == "applied":
            detail += " (dry run, only logged)"
        return OUTCOMES.get(made.get("outcome"), str(made.get("outcome"))), detail
    if not sends:
        return "Recommended", "only recommended: the simulator has no decide_url"
    return "Sent", "no outcome recorded yet"


def chosen(evaluation: dict) -> list[dict]:
    """The recommended scenario of an evaluation, as a list of it; empty without one."""
    action, step = evaluation.get("recommended"), evaluation.get("recommended_step") or 1
    return [
        s
        for s in evaluation.get("scenarios") or []
        if (s.get("action"), s.get("step", 1)) == (action, step)
    ][:1]


def row(evaluation: dict, made: dict | None, sends: bool) -> dict:
    """An evaluation as a row of the history: what it saw, what it recommended, what came of it, and why."""
    forecast = evaluation.get("forecast") or {}
    recommended = label(evaluation.get("recommended"), evaluation.get("recommended_step"))
    taking, workers = evaluation.get("workers_taking_jobs"), evaluation.get("recommended_workers")
    if workers is None:  # an older record: the recommended scenario's
        workers = next((s.get("workers") for s in chosen(evaluation)), None)
    if recommended in ("none", "same"):
        decision = recommended if taking is None else f"{recommended}: {taking} workers"
    else:
        decision = f"{recommended}: {taking} → {workers} workers"
    outcome, detail = described(evaluation, made, sends)
    shares = {
        label(s.get("action"), s.get("step")): s.get("share")
        for s in evaluation.get("scenarios") or []
    }
    return {
        "timestamp": evaluation.get("time"),
        "until": evaluation.get("time"),
        "repeats": 1,
        "recommended": recommended,
        "decision": decision,
        "outcome": outcome,
        "outcome_detail": detail,
        "workers_taking_jobs": taking,
        "recommended_workers": workers,
        "jobs_waiting": evaluation.get("jobs_waiting"),
        "jobs_running": evaluation.get("jobs_running"),
        "jobs_forecast": evaluation.get("jobs_forecast"),
        "load_workers": forecast.get("load_workers"),
        "workers_needed": evaluation.get("workers_needed"),
        "workers_floor": evaluation.get("workers_floor"),
        "horizon_s": forecast.get("horizon_s"),
        "horizon_why": forecast.get("horizon_why"),
        "forecast_method": forecast.get("method"),
        "kept_up_s": evaluation.get("kept_up_s"),
        **{f"share_{name.replace('+', '_')}": shares.get(name) for name in SCENARIOS},
        "reason": evaluation.get("reason"),
    }


def evaluations(run_dir: Path) -> list[dict]:
    """Every evaluation of the decision maker, in time; none while it is off, or for a replayed workload."""
    return lines(run_dir / "simulator" / "recommendations.jsonl")


def collapsed(table: pd.DataFrame) -> pd.DataFrame:
    """The rows in a run of the same decision with the same outcome (e.g., down: 3 → 2 workers, refused, every 30 s
    for an hour) as one: the first, with the time of the last (`until`) and how many they were (`repeats`)."""
    if table.empty:
        return table
    key = table["decision"] + "\x00" + table["outcome"]
    run = key.ne(key.shift()).cumsum()
    first = table.groupby(run).head(1).set_index(run[table.groupby(run).cumcount() == 0])
    by_run = table.groupby(run)
    first["until"] = by_run["timestamp"].last()
    first["repeats"] = by_run.size()
    return first.reset_index(drop=True)


def history(
    run_dir: Path,
    sends: bool,
    start: pd.Timestamp | None = None,
    end: pd.Timestamp | None = None,
    changes: bool = False,
    collapse: bool = False,
) -> pd.DataFrame:
    """A row per evaluation from `start` to `end`; with `changes`, only those that recommended an up or a down; with
    `collapse`, a run of the same decision with the same outcome as one row (see `collapsed`)."""
    made = outcomes(run_dir)
    rows = [
        row(evaluation, made.get(evaluation.get("time")), sends)
        for evaluation in evaluations(run_dir)
        if not changes or evaluation.get("recommended") in ("up", "down")
    ]
    table = pd.DataFrame(rows, columns=HISTORY_COLUMNS)
    for column in ("timestamp", "until"):
        table[column] = pd.to_datetime(table[column], utc=True, format="ISO8601")
    if start is not None:
        table = table[table["timestamp"] >= start]
    if end is not None:
        table = table[table["timestamp"] <= end]
    table = table.reset_index(drop=True)
    return collapsed(table) if collapse else table


def latest(run_dir: Path, sends: bool, at: pd.Timestamp | None = None) -> dict:
    """The evaluation in force at `at` (the latest by default) in full: `summary`, what it saw and recommended and
    what came of it, with the policy's goal and the forecast per kind of job; `data`, its scenarios, each with its
    workers, its jobs, its share within the goal, whether it meets the goal, and whether it was recommended. Empty
    before the first evaluation."""
    found = evaluations(run_dir)
    if at is not None:
        found = [e for e in found if pd.Timestamp(e["time"]) <= at]
    if not found:
        return {"summary": {}, "data": []}
    evaluation = found[-1]
    made = outcomes(run_dir).get(evaluation["time"])
    forecast = evaluation.get("forecast") or {}
    summary = row(evaluation, made, sends) | {
        "evaluations": len(found),
        "expected_jobs": ", ".join(
            f"{kind}: {count:g}" for kind, count in (forecast.get("expected_jobs") or {}).items()
        ),
        "run_time": ", ".join(
            f"{kind}: {seconds:.0f} s"
            for kind, seconds in (evaluation.get("run_time_s") or {}).items()
        ),
        "arrived": ", ".join(
            f"{kind}: {count}"
            for kind, count in (evaluation.get("jobs_submitted_in_window") or {}).items()
        ),
        "quantile": forecast.get("quantile"),
        "queue_order": evaluation.get("queue_order"),
        "nodes": ", ".join((made or {}).get("nodes") or []),
    }
    best = chosen(evaluation)
    scenarios = [
        {
            "scenario": label(s.get("action"), s.get("step")),
            "workers": s.get("workers"),
            "jobs": s.get("jobs"),
            "within_goal": s.get("within_goal"),
            "share": s.get("share"),
            "meets": "yes" if s.get("meets") else "no",
            "recommended": "★" if s in best else "",
        }
        for s in evaluation.get("scenarios") or []
    ]
    return {"summary": summary, "data": scenarios}
