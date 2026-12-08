"""The adaptation goal on the in-vitro datacenter, as its jobs met it: at least goal_share of the jobs have their
result within goal_seconds of their submission (the decision maker's policy, odt_common.config.DecisionPolicy).

dc-vitro writes each finished job to vitro/tasks.jsonl: when it was submitted, started and completed, how long it
waited, ran, and took in all (its turnaround), and how it ended. A job meets the goal when it completed (status
Complete) with a turnaround under goal_seconds, as the decision maker counts its scenarios; a failed job misses
it. A job written twice (dc-vitro resends what it had not saved as sent when it restarts) counts once.

A job not done yet that is already older than goal_seconds has missed the goal too, done or not: it is late. dc-vitro
keeps the jobs not done at the latest cluster state (vitro/unfinished.json); a late one counts as a miss at that
state's time, with its age so far as its turnaround (it takes at least that long), until it is done and counts at its
completion instead. One not yet late is not counted: it may still meet the goal.
"""

from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd
from odt_common.config import DecisionPolicy

from api.twin import record

JOB_COLUMNS = [
    "timestamp",
    "job",
    "status",
    "wait_s",
    "run_s",
    "turnaround_s",
    "within_goal",
    "finished",
]
PERIOD_COLUMNS = [
    "timestamp",
    "jobs",
    "within_goal",
    "share",
    "share_recent",
    "share_so_far",
    "turnaround_p50_s",
    "turnaround_p95_s",
    "wait_mean_s",
    "goal_share",
]


def path(run_dir: Path) -> Path:
    return run_dir / "vitro" / "tasks.jsonl"


def jobs(run_dir: Path, goal_seconds: float) -> pd.DataFrame:
    """The jobs the goal counts, in time, each once: the finished ones at their completion (`finished`), and the
    late ones not done yet at the latest cluster state (status Waiting or Running, their age so far as their
    turnaround); whether each met the goal. No rows for a replayed workload, or before the first job is done."""
    file = path(run_dir)
    done = pd.DataFrame(columns=JOB_COLUMNS)
    if file.exists() and file.stat().st_size:
        stat = file.stat()
        done = read(file, stat.st_mtime_ns, stat.st_size, goal_seconds)
    late = unfinished(run_dir, goal_seconds)
    late = late[late["late"] & ~late["job"].isin(set(done["job"].dropna()))]
    if late.empty:
        return done.copy()
    rows = pd.DataFrame(
        {
            "timestamp": late["observed"],
            "job": late["job"],
            "status": late["state"].str.capitalize(),
            "wait_s": late["age_s"].where(late["state"] == "waiting"),
            "run_s": np.nan,
            "turnaround_s": late["age_s"],
            "within_goal": False,
            "finished": False,
        }
    )
    both = pd.concat(
        [done.astype({"within_goal": bool, "finished": bool}), rows], ignore_index=True
    )
    return both.sort_values("timestamp", kind="stable").reset_index(drop=True)


def unfinished(run_dir: Path, goal_seconds: float) -> pd.DataFrame:
    """The jobs not done at the latest cluster state dc-vitro observed: each one's name, state (waiting or
    running), worker, its age at that state's time (`observed`), and whether it is late (as old as the goal's
    time or older)."""
    columns = ["job", "state", "node", "observed", "age_s", "late"]
    file = run_dir / "vitro" / "unfinished.json"
    found = record(file.read_bytes()) if file.exists() else None
    if not found or not found.get("timestamp"):
        return pd.DataFrame(columns=columns)
    observed = pd.Timestamp(found["timestamp"]).tz_convert("UTC")
    table = pd.DataFrame(found.get("jobs") or [], columns=["job", "submitted", "state", "node"])
    submitted = pd.to_datetime(table["submitted"], utc=True, format="ISO8601", errors="coerce")
    table["observed"] = observed
    table["age_s"] = ((observed - submitted).dt.total_seconds()).round(1)
    table["late"] = table["age_s"] >= goal_seconds
    return table[columns]


@lru_cache(maxsize=4)  # the panels of a refresh ask at once: read once per version of the file
def read(file: Path, mtime: int, size: int, goal_seconds: float) -> pd.DataFrame:
    with file.open("rb") as opened:  # a line that is no record (one being written) is skipped
        lines = pd.DataFrame([found for found in map(record, opened) if found])
    if lines.empty or "completed" not in lines:
        return pd.DataFrame(columns=JOB_COLUMNS)
    lines = lines.dropna(subset=["completed"])
    if "job" in lines:  # a resent job, by its name; a job without one is kept
        named = lines["job"].notna()
        lines = pd.concat([lines[named].drop_duplicates("job", keep="last"), lines[~named]])
    table = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(lines["completed"], utc=True, format="ISO8601"),
            "job": lines.get("job"),
            "status": lines.get("status", pd.Series("Complete", index=lines.index)),
            **{
                column: pd.to_numeric(lines.get(column), errors="coerce")
                for column in ("wait_s", "run_s", "turnaround_s")
            },
        }
    )
    table["within_goal"] = (table["status"] == "Complete") & (table["turnaround_s"] < goal_seconds)
    table["finished"] = True
    return table.sort_values("timestamp", kind="stable").reset_index(drop=True)


def quantile(values: pd.Series, q: float) -> float | None:
    values = values.dropna()
    return round(float(values.quantile(q)), 1) if len(values) else None


def share(met: pd.Series) -> float | None:
    return round(float(met.mean()), 4) if len(met) else None


def summary(
    table: pd.DataFrame,
    policy: DecisionPolicy,
    now: pd.Timestamp,
    recent_minutes: float,
    unfinished_now: int = 0,
) -> dict:
    """The goal so far, over every job it counts (the finished ones and the late ones not done yet), and over the
    last `recent_minutes` up to `now`: the jobs, those finished, those late and not done yet, the share within the
    goal and whether that meets it, the turnarounds (median, p95, longest; a late job's age so far) and the mean
    wait; and the jobs not done now (`unfinished_now`), late or not."""
    finished = table["finished"].astype(bool)
    recent = table[table["timestamp"] > now - pd.Timedelta(minutes=recent_minutes)]
    met = share(table["within_goal"])
    met_recent = share(recent["within_goal"])
    return {
        "goal_seconds": policy.goal_seconds,
        "goal_share": policy.goal_share,
        "jobs": len(table),
        "within_goal": int(table["within_goal"].sum()),
        "missed": int((~table["within_goal"].astype(bool)).sum()),
        "finished": int(finished.sum()),
        "failed": int((finished & (table["status"] != "Complete")).sum()),
        "late_unfinished": int((~finished).sum()),
        "unfinished": unfinished_now,
        "share": met,
        "met": None if met is None else met >= policy.goal_share,
        "recent_minutes": recent_minutes,
        "jobs_recent": len(recent),
        "share_recent": met_recent,
        "met_recent": None if met_recent is None else met_recent >= policy.goal_share,
        "turnaround_p50_s": quantile(table["turnaround_s"], 0.5),
        "turnaround_p95_s": quantile(table["turnaround_s"], 0.95),
        "turnaround_max_s": quantile(table["turnaround_s"], 1.0),
        "turnaround_p95_recent_s": quantile(recent["turnaround_s"], 0.95),
        "wait_mean_s": None
        if table["wait_s"].isna().all()
        else round(float(table["wait_s"].mean()), 1),
        "last_completed": None
        if not finished.any()
        else table.loc[finished, "timestamp"].iloc[-1].isoformat(),
    }


def periods(
    table: pd.DataFrame,
    policy: DecisionPolicy,
    minutes: int,
    recent_minutes: float,
    start: pd.Timestamp | None = None,
    end: pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Per period of `minutes`, by the jobs' completion, from the first job done to the last: the jobs, those
    within the goal and their share (none in a period without jobs); the share over the last `recent_minutes` up
    to the period's end, and so far; the median and p95 turnaround and the mean wait; and the goal's share, for
    its line. Only the periods from `start` to `end`, though the shares over time count every job before."""
    if table.empty:
        return pd.DataFrame(columns=PERIOD_COLUMNS)
    width = pd.Timedelta(minutes=minutes)
    floored = table["timestamp"].dt.floor(width)
    index = pd.date_range(floored.iloc[0], floored.iloc[-1], freq=width, name="timestamp")
    grouped = table.groupby(floored)
    rows = pd.DataFrame(
        {
            "jobs": grouped.size(),
            "within_goal": grouped["within_goal"].sum(),
            "turnaround_p50_s": grouped["turnaround_s"].quantile(0.5),
            "turnaround_p95_s": grouped["turnaround_s"].quantile(0.95),
            "wait_mean_s": grouped["wait_s"].mean(),
        }
    ).reindex(index)
    rows[["jobs", "within_goal"]] = rows[["jobs", "within_goal"]].fillna(0).astype(int)
    rows["share"] = (rows["within_goal"] / rows["jobs"].where(rows["jobs"] > 0)).round(4)
    # the jobs done by each period's end, and by `recent_minutes` before it
    done = pd.DatetimeIndex(table["timestamp"]).as_unit("ns").asi8  # in time, as ns
    met = np.concatenate([[0], np.cumsum(table["within_goal"].to_numpy(dtype=int))])
    ends = (index + width).as_unit("ns").asi8
    by_end = np.searchsorted(done, ends, side="left")
    recent = pd.Timedelta(minutes=recent_minutes).value
    by_start = np.searchsorted(done, ends - recent, side="right")
    count = by_end - by_start
    with np.errstate(invalid="ignore", divide="ignore"):
        rows["share_recent"] = np.where(count > 0, (met[by_end] - met[by_start]) / count, np.nan)
        rows["share_so_far"] = np.where(by_end > 0, met[by_end] / by_end, np.nan)
    rows[["share_recent", "share_so_far"]] = rows[["share_recent", "share_so_far"]].round(4)
    seconds = ["turnaround_p50_s", "turnaround_p95_s", "wait_mean_s"]
    rows[seconds] = rows[seconds].round(1)
    rows["goal_share"] = policy.goal_share
    rows = rows.reset_index()[PERIOD_COLUMNS]
    if start is not None:
        rows = rows[rows["timestamp"] + width > start]
    if end is not None:
        rows = rows[rows["timestamp"] <= end]
    return rows
