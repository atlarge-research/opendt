"""OpenDT API - FastAPI Application for datacenter simulation data."""

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

import pandas as pd
from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse, Response
from odt_common import load_config_from_env
from odt_common.config import DynamicConfigEvent, WorkloadContext
from odt_common.models.topology import (
    CPU,
    Cluster,
    Host,
    Memory,
    MseCPUPowerModel,
    PowerSource,
    Topology,
)
from odt_common.utils import get_kafka_producer
from odt_common.utils.kafka import send_message
from pydantic import BaseModel, Field, model_validator

from api import (
    carbon_query,
    cpu,
    data_dir,
    decider,
    goal,
    hosts,
    levers,
    power_query,
    prefabs,
    startup,
    twin,
    usage,
)
from api.carbon_query import CarbonDataResponse
from api.power_query import PowerDataResponse


@asynccontextmanager
async def lifespan(app: FastAPI):
    """The configuration and one Kafka producer for all requests; compose starts the API once Kafka is up."""
    app.state.config = load_config_from_env()
    app.state.kafka_producer = get_kafka_producer()
    # the runtime settings the control panel sent, by field (until then, the configured ones apply)
    app.state.settings = {}
    app.state.topology = None  # the simulated topology sent last
    yield
    app.state.kafka_producer.close()


app = FastAPI(
    title="OpenDT API",
    description="Open Digital Twin - REST API for datacenter simulation",
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/", include_in_schema=False)
async def root():
    """Redirect root to API documentation."""
    return RedirectResponse(url="/docs")


@app.get("/health")
async def health_check():
    return {"status": "healthy"}


# Default topology for Swagger UI (matches SURF data)
DEFAULT_TOPOLOGY = Topology(
    clusters=[
        Cluster(
            name="C01",
            hosts=[
                Host(
                    name="H01",
                    count=277,
                    cpu=CPU(coreCount=16, coreSpeed=2100.0),
                    memory=Memory(memorySize=128000000),
                    cpuPowerModel=MseCPUPowerModel(
                        modelType="mse",
                        power=300.0,
                        idlePower=25.0,
                        maxPower=174.0,
                        calibrationFactor=4.0,
                    ),
                )
            ],
            powerSource=PowerSource(carbonTracePath="/app/workload/carbon_zones/NL.parquet"),
        )
    ]
)

# Example for OpenAPI docs
DEFAULT_TOPOLOGY_EXAMPLE = DEFAULT_TOPOLOGY.model_dump(mode="json")


@app.put("/api/topology")
async def update_topology(
    topology: Annotated[
        Topology,
        Body(
            description="Datacenter topology configuration",
            openapi_examples={
                "default": {
                    "summary": "SURF datacenter topology",
                    "description": "Default SURF topology: 277 hosts, 16 cores each @ 2.1 GHz",
                    "value": DEFAULT_TOPOLOGY_EXAMPLE,
                }
            },
        ),
    ],
):
    """Publish a new simulated topology; the simulator runs it from its next window of operation."""
    app.state.topology = topology.model_dump(mode="json")
    topic_name = publish("sim_topology", app.state.topology, key="topology")

    return {
        "status": "updated",
        "message": f"Topology published to {topic_name}",
        "clusters": len(topology.clusters),
        "total_hosts": topology.total_host_count(),
        "total_cores": topology.total_core_count(),
        "topic": topic_name,
    }


@app.get("/api/power", response_model=PowerDataResponse)
def get_power_data(
    interval_seconds: int = Query(60, gt=0, le=3600, description="Sampling interval [s]"),
    start_time: datetime | None = Query(None, description="Optional start time (ISO 8601)"),
):
    """The measured and the simulated power (simulator/agg_results.parquet), aligned to one interval and clipped to
    the shorter series."""
    return answer(power, interval_seconds, start_time)


@app.get("/api/co2_emission", response_model=CarbonDataResponse)
def get_carbon_emission_data(
    interval_seconds: int = Query(60, gt=0, le=3600, description="Sampling interval [s]"),
    start_time: datetime | None = Query(None, description="Optional start time (ISO 8601)"),
):
    """The simulated CO2 emissions: power draw [W] x carbon intensity [gCO2/kWh] / 1000 = gCO2/h."""
    return answer(carbon, interval_seconds, start_time)


def results() -> int | None:
    """The version of the simulator's results, which it rewrites after each window: the key of the caches below,
    which compute once per version and interval, though several panels ask at each refresh."""
    path = run_dir() / "simulator" / "agg_results.parquet"
    return path.stat().st_mtime_ns if path.exists() else None


@lru_cache(maxsize=8)
def power(
    version: int | None, interval_seconds: int, start_time: datetime | None
) -> PowerDataResponse:
    return power_query.query(run_dir(), workload(), interval_seconds, start_time)


@lru_cache(maxsize=8)
def carbon(
    version: int | None, interval_seconds: int, start_time: datetime | None
) -> CarbonDataResponse:
    return carbon_query.query(run_dir(), interval_seconds, start_time)


def answer(query, interval_seconds: int, start_time: datetime | None):
    """The query of the latest results: 404 before the twin's first, 400 for a series it cannot give."""
    try:
        return query(results(), interval_seconds, start_time)
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


def workload() -> WorkloadContext:
    """The workload mounted into the container: its trace, measured power, and carbon trace."""
    return WorkloadContext(workload_dir=Path(os.getenv("WORKLOAD_DIR", "/app/workload")))


def run_dir() -> Path:
    return data_dir() / os.getenv("RUN_ID", "")


def twin_run() -> Path:
    """The run folder of this twin; 404 until its first window of operation is complete."""
    if not twin.windows(run_dir()):
        raise HTTPException(status_code=404, detail="No window of operation is complete yet")
    return run_dir()


def publish(topic: str, message: dict, key: str | None = None) -> str:
    """Send a message to one of OpenDT's Kafka topics, by its name in the configuration; returns the topic."""
    name = app.state.config.kafka.topics[topic].name
    send_message(producer=app.state.kafka_producer, topic=name, message=message, key=key)
    return name


@app.get("/api/progress")
def get_progress():
    """While the twin starts: the step it is at and a tip; nothing once its first window is complete."""
    return {"data": startup.progress(run_dir(), time.time())}


@app.get("/api/status")
def get_status():
    """The control panel's values, flat: the last simulated window, the dashboard clock, and runtime settings."""
    config = app.state.config
    run = run_dir()
    observed = (run / "vitro").is_dir()
    configured = {
        "speed_factor": config.global_config.speed_factor,
        "calibration": config.global_config.calibration_enabled,
        # the in-vitro datacenter's workers that take jobs, and whether a scale decision runs kubectl
        "workers": twin.workers(run),
        "scale_mode": "Dry run" if config.services.dc_vitro.dry_run else "Live",
        "automation": twin.automation(run),
        # the namespace of the service the in-vitro datacenter is connected to (dc-vitro.namespace)
        "namespace": config.services.dc_vitro.namespace if observed else "–",
        # the in-vitro datacenter's CPU profiles calibrate themselves: the Dashboard shows that calibration in
        # place of the power draw's, which only a replayed workload has
        "cpu_calibration": "on" if config.services.simulator.cpu_profiles else "off",
        "calibration_card": "CPU calibration"
        if config.services.simulator.cpu_profiles
        else "Accuracy",
    }
    if calibrator := config.services.calibrator:  # no calibrator, none of its settings
        configured |= {
            "parallel_simulations": calibrator.max_parallel_workers,
            "calibration_min": calibrator.min_value,
            "calibration_max": calibrator.max_value,
            "calibration_points": calibrator.linspace_points,
            "mape_window": calibrator.mape_window_minutes,
        }
    if twin.windows(run):
        simulated = twin.status(run)
        simulated["twin_time"] = simulated["twin_time"].isoformat()
        status = {**configured, **app.state.settings, **simulated}
    else:
        start = twin.setup(json.loads(workload().topology_file.read_text()))
        status = {**configured, **start, **app.state.settings}
    return status | {
        "clock_mode": "observed" if observed else "simulated",
        "display_time": datetime.now(UTC).isoformat() if observed else status.get("twin_time"),
    }


def rows(table) -> Response:
    """A table of the twin for Infinity, {"data": [...]}; no rows until the first window of operation is complete."""
    run = run_dir()
    data = table(run).to_json(orient="records", date_format="iso") if twin.windows(run) else "[]"
    return Response(f'{{"data": {data}}}', media_type="application/json")


@app.get("/api/cluster")
def get_cluster(
    start: datetime | None = None,
    end: datetime | None = None,
    points: Annotated[int | None, Query(gt=0)] = None,
):
    """Hosts, jobs, CPU of the hosts (mean, median; demand vs. capacity in cores), and energy, CO2, and embodied
    CO2 per sample; with `points`, about that many, every so many samples counted from the latest."""

    def cut(run: Path) -> pd.DataFrame:
        cluster = twin.cluster(run).set_index("timestamp")[start:end].reset_index()
        return cluster.iloc[:: -max(1, len(cluster) // points)][::-1] if points else cluster

    return rows(cut)


@app.get("/api/datacenter")
def get_datacenter(
    start: datetime | None = None,
    end: datetime | None = None,
    points: Annotated[int, Query(gt=0)] = 1000,
    hours: Annotated[float | None, Query(gt=0)] = None,
    window: Literal["week", "day", "hours"] | None = None,
):
    """The in-vitro datacenter as dc-vitro observes it: per cluster state, the jobs waiting and running,
    and the workers, all and those that take jobs; about `points` of them, counted from the latest. With
    `hours`, those of the last hours by the clock, whatever `start` and `end` (the twin's time) say, after
    a row without values at the window's start. The relative shortcut `window` selects 6 hours with
    `hours` and 24 hours with `day` or `week`. With neither shortcut the dashboard uses `start` and
    `end` for the same range as its other plots. No rows for a replayed workload."""
    found = twin.lines(run_dir() / "vitro" / "observed.jsonl")
    if not found:
        return Response('{"data": []}', media_type="application/json")
    hours = hours or (window and (6 if window == "hours" else 24))
    if hours:
        start, end = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=hours), None
    start, end = utc(start), utc(end)
    observed = pd.DataFrame(found)
    observed["timestamp"] = pd.to_datetime(observed["timestamp"], utc=True, format="ISO8601")
    observed = observed.set_index("timestamp").sort_index()[start:end]
    observed = observed.iloc[:: -max(1, len(observed) // points)][::-1]
    if hours:
        observed = pd.concat([pd.DataFrame(index=pd.DatetimeIndex([start])), observed])
    observed = observed.rename_axis("timestamp").reset_index()
    data = observed.to_json(orient="records", date_format="iso")
    return Response(f'{{"data": {data}}}', media_type="application/json")


def utc(time: datetime | None) -> pd.Timestamp | None:
    """A time of a query as UTC; one without a zone is taken for UTC."""
    if time is None:
        return None
    stamp = pd.Timestamp(time)
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


def thinned(table: pd.DataFrame, points: int) -> pd.DataFrame:
    """About `points` rows, every so many counted from the latest, so the latest is always one."""
    return table.iloc[:: -max(1, len(table) // points)][::-1]


def policy():
    """What the decision maker aims for: the adaptation goal, as configured for the simulator."""
    return app.state.config.services.simulator.decision


def cpu_profiles() -> dict[str, float]:
    return app.state.config.services.simulator.cpu_profiles or {}


@app.get("/api/cpu/calibration")
def get_cpu_calibration():
    """Per kind of job with a CPU profile: the profile now, the valid measurements in the last 10 minutes and the
    latest check (it checks every 5 s at most), as of the latest check; the latest update, from → to, and when. A
    check that leaves the profile as it was is no update. None without CPU profiles."""
    rows = cpu.calibration(run_dir(), cpu_profiles())
    return Response(json.dumps({"data": rows}), media_type="application/json")


@app.get("/api/cpu/profile")
def get_cpu_profile(start: datetime | None = None, end: datetime | None = None):
    """Per kind of job, its CPU profile from `start` to `end` (default: the last day): at `start`, at each
    update, and at `end`."""
    end_ = utc(end) or pd.Timestamp.now(tz="UTC")
    start_ = utc(start) or end_ - pd.Timedelta(days=1)
    rows = cpu.profile(run_dir(), cpu_profiles(), start_, end_)
    return Response(json.dumps({"data": rows}), media_type="application/json")


@app.get("/api/cpu/jobs")
def get_cpu_jobs(start: datetime | None = None, end: datetime | None = None):
    """The completed jobs from `start` to `end`, matched by their Kubernetes Job's uid (with OpenDC's task id and
    the observer's): each one's CPU time as measured in its container and as modeled (the profile it was simulated
    with, over the same run time), and their difference. `summary`: the jobs with both, their totals and
    difference, and the jobs without a measurement, counted on neither side (never as 0)."""
    if not cpu_profiles():
        return Response('{"summary": {}, "data": []}', media_type="application/json")
    summary, rows = cpu.jobs(run_dir(), utc(start), utc(end))
    body = json.dumps({"summary": summary, "data": rows})
    return Response(body, media_type="application/json")


@app.get("/api/goal")
def get_goal(
    minutes: Annotated[int, Query(ge=1, le=1440, description="The periods' width [min]")] = 1,
    recent: Annotated[
        float, Query(gt=0, le=1440, description="The recent shares' window [min]")
    ] = 10,
    start: datetime | None = None,
    end: datetime | None = None,
):
    """How the in-vitro datacenter meets the adaptation goal (goal_share of the jobs with their result within
    goal_seconds of their submission), from the jobs dc-vitro saw finish (vitro/tasks.jsonl) and those not done yet
    but already late (vitro/unfinished.json), which missed it all the same. `summary`: over every job so far and
    over the last `recent` minutes, the jobs, those finished and late not done yet, the share within the goal and
    whether it meets the goal, the turnarounds (median, p95, longest) and the mean wait; the jobs not done now. `data`: per period of `minutes` from `start` to
    `end`, by the jobs' completion, the jobs and the share within the goal in the period, over the last `recent`
    minutes, and so far; the median and p95 turnaround, the mean wait, and the goal's share. No jobs for a replayed
    workload."""
    goal_policy = policy()
    table = goal.jobs(run_dir(), goal_policy.goal_seconds)
    pending = len(goal.unfinished(run_dir(), goal_policy.goal_seconds))
    summary = goal.summary(table, goal_policy, pd.Timestamp.now(tz="UTC"), recent, pending)
    rows = goal.periods(table, goal_policy, minutes, recent, utc(start), utc(end))
    data = rows.to_json(orient="records", date_format="iso")
    return Response(
        f'{{"summary": {json.dumps(summary)}, "data": {data}}}', media_type="application/json"
    )


@app.get("/api/goal/jobs")
def get_goal_jobs(
    start: datetime | None = None,
    end: datetime | None = None,
    points: Annotated[int, Query(gt=0, description="The latest jobs at most")] = 2000,
):
    """Each job the goal counts from `start` to `end`, the latest `points`: a finished one at its completion, with its
    name and how it ended, its wait, run time, and turnaround [s]; a late one not done yet at the latest cluster
    state, with its age so far as `late_s` (Waiting or Running); whether it met the goal, and the goal's time, for
    its line."""
    goal_seconds = policy().goal_seconds
    table = goal.jobs(run_dir(), goal_seconds).set_index("timestamp")[utc(start) : utc(end)]
    table = table.tail(points).reset_index().assign(goal_seconds=goal_seconds)
    # a late job not done yet apart, as its age so far, so a plot shows it in a colour of its own
    table["late_s"] = table["turnaround_s"].where(~table["finished"].astype(bool))
    table["turnaround_s"] = table["turnaround_s"].where(table["finished"].astype(bool))
    data = table.to_json(orient="records", date_format="iso")
    return Response(f'{{"data": {data}}}', media_type="application/json")


@app.get("/api/usage")
def get_usage(
    minutes: Annotated[int, Query(ge=1, le=1440, description="The periods' width [min]")] = 1,
    recent: Annotated[
        float, Query(gt=0, le=1440, description="The recent usage's window [min]")
    ] = 10,
    start: datetime | None = None,
    end: datetime | None = None,
):
    """How the in-vitro datacenter's workers are used (vitro/workers.jsonl): busy (taking jobs, with one), idle
    (taking jobs, none), draining (cordoned, finishing one), cordoned, or not ready. `summary`: the workers in each
    state now, the usage (busy / taking jobs) now, over the last `recent` minutes and so far, weighted by time, and
    the worker-minutes taking jobs, busy, and idle so far. `data`: per period of `minutes` from `start` to `end`,
    the mean workers in each state, those taking jobs, and the usage. Empty for a replayed workload."""
    spans = usage.spans(run_dir())
    summary = usage.summary(spans, recent)
    rows = usage.periods(spans, minutes, utc(start), utc(end))
    data = rows.to_json(orient="records", date_format="iso")
    return Response(
        f'{{"summary": {json.dumps(summary)}, "data": {data}}}', media_type="application/json"
    )


@app.get("/api/usage/workers")
def get_usage_workers():
    """Each worker of the in-vitro datacenter: its state and jobs now and since when, and so far its minutes taking
    jobs, busy and idle, and its usage (busy / taking jobs)."""
    data = usage.workers(usage.spans(run_dir())).to_json(orient="records", date_format="iso")
    return Response(f'{{"data": {data}}}', media_type="application/json")


def sends() -> bool:
    """Whether the decision maker sends its ups and downs to the scale API, or only recommends them."""
    return bool(app.state.config.services.simulator.decide_url)


@app.get("/api/decision")
def get_decision(at: datetime | None = None):
    """The decision maker's evaluation in force at `at` (the latest by default), in full. `summary`: what it saw
    (workers taking jobs, jobs waiting, running, arrived and forecast, the load in workers and the horizon, and
    why that far), what it recommended and why, what came of it (Applied to which workers, Refused by a rail,
    Unchanged, Failed; Kept for a same; Recommended only without a scale API), and the goal it plans for. `data`:
    its scenarios, each with its workers, jobs, the share within the goal, whether it meets the plan's share, and
    the recommended one (★). Empty while the decision maker is off."""
    decision = decider.latest(run_dir(), sends(), utc(at))
    goal_policy = policy()
    if decision["summary"]:
        decision["summary"] |= {
            "goal_seconds": goal_policy.goal_seconds,
            "goal_share": goal_policy.goal_share,
            "plan_share": goal_policy.plan_share,
            "down_after_s": goal_policy.down_after_seconds,
            "idle_reserve": goal_policy.idle_reserve,
        }
    return decision


@app.get("/api/decision/history")
def get_decision_history(
    start: datetime | None = None,
    end: datetime | None = None,
    changes: Annotated[
        bool, Query(description="Only the evaluations that recommended an up or a down")
    ] = False,
    collapse: Annotated[
        bool, Query(description="A run of the same decision with the same outcome as one row")
    ] = False,
    points: Annotated[int, Query(gt=0, description="About this many, from the latest")] = 1000,
    limit: Annotated[int | None, Query(gt=0, description="The latest this many only")] = None,
):
    """A row per evaluation of the decision maker from `start` to `end`: the workers taking jobs and those
    recommended, the jobs waiting, running and forecast, the load and the horizon, each scenario's share of jobs
    within the goal (share_down, share_same, share_up, share_up_2, share_up_3) and the share a scenario has to
    reach (plan_share), what it recommended, what came of it, and why. With `collapse`, a run of the same decision
    with the same outcome (e.g., a down refused every 30 s for an hour) is one row: the first, with the last one's
    time (`until`) and how many they were (`repeats`). About `points` rows, counted from the latest; with `limit`,
    only the latest so many."""
    table = decider.history(run_dir(), sends(), utc(start), utc(end), changes, collapse)
    table["plan_share"] = policy().plan_share  # a line for the scenarios' shares to reach
    table = table.tail(limit) if limit else thinned(table, points)
    data = table.to_json(orient="records", date_format="iso")
    return Response(f'{{"data": {data}}}', media_type="application/json")


@app.get("/api/totals")
def get_totals(period: Literal[tuple(twin.PERIODS)] = "day"):
    """Energy [kWh], CO2 [kg], and embodied CO2 [kg] per period; the last period runs up to the twin's time."""
    return rows(lambda run: twin.totals(run, period))


@app.get("/api/scheduling")
def get_scheduling():
    """Per window: hours until all jobs submitted so far are done, and the median time in queue [min]."""
    return rows(twin.scheduling)


@app.get("/api/jobs")
def get_jobs():
    """The jobs not done yet, with their predicted start and finish, and the hours left."""
    return rows(twin.jobs)


@app.get("/api/events")
def get_events(
    markers: Literal["on", "off"] = "on",
    by: Literal["Automatic", "Manual"] | None = None,
):
    """Changes of servers, r, carbon zone, and scheduler, and the workers cordoned or uncordoned, for markers on the
    graphs; none while switched off. With `by`, only the self-calibrator's (Automatic) or only the operator's
    (Manual), each marked in its own colour."""
    if markers == "off":
        return {"data": []}

    def made(run: Path) -> pd.DataFrame:
        events = twin.decisions(run)
        return events[events["by"] == by] if by else events

    return rows(made)


@app.get("/api/arrivals")
def get_arrivals():
    """Jobs submitted per hour so far."""
    return rows(twin.arrivals)


@app.get("/api/hosts")
def get_hosts():
    """The host groups the twin runs, or runs from its next window, as the Topology table shows them."""
    topology = app.state.topology
    if topology is None:
        windows = twin.windows(run_dir())
        if not windows:
            return {"data": []}
        topology = twin.topology(windows[-1])
    return {"data": hosts.rows(topology)}


@app.post("/api/hosts")
def edit_hosts(row: Annotated[hosts.Row, Query()]):
    """Save a row of the Topology table: a host group changed, added (no id), or removed (count 0)."""
    send_topology(row=row)
    return get_hosts()


@app.get("/api/components")
def get_components(part: Literal[tuple(prefabs.SHIPPED)]):
    """The names the Topology tables' lists offer: the prefab CPUs, GPUs (a host can also have none), or racks."""
    names = list(prefabs.parts(part))
    return {"data": [{"name": name} for name in (["None", *names] if part == "GPU" else names)]}


@app.get("/api/prefabs")
def get_prefabs(kind: Literal[tuple(prefabs.SHIPPED)]):
    """The prefab CPUs, GPUs, or racks to build the datacenter from."""
    return {
        "data": [{"id": name, "name": name, **part} for name, part in prefabs.parts(kind).items()]
    }


@app.post("/api/prefabs")
def edit_prefab(part: Annotated[prefabs.Part, Query()]):
    """Save a row of a prefabs table: a prefab changed, added (no id), or removed; 422 if it cannot be."""
    try:
        if part.remove:
            prefabs.remove(part.kind, part.id)
        else:
            prefabs.save(part.kind, part.id, part.model_dump(exclude_none=True))
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return get_prefabs(part.kind)


@app.get("/api/accuracy")
def get_accuracy(minutes: int = Query(60, ge=1, le=1440)):
    """Per period (an hour; 5 minutes for the MAPE now): the MAPE [%] and the mean error [kW] of OpenDT's power vs.
    the measured power, the error of the energy so far, and the r the twin ran with."""

    def table(run: Path) -> pd.DataFrame:
        version = results()
        if version is None:  # the first window is done, its power not yet written
            return pd.DataFrame()
        with twin.LOCK:  # the panels ask at once: one computes, the others take its result
            return accuracy(run, version, minutes)

    return rows(table)


@lru_cache(maxsize=4)
def accuracy(run: Path, version: int, minutes: int) -> pd.DataFrame:
    points = power(version, 300, None).data
    return twin.accuracy(run, pd.DataFrame([point.model_dump() for point in points]), minutes)


def configure(setting: str, value) -> None:
    """A runtime setting of the twin's services, on the compacted sys.config topic, keyed by the setting."""
    event = DynamicConfigEvent(
        setting_key=setting, new_value=value, timestamp=datetime.now(UTC).isoformat(), source="api"
    )
    publish("system", event.model_dump(), key=setting)


def send_topology(**change) -> None:
    """A new simulated topology to the simulator, built on the one sent last; 422 if the twin cannot run it, 409 on
    a live run, whose topology is its cluster's (dc-vitro sends it with PUT /api/topology)."""
    if (run_dir() / "vitro").is_dir():
        raise HTTPException(status_code=409, detail="A live run's topology is its cluster's")
    latest = twin.topology(twin.windows(twin_run())[-1])
    try:
        app.state.topology = levers.topology(app.state.topology, latest, **change)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    publish("sim_topology", app.state.topology, key="topology")


@app.patch("/api/control")
def control(change: levers.Control):
    """Change the running twin: hosts and CO2 zone as a new simulated topology, the scheduler, the replay
    speed, and the calibrator's parallel simulations as runtime settings."""
    if levers.moves_topology(change):
        first = hosts.Row(id=1, count=change.hosts) if change.hosts else None
        send_topology(row=first, zone=change.carbon_zone)
    for field, value in change.model_dump(include=set(levers.SETTINGS), exclude_none=True).items():
        configure(levers.SETTINGS[field], value)
        app.state.settings[field] = value
    return get_status()


class Decision(BaseModel):
    """A scale decision on the in-vitro datacenter, made by a decider: automatically (by default), or by the
    operator (Manual), overriding. One worker fewer (down) or more (up) taking jobs, the one named or the one the
    rules pick, or every Ready but cordoned worker uncordoned (reset); `count` workers at once, picked one after
    the other (one with a named worker, or for a reset), under one cooldown; the decider's name and reason, for
    the Decisions log; a request id, the same for a retry, so it is never applied twice."""

    action: Literal["down", "up", "reset"]
    count: int | None = Field(None, ge=1, le=16)  # none: one
    decider: str = Field(pattern=r"^[\w.:@/-]{1,64}$")
    by: Literal["Automatic", "Manual"] = "Automatic"
    node: str | None = Field(None, pattern=r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
    reason: str | None = Field(None, max_length=2000)  # whole, as dc-vitro takes it
    request_id: str | None = Field(None, max_length=128)

    @model_validator(mode="after")
    def one_with_a_node(self) -> "Decision":
        if (self.count or 1) > 1 and (self.node or self.action == "reset"):
            raise ValueError("count is 1 with a named worker, and for a reset")
        return self


class Automation(BaseModel):
    enabled: bool


def vitro(method: str, path: str, body: dict | None = None):
    """Ask dc-vitro, which applies the decisions on the in-vitro datacenter: its answer; 502 with what failed
    (kubectl), 503 without the in-vitro datacenter (a replayed workload)."""
    url = f"{app.state.config.services.dc_vitro.control_url}{path}"
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    try:
        # dc-vitro polls the cluster first, then changes and reads again each node, each kubectl call up to 30 s
        with urllib.request.urlopen(request, timeout=300) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        detail = json.loads(error.read() or b"{}").get("detail", str(error))
        raise HTTPException(status_code=502, detail=detail) from error
    except OSError as error:
        raise HTTPException(
            status_code=503,
            detail="The in-vitro datacenter is not connected: dc-vitro does not answer "
            "(without make up vitro=true, the workload is replayed)",
        ) from error


@app.get("/api/workers")
def get_workers():
    """Each worker of the in-vitro datacenter now: Ready or not, cordoned (not schedulable) or not, and its jobs."""
    return {"data": vitro("GET", "/workers")}


@app.get("/api/scale/observation")
def get_observation():
    """What a decider decides from: the workers now and their jobs, the latest cluster state (jobs waiting and
    running), and the automation's status (paused, held after a manual change, cooling down, dry run)."""
    return vitro("GET", "/observation")


@app.post("/api/scale")
def scale(decision: Decision):
    """Apply a scale decision on the in-vitro datacenter: the decisions it made (a reset, one per worker), each
    recorded with who made it and why. An automated one goes through the rails: refused (`refused`, no `node`)
    while automation is paused, cooling down after a change, or held after a manual one. `node` None and the
    `reason` if there was none to change; `executed` and `confirmed` (read again) false in a dry run, which only
    logs it; a failure is recorded too (502, with kubectl's error)."""
    return {"data": vitro("POST", "/decisions", decision.model_dump(exclude_none=True))}


@app.get("/api/scale/automation")
def get_automation():
    """Whether automated decisions apply: enabled, and until when they are held
    (after a manual change) or cooling down (after any change)."""
    return vitro("GET", "/automation")


@app.put("/api/scale/automation")
def set_automation(change: Automation):
    """Pause or resume automated decisions; manual ones always apply."""
    return vitro("PUT", "/automation", change.model_dump())


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
