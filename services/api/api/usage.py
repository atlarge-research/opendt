"""How the in-vitro datacenter's workers are used, from dc-vitro's vitro/workers.jsonl: a line whenever a worker's
usage changes, each state holding until the next line, the last one up to the latest cluster state dc-vitro
observed.

A worker is busy (it takes jobs and has one placed on it, waiting or running), idle (it takes jobs and has none),
draining (cordoned, still finishing a job), cordoned, or not ready. The usage is the share of the workers taking jobs
that are busy, weighted by time: an idle worker that takes jobs is capacity paid for and not used, and a usage near
100% leaves no worker for the next job, which then waits.
"""

from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd

from api.twin import last_observed, record

STATES = ("busy", "idle", "draining", "cordoned", "not ready")
COUNTS = [state.replace(" ", "_") for state in STATES]
PERIOD_COLUMNS = ["timestamp", *COUNTS, "taking", "usage"]
WORKER_COLUMNS = [
    "worker",
    "state",
    "jobs",
    "since",
    "minutes_taking",
    "minutes_busy",
    "minutes_idle",
    "usage",
]


def lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    stat = path.stat()
    return read(path, stat.st_mtime_ns, stat.st_size)


@lru_cache(maxsize=4)
def read(path: Path, mtime: int, size: int) -> list[dict]:
    with path.open("rb") as file:
        return [found for found in map(record, file) if found]


def latest_observed(run_dir: Path) -> pd.Timestamp | None:
    """The time of the latest cluster state dc-vitro observed."""
    last = last_observed(run_dir)
    return (
        pd.Timestamp(last["timestamp"]).tz_convert("UTC")
        if last and last.get("timestamp")
        else None
    )


def changes(run_dir: Path) -> pd.DataFrame:
    """A row per change of a worker's usage: its time, the worker, its state and jobs; in time, each change once
    (dc-vitro writes the usage again when it restarts, and may resend older cluster states)."""
    rows = [
        {
            "time": line["timestamp"],
            "worker": name,
            "state": used.get("state"),
            "jobs": used.get("jobs"),
        }
        for line in lines(run_dir / "vitro" / "workers.jsonl")
        if line.get("timestamp") and isinstance(line.get("workers"), dict)
        for name, used in line["workers"].items()
    ]
    table = pd.DataFrame(rows, columns=["time", "worker", "state", "jobs"])
    table["time"] = pd.to_datetime(table["time"], utc=True, format="ISO8601")
    return table.sort_values(["time", "worker"], kind="stable").drop_duplicates(
        ["time", "worker"], keep="last"
    )


def intervals(table: pd.DataFrame, end: pd.Timestamp) -> pd.DataFrame:
    """Each worker's states as intervals [start, stop): a state holds until the worker's next change, the last one
    up to `end`. A worker that left the cluster states holds no state from the change that no longer has it."""
    if table.empty:
        return table.assign(stop=pd.Series(dtype="datetime64[ns, UTC]"))
    times = sorted(table["time"].unique())
    # a worker missing from a line (it left) is in no state from then on
    full = table.pivot(index="time", columns="worker", values="state").reindex(times)
    present = table.pivot(index="time", columns="worker", values="jobs").reindex(times)
    lines_of = table.groupby("time")["worker"].apply(set)
    for time, workers in lines_of.items():
        for gone in set(full.columns) - workers:
            if pd.isna(full.at[time, gone]):
                full.at[time, gone] = "gone"
    full, present = full.ffill(), present.ffill()
    long = (
        full.stack()
        .rename("state")
        .reset_index()
        .merge(present.stack().rename("jobs").reset_index(), on=["time", "worker"], how="left")
    )
    long = long.sort_values(["worker", "time"], kind="stable")
    # one interval per run of the same state and jobs
    same = (long["state"] == long.groupby("worker")["state"].shift()) & (
        long["jobs"] == long.groupby("worker")["jobs"].shift()
    )
    long = long[~same].copy()
    long["stop"] = long.groupby("worker")["time"].shift(-1).fillna(max(end, long["time"].max()))
    return long[long["state"] != "gone"].rename(columns={"time": "start"})


def counts(spans: pd.DataFrame) -> tuple[np.ndarray, dict[str, np.ndarray]]:
    """The times the counts change [ns], and per state, how many workers are in it from each of those times."""
    if spans.empty:
        return np.array([], dtype=np.int64), {c: np.array([]) for c in COUNTS}
    starts = pd.DatetimeIndex(spans["start"]).as_unit("ns").asi8
    stops = pd.DatetimeIndex(spans["stop"]).as_unit("ns").asi8
    times = np.unique(np.concatenate([starts, stops]))
    found = {}
    for state, column in zip(STATES, COUNTS, strict=True):
        mine = (spans["state"] == state).to_numpy()
        steps = np.zeros(len(times))
        np.add.at(steps, np.searchsorted(times, starts[mine]), 1)
        np.add.at(steps, np.searchsorted(times, stops[mine]), -1)
        found[column] = np.cumsum(steps)
    return times, found


def integral(times: np.ndarray, count: np.ndarray, at: np.ndarray) -> np.ndarray:
    """∫ count dt [worker-ns] from the first time to each of `at`, the count holding from each time to the next."""
    if len(times) < 2:
        return np.zeros(len(at))
    area = np.concatenate([[0.0], np.cumsum(count[:-1] * np.diff(times))])
    return np.interp(at, times, area)


def periods(
    spans: pd.DataFrame,
    minutes: int,
    start: pd.Timestamp | None = None,
    end: pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Per period of `minutes` from the first change to the latest cluster state: the mean workers in each state
    (busy, idle, draining, cordoned, not ready) over the time observed in the period, those taking jobs, and the
    usage (busy / taking jobs). Only the periods from `start` to `end`."""
    times, found = counts(spans)
    if len(times) < 2:
        return pd.DataFrame(columns=PERIOD_COLUMNS)
    width = pd.Timedelta(minutes=minutes)
    first, last = pd.Timestamp(times[0], tz="UTC"), pd.Timestamp(times[-1], tz="UTC")
    # the periods that start before the latest state: one starting at it has no time observed yet
    index = pd.date_range(first.floor(width), last - pd.Timedelta(1), freq=width, name="timestamp")
    edges = np.append(index.as_unit("ns").asi8, (index[-1] + width).as_unit("ns").value)
    observed = np.diff(np.clip(edges, times[0], times[-1])).astype(float)
    rows = pd.DataFrame(index=index)
    with np.errstate(invalid="ignore", divide="ignore"):
        for column, count in found.items():
            rows[column] = np.diff(integral(times, count, edges)) / observed
        rows["taking"] = rows["busy"] + rows["idle"]
        rows["usage"] = rows["busy"] / rows["taking"].where(rows["taking"] > 0)
    rows = rows.round(3).reset_index()[PERIOD_COLUMNS]
    if start is not None:
        rows = rows[rows["timestamp"] + width > start]
    if end is not None:
        rows = rows[rows["timestamp"] <= end]
    return rows


def summary(spans: pd.DataFrame, recent_minutes: float) -> dict:
    """The workers now (at the latest cluster state), by state, and the usage now; the usage over the last
    `recent_minutes` and so far, and the worker-minutes taking jobs, busy, and idle so far."""
    times, found = counts(spans)
    if len(times) < 2:
        return {"workers": 0, "taking": 0, "busy": 0, "idle": 0, "usage_now": None} | {
            "usage_recent": None,
            "usage_so_far": None,
            "minutes_taking": 0,
            "minutes_busy": 0,
            "minutes_idle": 0,
            "recent_minutes": recent_minutes,
        }
    # each worker's latest state, even one that began at the latest cluster state (no time in it yet)
    latest = spans.sort_values("start", kind="stable").groupby("worker")["state"].last()
    now = {
        column: int((latest == state).sum()) for state, column in zip(STATES, COUNTS, strict=True)
    }
    since = max(times[-1] - pd.Timedelta(minutes=recent_minutes).value, times[0])
    edges = np.array([times[0], since, times[-1]])
    area = {column: integral(times, count, edges) for column, count in found.items()}

    def used(busy: float, idle: float) -> float | None:
        return round(float(busy / (busy + idle)), 4) if busy + idle > 0 else None

    minute = pd.Timedelta(minutes=1).value
    taking = now["busy"] + now["idle"]
    return {
        "workers": sum(now.values()),
        "taking": taking,
        **now,
        "usage_now": round(now["busy"] / taking, 4) if taking else None,
        "usage_recent": used(area["busy"][2] - area["busy"][1], area["idle"][2] - area["idle"][1]),
        "usage_so_far": used(area["busy"][2], area["idle"][2]),
        "minutes_taking": round(float(area["busy"][2] + area["idle"][2]) / minute, 1),
        "minutes_busy": round(float(area["busy"][2]) / minute, 1),
        "minutes_idle": round(float(area["idle"][2]) / minute, 1),
        "recent_minutes": recent_minutes,
    }


def workers(spans: pd.DataFrame) -> pd.DataFrame:
    """Each worker: its state and jobs now, since when, and so far its minutes taking jobs, busy and idle, and its
    usage (busy / taking jobs)."""
    if spans.empty:
        return pd.DataFrame(columns=WORKER_COLUMNS)
    spans = spans.assign(minutes=(spans["stop"] - spans["start"]).dt.total_seconds() / 60)
    rows = []
    for name, mine in spans.groupby("worker", sort=True):
        last = mine.iloc[-1]
        # since when its state is the one it is in now, of its jobs too
        run = mine["state"].ne(mine["state"].shift()).cumsum()
        since = mine[run == run.iloc[-1]]["start"].iloc[0]
        busy = mine.loc[mine["state"] == "busy", "minutes"].sum()
        idle = mine.loc[mine["state"] == "idle", "minutes"].sum()
        rows.append(
            {
                "worker": name,
                "state": last["state"],
                "jobs": int(last["jobs"]) if pd.notna(last["jobs"]) else 0,
                "since": since,
                "minutes_taking": round(busy + idle, 1),
                "minutes_busy": round(busy, 1),
                "minutes_idle": round(idle, 1),
                "usage": round(busy / (busy + idle), 4) if busy + idle > 0 else None,
            }
        )
    return pd.DataFrame(rows, columns=WORKER_COLUMNS)


def spans(run_dir: Path) -> pd.DataFrame:
    """The workers' states as intervals, the last ones up to the latest cluster state observed; computed once per
    version of the usage file and latest state, for the panels of a refresh ask at once."""
    path = run_dir / "vitro" / "workers.jsonl"
    if not path.exists():
        return intervals(changes(run_dir), pd.Timestamp.now(tz="UTC"))
    stat = path.stat()
    return computed(run_dir, stat.st_mtime_ns, stat.st_size, latest_observed(run_dir)).copy()


@lru_cache(maxsize=4)
def computed(run_dir: Path, mtime: int, size: int, end: pd.Timestamp | None) -> pd.DataFrame:
    table = changes(run_dir)
    return intervals(
        table, end or (table["time"].max() if not table.empty else pd.Timestamp.now(tz="UTC"))
    )
