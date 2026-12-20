"""What the live twin has computed so far, read from its windows of operation.

Every window (simulator/opendc/run_<N>/) re-simulates the trace from the start with the topology of that moment;
metadata.json is written last, so a window without it is still running. On a live run, a window after a scale
change (changed.json) simulates only the jobs the cluster had not finished by then: the others keep the result of
the last window before it (kept).
"""

import json
import os
import threading
from functools import cache, lru_cache
from itertools import pairwise
from pathlib import Path

import numpy as np
import pandas as pd
from odt_common.odc_runner import scheduler_of

from api.hosts import summary

SERVICE = ("hosts_up", "tasks_pending", "tasks_active", "tasks_completed")
HOST = (
    "core_count",
    "cpu_capacity",
    "cpu_demand",
    "cpu_utilization",
    "tasks_running",
    "power_draw",
    "embodied_carbon",
)
# The CO2 zones: Electricity Maps carbon intensity traces inside the containers; SURF's twin starts on NL
CARBON_TRACES = {
    zone: f"/app/workload/carbon_zones/{zone}.parquet" for zone in ("NL", "PL", "DE", "RO")
}
# the settings whose changes are decisions, as the markers name them
CHANGES = {
    "servers": "Hosts",
    "calibration_factor": "Power model r",
    "carbon_zone": "CO₂ zone",
    "scheduler": "Scheduler",
}
# who makes each decision: r is the self-calibrator's, the rest the operator's, from the control panel
AUTOMATIC, MANUAL = "Automatic", "Manual"
# the grid of each CO2 zone, as a reader knows it
ZONES = {"NL": "Netherlands", "PL": "Poland", "DE": "Germany", "RO": "Romania"}
# what each of OpenDC's placement schedulers prefers, for a new job
PLACEMENT = {
    "Mem": "most free memory first",
    "CoreMem": "most free memory per core first",
    "ActiveServers": "busiest hosts first, packing jobs",
    "ActiveServersInv": "least busy hosts first, spreading jobs",
    "ProvisionedCores": "by cores already provisioned",
    "Random": "a random host",
}
PERIODS = {"minute": "min", "hour": "h", "day": "D", "week": "W-MON", "month": "MS", "year": "YS"}
LOCK = threading.Lock()  # the panels of a dashboard ask at once; a new window is computed once
# hosts per CPU utilization bucket [%]
LOWS = range(0, 100, 20)
BUCKETS = [f"cpu_{low}_{low + 20}" for low in LOWS]


DONE: dict[
    Path, frozenset[Path]
] = {}  # the complete windows of each run: a complete window never changes


def windows(run_dir: Path) -> list[Path]:
    """The complete windows by simulated time, including runs whose window numbers restarted."""
    folder = run_dir / "simulator" / "opendc"
    known = DONE.get(folder, frozenset())
    names = os.listdir(folder) if folder.exists() else []
    new = {
        folder / n for n in names if n.startswith("run_") and n.removeprefix("run_").isdigit()
    } - known
    done = set()
    for window in new:
        try:
            end_time(window)
        except (OSError, ValueError, KeyError):
            continue  # the simulator may still be writing metadata
        done.add(window)
    if done:
        known = DONE[folder] = known | done
    return sorted(known, key=lambda w: (end_time(w), int(w.name.removeprefix("run_"))))


@cache  # a complete window never changes
def end_time(window: Path) -> pd.Timestamp:
    return pd.to_datetime(
        json.loads((window / "metadata.json").read_text())["simulated_time"], utc=True
    )


def slices(run_dir: Path):
    """Each complete window with its own slice of time, (start, end]: from the previous window's end to its own."""
    start = pd.Timestamp(0, tz="UTC")
    for window in windows(run_dir):
        end = end_time(window)
        yield window, start, end
        start = end


def topology(window: Path) -> dict:
    """The topology the window used, as OpenDC read it."""
    return json.loads((window / "input" / "topology.json").read_text())


def setup(topology: dict) -> dict:
    """Servers, power-model exponent r, and carbon zone of a topology; no zone without a power source,
    as for the topology dc-vitro builds from an in-vitro datacenter."""
    cluster = topology["clusters"][0]
    hosts = cluster["hosts"]
    source = cluster.get("powerSource")
    return {
        "servers": " + ".join(summary(host) for host in hosts),
        "hosts": hosts[0]["count"],  # of the first group, the control panel's Hosts
        "calibration_factor": hosts[0]["cpuPowerModel"]["calibrationFactor"],
        "carbon_zone": zone(source["carbonTracePath"]) if source else None,
    }


@cache
def settings(window: Path) -> dict:
    """The setup and the scheduler the window ran with."""
    experiment = json.loads((window / "input" / "experiment.json").read_text())
    return setup(topology(window)) | {"scheduler": scheduler_of(experiment)}


def zone(path: str) -> str:
    """The CO2 zone of a carbon trace; another trace (e.g., of an older run) by its file name."""
    return next((zone for zone, trace in CARBON_TRACES.items() if trace == path), Path(path).stem)


def output(window: Path, name: str) -> Path:
    """One OpenDC output file of the window: host, powerSource, and service in output/now/ (up to
    the window's end), task in output/future/ (the jobs to their end); in an older run, one folder."""
    return next(window.glob(f"output/*/raw-output/0/seed=0/{name}.parquet"))


def ms(time: pd.Timestamp) -> int:
    return round(time.timestamp() * 1000)


def read(window: Path, name: str, columns: tuple, start: pd.Timestamp, end: pd.Timestamp):
    """The rows of one OpenDC output file of the window in (start, end], with UTC timestamps."""
    rows = [("timestamp_absolute", ">", ms(start)), ("timestamp_absolute", "<=", ms(end))]
    df = pd.read_parquet(
        output(window, name), columns=["timestamp_absolute", *columns], filters=rows
    )
    df.insert(0, "timestamp", pd.to_datetime(df.pop("timestamp_absolute"), unit="ms", utc=True))
    return df


@cache
def cluster_slice(window: Path, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """The cluster per sample in (start, end]: the window's service, host, and power source output, joined."""
    hosts = read(window, "host", HOST, start, end)
    hosts["cpu_demand_cores"] = hosts["cpu_demand"] / hosts["cpu_capacity"] * hosts["core_count"]
    hosts["in_use"] = hosts["tasks_running"] > 0
    hosts["idle_power_kw"] = hosts["power_draw"].where(~hosts["in_use"], 0) / 1000
    edges = [low / 100 for low in LOWS] + [np.inf]
    hosts["bucket"] = pd.cut(hosts["cpu_utilization"], edges, right=False, labels=BUCKETS)
    by_time = hosts.groupby("timestamp")
    cpu = by_time["cpu_utilization"]
    busy = hosts[hosts["in_use"]].groupby("timestamp")["cpu_utilization"]
    per_time = pd.DataFrame(
        {
            "hosts_in_use": by_time["in_use"].sum(),
            "idle_power_kw": by_time["idle_power_kw"].sum(),  # of the hosts running no job
            "cpu_utilization": cpu.mean(),
            # most hosts are idle: over all of them, the median is 0
            "cpu_utilization_busy_median": busy.median(),
            "cpu_demand_cores": by_time["cpu_demand_cores"].sum(),
            "cpu_capacity_cores": by_time["core_count"].sum(),
            "embodied_carbon": by_time["embodied_carbon"].sum(),
        }
    ).join(hosts.groupby(["timestamp", "bucket"], observed=False).size().unstack())
    power = read(window, "powerSource", ("energy_usage", "carbon_emission"), start, end)
    service = read(window, "service", SERVICE, start, end)
    # the jobs finished before a scale change, which the window no longer simulates, as the window before ran them
    done = np.sort(kept(window)["finish"].to_numpy())
    service["tasks_completed"] += np.searchsorted(done, service["timestamp"].to_numpy(), "right")
    return service.merge(per_time.reset_index(), on="timestamp").merge(power, on="timestamp")


def cluster(run_dir: Path) -> pd.DataFrame:
    """The cluster over time, each window contributing its own slice."""
    with LOCK:
        return stitch(tuple(slices(run_dir)))


@lru_cache(maxsize=1)  # the panels of one dashboard refresh ask for the same windows
def stitch(slices: tuple) -> pd.DataFrame:
    cluster = pd.concat([cluster_slice(*s) for s in slices], ignore_index=True)
    # per sample, in J and g
    cluster["energy_kwh"] = cluster.pop("energy_usage") / 3.6e6
    cluster["co2_kg"] = cluster.pop("carbon_emission") / 1000
    cluster["embodied_co2_kg"] = cluster.pop("embodied_carbon") / 1000
    return cluster


def totals(run_dir: Path, period: str) -> pd.DataFrame:
    """Energy, CO2, and embodied CO2 per calendar period, the last one up to the twin's time."""
    by_period = cluster(run_dir).resample(
        PERIODS[period], on="timestamp", closed="left", label="left"
    )
    return by_period[["energy_kwh", "co2_kg", "embodied_co2_kg"]].sum().reset_index()


@lru_cache(maxsize=2)  # the latest window, asked for by several panels
def job_times(window: Path) -> pd.DataFrame:
    """Each job of the window with its submit, start, and finish time (UTC)."""
    columns = {"submission_time": "submit", "schedule_time": "start", "finish_time": "finish"}
    tasks = pd.read_parquet(
        output(window, "task"), columns=["timestamp", "timestamp_absolute", "task_id", *columns]
    )
    # a row per job and sample; the last has its times, which count from the trace start
    tasks = tasks.drop_duplicates("task_id", keep="last")
    t0 = tasks["timestamp_absolute"].iloc[0] - tasks["timestamp"].iloc[0]
    times = {
        new: pd.to_datetime(t0 + tasks[old], unit="ms", utc=True) for old, new in columns.items()
    }
    return pd.DataFrame({"task_id": tasks["task_id"], **times})


@cache
def kept(window: Path) -> pd.DataFrame:
    """The jobs the cluster finished before the last scale change, which the window does not simulate: with
    the times of the last window before the change (and of the changes before it), or, for those no window had
    yet (done), the times the cluster ran them; none on a replay."""
    changed = window / "changed.json"
    if not changed.exists():
        return job_times(window).iloc[:0]
    change = json.loads(changed.read_text())
    earlier = every_job(window.parent / change["before"])
    if done := change.get("done"):
        done = pd.DataFrame(done)
        for time in ("submit", "start", "finish"):
            done[time] = pd.to_datetime(done[time], utc=True, format="ISO8601")
        earlier = pd.concat([earlier, done], ignore_index=True)
    return earlier[~earlier["task_id"].isin(job_times(window)["task_id"])]


def every_job(window: Path) -> pd.DataFrame:
    """The jobs the window simulates and those it keeps from before a scale change."""
    return pd.concat([job_times(window), kept(window)], ignore_index=True)


@cache
def window_scheduling(window: Path, start: pd.Timestamp, end: pd.Timestamp) -> dict:
    jobs = every_job(window)
    started = jobs["start"].between(start, end, "right")
    waited = (jobs["start"] - jobs["submit"]).dt.total_seconds() / 60
    return {
        "timestamp": end,
        "completion_h": (job_times(window)["finish"].max() - end).total_seconds() / 3600,
        "queue_median_min": waited[started].median(),
        # of all the jobs started by the end of the window
        "started_in_10_min_pct": (waited[jobs["start"] <= end] <= 10).mean() * 100,
    }


def scheduling(run_dir: Path) -> pd.DataFrame:
    """Per window: the time until all jobs submitted so far are done, and the time in queue of the jobs that
    started in the window's own slice."""
    with LOCK:
        return pd.DataFrame([window_scheduling(*s) for s in slices(run_dir)])


def arrivals(run_dir: Path) -> pd.DataFrame:
    """Jobs submitted per hour so far, from the trace."""
    submitted = every_job(windows(run_dir)[-1]).resample("h", on="submit").size()
    return submitted.rename_axis("timestamp").rename("jobs").reset_index()


def jobs(run_dir: Path) -> pd.DataFrame:
    """The jobs not done at the twin's time, as the latest window predicts them, the longest time left first."""
    window = windows(run_dir)[-1]
    now = end_time(window)
    jobs = job_times(window)
    left = jobs[jobs["finish"] > now]
    left["state"] = (left["start"] <= now).map({True: "running", False: "waiting"})
    left["time_left_h"] = (left["finish"] - now).dt.total_seconds() / 3600
    return left.sort_values("time_left_h", ascending=False)


@cache
def host_count(window: Path) -> int:
    """All the hosts the window ran, of every group."""
    return sum(host["count"] for host in topology(window)["clusters"][0]["hosts"])


def fit(
    run_dir: Path, old: float, new: float, by: pd.Timestamp
) -> tuple[float | None, float | None]:
    """The power error [%] (MAPE) of the old and the new r, from the last sweep of the calibrator that published the
    new r by the twin's time `by`; None where the calibrator did not record it (e.g., the old r is not on its grid)."""
    folder = run_dir / "calibrator"
    path = folder / "agg_results.parquet"
    if not path.exists():
        return None, None
    sweeps = pd.read_parquet(path)
    published = sweeps[
        sweeps["topology_changed"]
        & (sweeps["best_value"].round(2) == round(new, 2))
        & (sweeps["timestamp"] <= by)
    ]
    if published.empty:
        return None, None
    sweep = published.iloc[-1]
    metadata = folder / "opendc" / f"run_{int(sweep['run_number'])}" / "metadata.json"
    errors = json.loads(metadata.read_text())["mape_values"] if metadata.exists() else {}
    before = errors.get(f"{old:.2f}")
    known = before is not None and np.isfinite(before)
    return (before if known else None), float(sweep["best_mape"])


def grid(zone: str | None) -> str:
    """A CO2 zone by its country, e.g., Romania (RO); another one (an older run's trace) by its name."""
    return f"{ZONES[zone]} ({zone})" if zone in ZONES else str(zone or "none")


def described(run_dir: Path, key: str, old, new, by: pd.Timestamp, hosts: tuple[int, int]) -> str:
    """A decision as a person reads it: what changed, from what to what, and how much or why."""
    name = CHANGES[key]
    if key == "servers":
        before, after = hosts
        text = f"{name}: {old} → {new}"
        return text + (
            f" ({(after - before) / before:+.0%} hosts)" if before and before != after else ""
        )
    if key == "calibration_factor":
        text = (
            f"{name}: {old:.1f} → {new:.1f}, the self-calibrator's best fit to the measured power"
        )
        error_before, error_after = fit(run_dir, old, new, by)
        if error_after is None:
            return text
        if error_before is None:
            return text + f" (power error {error_after:.1f}%)"
        return text + f" (power error {error_before:.1f}% → {error_after:.1f}%)"
    if key == "carbon_zone":
        return f"{name}: {grid(old)} → {grid(new)}, the workload runs on another grid"
    placement = f", {PLACEMENT[new]}" if new in PLACEMENT else ""
    return f"{name}: {old} → {new}{placement}"


EVENT_COLUMNS = ["time", "kind", "text", "by"]


def events(run_dir: Path) -> pd.DataFrame:
    """Topology changes, at the end of the last window before them (from there on, the twin runs the new one), what
    they are (`kind`, the setting), as a person reads them, and who made them: r is the calibrator's (automatic),
    the rest the operator's, from the control panel (manual). With an in-vitro datacenter, its hosts are the
    workers dc-vitro observes: a change of them is no decision (the scale decisions are), so it is none."""
    keys = [key for key in CHANGES if key != "servers" or not (run_dir / "vitro").is_dir()]
    rows = []
    for before, after in pairwise(windows(run_dir)):
        old, new = settings(before), settings(after)
        hosts = (host_count(before), host_count(after))
        for key in keys:
            if old[key] != new[key]:
                rows.append(
                    {
                        "time": end_time(before),
                        "kind": key,
                        "text": described(run_dir, key, old[key], new[key], end_time(after), hosts),
                        "by": AUTOMATIC if key == "calibration_factor" else MANUAL,
                    }
                )
    return pd.DataFrame(rows, columns=EVENT_COLUMNS)


def scaled(run_dir: Path) -> pd.DataFrame:
    """The scale decisions on the in-vitro datacenter (dc-vitro's vitro/decisions.jsonl), at the time they were
    made, by whom: a decider's (Automatic) or the operator's (Manual). A worker cordoned or uncordoned, why that
    worker, and why to scale; a dry run's only logged, not executed; a change kubectl failed, with its error, or
    that did not hold when read again. A decision that changed nothing is none."""
    path = run_dir / "vitro" / "decisions.jsonl"
    lines = path.read_text().splitlines() if path.exists() else []
    rows = [
        {
            "time": pd.Timestamp(decision["time"]),
            "kind": decision["action"],
            "text": described_scale(decision),
            "by": decision.get("by") if decision.get("by") in (AUTOMATIC, MANUAL) else MANUAL,
        }
        for decision in map(record, lines)
        if decision and (decision.get("node") or decision.get("error"))
    ]
    return pd.DataFrame(rows, columns=EVENT_COLUMNS)


def described_scale(decision: dict) -> str:
    """A scale decision as a person reads it: what, on which worker and why it, why to scale, and who decided,
    e.g., Workers: cordon cloud1, idle; queue empty for 10 min (queue-policy, dry run, only logged)."""
    node = f" {decision['node']}" if decision.get("node") else ""
    text = f"Workers: {decision['action']}{node}, {decision['reason']}"
    if decision.get("cause"):
        text += f"; {decision['cause']}"
    if decision.get("error"):
        text += f"; failed: {decision['error']}"
    elif decision.get("confirmed") is False:
        text += f"; not confirmed, the node is not {decision['action']}ed"
    notes = [decision["decider"]] if decision.get("decider") else []
    if decision.get("dry_run") and not decision.get("error"):
        notes.append("dry run, only logged")
    return text + (f" ({', '.join(notes)})" if notes else "")


def automation(run_dir: Path) -> str:
    """Whether automated decisions apply, as dc-vitro last saved it (vitro/automation.json): On; Paused; Held until (after a manual change); Cooling until (after any change); – without the
    in-vitro datacenter."""
    path = run_dir / "vitro" / "automation.json"
    status = record(path.read_text()) if path.exists() else None
    if not status:
        return "–"
    if not status.get("enabled"):
        return "Paused"
    for key, name in (("held_until", "Held"), ("cooling_until", "Cooling")):
        until = status.get(key) and pd.Timestamp(status[key])
        if until and until > pd.Timestamp.now(
            tz="UTC"
        ):  # saved at the change: it may have passed since
            return f"{name} until {until:%H:%M:%S}"
    return "On"


def record(line: str | bytes) -> dict | None:
    """A line of a JSONL file as a record; None for one that is not (e.g., still being written), so that one
    line never breaks the panels that read the file."""
    try:
        found = json.loads(line)
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


def lines(path: Path) -> list[dict]:
    """The records of a JSONL file, the one reader of the API's: whole lines only, so a line still being written
    (no end yet) or a broken one is left out; read once per version of the file (its time and size), so a query
    after the line is whole has it. None without the file."""
    if not path.exists():
        return []
    stat = path.stat()
    return read_lines(path, stat.st_mtime_ns, stat.st_size)


@lru_cache(maxsize=16)
def read_lines(path: Path, mtime: int, size: int) -> list[dict]:
    with path.open("rb") as file:
        whole = file.read(size).split(b"\n")[:-1]  # after the last end of a line: one not ended yet
    return [found for found in map(record, whole) if found]


def decisions(run_dir: Path) -> pd.DataFrame:
    """Every decision, in time: the twin's topology changes and the scale decisions on the datacenter."""
    found = [table for table in (events(run_dir), scaled(run_dir)) if not table.empty]
    if not found:
        return pd.DataFrame(columns=EVENT_COLUMNS)
    return pd.concat(found, ignore_index=True).sort_values("time", kind="stable")


def last_observed(run_dir: Path) -> dict | None:
    """The latest cluster state dc-vitro observed (its counts, vitro/observed.jsonl); None for a replayed workload,
    or before the first one."""
    path = run_dir / "vitro" / "observed.jsonl"
    if not path.exists() or not path.stat().st_size:
        return None
    with path.open("rb") as file:  # the end only: the file grows with every cluster state
        file.seek(max(0, path.stat().st_size - 4096))
        lines = file.read().splitlines()
    # the last whole record: the last line may still be being written, the first one cut by the seek
    return next(filter(None, map(record, reversed(lines))), None)


def workers(run_dir: Path) -> str:
    """The in-vitro datacenter's workers that take jobs, of all, as dc-vitro last observed them, e.g. 3 of 4; – for
    a replayed workload, or before the first cluster state."""
    last = last_observed(run_dir)
    if last is None:
        return "–"
    taking, everyone = last.get("workers_taking_jobs"), last.get("workers")
    return "–" if taking is None or everyone is None else f"{taking} of {everyone}"


def accuracy(run_dir: Path, power: pd.DataFrame, minutes: int = 60) -> pd.DataFrame:
    """Per period of `minutes`: the MAPE [%] of OpenDT's power vs. the measured power, the mean error [kW] (above 0,
    OpenDT predicts more), the error [%] of the energy so far, and the r the twin ran with by then."""
    # no measured power to compare with, as for an in-vitro datacenter
    if power.empty or power["actual_power"].isna().all():
        return pd.DataFrame(columns=["timestamp", "mape", "error_kw", "energy_error_pct", "r"])
    period = f"{minutes}min"
    by_period = power["timestamp"].dt.floor(period)
    error = power["simulated_power"] - power["actual_power"]
    per_period = (
        pd.DataFrame({"mape": error.abs() / power["actual_power"] * 100, "error_kw": error / 1000})
        .groupby(by_period)
        .mean()
    )
    # the samples are evenly spaced, so their sums stand for the energy
    so_far = power.groupby(by_period)[["simulated_power", "actual_power"]].sum().cumsum()
    per_period["energy_error_pct"] = (so_far["simulated_power"] / so_far["actual_power"] - 1) * 100
    r = pd.Series({end_time(w): settings(w)["calibration_factor"] for w in windows(run_dir)})
    per_period["r"] = r.resample(period).last().reindex(per_period.index).ffill()
    return per_period.reset_index(names="timestamp")


def status(run_dir: Path) -> dict:
    """The twin's current time and topology, from the latest complete window."""
    window = windows(run_dir)[-1]
    return {"twin_time": end_time(window), **settings(window)}
