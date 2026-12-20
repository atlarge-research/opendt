"""The simulation-based decision maker: from one cluster state of the in-vitro datacenter, OpenDC simulates
the next minutes with the workers that take jobs now (same), with one, two, ... more (up, up+2, ...) and with
one fewer (down), and the fewest workers that still meet the adaptation goal are recommended. It records what
it recommends (recommendations.jsonl in the simulator's folder, and the log); the simulator sends an up or a
down to the scale API when it is told to. What it aims for and how it looks ahead is its policy
(odt_common.config.DecisionPolicy).

- The goal: at least goal_share of the jobs have their result within goal_seconds of their submission, the
  time they wait for a worker included. A job that takes longer misses it, done or not. A scenario meets it
  when it reaches plan_share, a margin over goal_share for what the forecast gets wrong.
- The recommendation: of the scenarios that meet the goal, the one with the fewest workers. When none does,
  the one that comes closest (the highest share; of as close ones, the lowest median turnaround, then the
  fewest workers), never a down: an
  overloaded datacenter still gets the up that helps most. Either way, at least the workers busy now and
  idle_reserve more, while there are workers to open: a job that arrives starts at once.
- The scenarios start from the same state and get the same jobs: those running (for the time they are
  estimated to still run), those waiting (in the policy's queue order), and those forecast to arrive.
- up, up+2, ... up to max_step_up workers more, while there are workers to open (ready, cordoned) and below
  max_workers. down only while more than one worker takes jobs and more than idle_reserve of them have none
  (one of them is the one to close): the last worker that takes jobs never is.
- down only while the workers left would keep up with the jobs arriving: their capacity, workers left /
  (run time + BETWEEN_JOBS), is at least the rate of the jobs submitted in the last ARRIVALS_WINDOW. A worker
  that has no job for a moment is not closed for that: the load has to have been that low over the window.
- down only after a wait: the workers left have kept up at every evaluation for down_after_seconds. The wait
  starts again when they do not, when the load rises (more jobs arrived in the window than by the evaluation
  before), when the number of workers taking jobs changes (after a down from 4 to 3, the one from 3 to 2
  waits its own time), and without data (an evaluation missed, or no run time for a kind of job). Only a
  down waits.
- The horizon: with `horizon: dynamic`, as far ahead as the situation needs (min_ to max_forecast_minutes).
  Under a load the workers taking jobs do not keep up with, the queue's waits grow: until they pass the goal,
  and a quarter of that time and a bin more, so that the scenario shows it; a short horizon would see a load
  that cannot last as one that meets the goal. With a queue they keep up with: until it drains. Else the
  least. The load: the jobs expected over the least horizon, each holding a worker for its run time and
  BETWEEN_JOBS. With `horizon: fixed`, forecast_minutes.
- The forecast, per kind of job, for the horizon, in bins of bin_seconds: flat, the rate of the
  jobs submitted in the last ARRIVALS_WINDOW; trend, the level and trend of the arrivals per bin over
  history_minutes (Holt's double exponential smoothing), flat until 4 bins have been seen. The expected
  number is planned for at forecast_quantile of a Poisson count with that mean, since jobs come in bursts,
  not evenly, and a burst is what makes them wait; they arrive spread as expected (evenly, for flat).
- A job's run time: the median of the last RUN_TIMES completed jobs of its kind. For a running job: of those
  that ran at least as long as it has so far, less that time, so a job that has outrun the median is not
  taken for done.
- Between two jobs: a worker starts its next job BETWEEN_JOBS after a job's end, the time the cluster takes
  to free it and start the next container. A job holds its worker that much longer than it runs; its own
  time, from its submission to its result, is no longer for it."""

import json
import logging
import math
import shutil
import statistics
from collections import defaultdict, deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
from odt_common.config import DecisionPolicy
from odt_common.models import Fragment, Task, Topology
from odt_common.odc_runner import OpenDCRunner

logger = logging.getLogger(__name__)

GOAL_SECONDS = DecisionPolicy().goal_seconds  # the goal's time, unless a policy says otherwise
ARRIVALS_WINDOW = timedelta(
    minutes=2
)  # the jobs submitted within it give the arrival rate (flat, down)
MIN_BINS = 4  # the bins of arrivals the trend needs; with fewer, the forecast is flat
RUN_TIMES = 20  # the completed jobs of a kind whose run times estimate a job's
STATE_MAX_AGE = timedelta(seconds=30)  # an older cluster state is not decided from
LEAST_REMAINING = 1.0  # seconds a running job still runs when it has outrun every completed one
BETWEEN_JOBS = 3.0  # seconds from a job's end to the start of the next one on its worker (on node9)


@dataclass(frozen=True)
class Job:
    """A job of the scenarios, in seconds from the decision: when it was submitted (before: negative; a
    forecast job: later), how long it still runs, what it asks for, and the worker a running one is on."""

    name: str
    kind: str
    submitted: float
    seconds: float
    cpus: int
    memory: int
    worker: str | None = None


def kind(name: str) -> str:
    """The kind of a job, its name without its own id: image-batch-4ed041ce8043 is an image-batch."""
    return name.rsplit("-", 1)[0]


def remaining(elapsed: float, run_times: list[float]) -> float:
    """How long a job that has run `elapsed` seconds still runs: the median of the completed jobs that ran
    at least that long, less `elapsed`; LEAST_REMAINING at least, as it is not done."""
    longer = [time for time in run_times if time >= elapsed]
    return max(statistics.median(longer) - elapsed if longer else 0.0, LEAST_REMAINING)


def poisson_quantile(mean: float, quantile: float) -> int:
    """The fewest jobs n with P(N <= n) >= `quantile` for a Poisson count N of this mean: 0.5 gives about the
    mean (exactly it, for a whole mean), a higher quantile room for a burst."""
    if mean <= 0:
        return 0
    if mean > 500:  # exp(-mean) underflows; the normal approximation is close there
        return math.ceil(mean + statistics.NormalDist().inv_cdf(quantile) * math.sqrt(mean))
    n, p = 0, math.exp(-mean)
    cdf = p
    while cdf < quantile:
        n += 1
        p *= mean / n
        cdf += p
    return n


def trend(counts: list[int], bins: int, alpha: float, beta: float) -> list[float]:
    """The jobs expected in each of the next `bins` bins, from the jobs per bin so far (oldest first): Holt's
    double exponential smoothing, its level following the counts by `alpha`, its trend the level's changes
    by `beta`; never fewer than none."""
    level, slope = float(counts[0]), 0.0
    for count in counts[1:]:
        last = level
        level = alpha * count + (1 - alpha) * (level + slope)
        slope = beta * (level - last) + (1 - beta) * slope
    return [max(level + slope * ahead, 0.0) for ahead in range(1, bins + 1)]


def binned(times: list[datetime], now: datetime, width: timedelta, bins: int) -> list[int]:
    """The jobs submitted at `times` per bin of `width`, the last `bins` bins up to `now`, oldest first."""
    counts = [0] * bins
    for time in times:
        index = bins - 1 - int((now - time) / width)
        if time <= now and 0 <= index < bins:
            counts[index] += 1
    return counts


def forecast(expected: list[float], width: float, quantile: float = 0.5) -> list[float]:
    """When the jobs forecast arrive [s from the decision]: `expected` jobs in each bin of `width` seconds
    ahead, planned for at `quantile` of their Poisson count, each arriving when that many are expected by
    then (evenly spaced within a bin). 0.5, with as many jobs in each bin, gives the old flat forecast: 8
    jobs in 2 minutes arrive every 15 s, from 15 s on."""
    total = sum(expected)
    jobs = poisson_quantile(total, quantile)
    if not jobs:
        return []
    scale, times, before = jobs / total, [], 0.0
    for index, count in enumerate(expected):
        count *= scale
        while count > 0 and len(times) < jobs and len(times) + 1 <= before + count + 1e-9:
            times.append(round(width * (index + (len(times) + 1 - before) / count), 6))
        before += count
    return times + [width * len(expected)] * (jobs - len(times))  # what rounding left, at the end


def horizon(
    load: float, workers: int, backlog: float, goal: float, least: float, most: float, width: float
) -> tuple[float, str]:
    """How far ahead to look [s], and why: `load`, the workers the arriving jobs keep busy; `backlog`, the
    worker-seconds of the jobs waiting now. Under a load the `workers` do not keep up with, the waits grow by
    (load - workers) / workers a second, from the wait the queue makes now: until they pass the `goal`, and a
    quarter of that and a bin (`width`) more, so that the jobs that miss it are part of the scenarios. With a
    queue they keep up with, until it drains. Else the `least`. Never beyond the `most`."""
    if workers <= 0:
        return most, "no worker takes jobs"
    wait = backlog / workers
    if load >= workers:
        growth = (load - workers) / workers
        until = max(goal - wait, 0.0) / growth if growth > 0 else math.inf
        ahead = 1.25 * until + width
        why = f"load {load:.2f} on {workers} workers: waits pass {goal:g} s in {until:.0f} s"
    elif backlog > 0:
        ahead = backlog / (workers - load)
        why = f"load {load:.2f} on {workers} workers: the queue drains in {ahead:.0f} s"
    else:
        ahead, why = least, f"load {load:.2f} on {workers} workers, no queue"
    return min(max(ahead, least), most), why


def needed(
    arrivals: dict[str, int], run_times: dict[str, float], slots: dict[str, int] | None = None
) -> float:
    """The workers the arriving jobs keep busy: the jobs of each kind submitted in the last ARRIVALS_WINDOW,
    arriving at that rate, each holding one of a worker's `slots` for that kind (1 without) for its run time
    and BETWEEN_JOBS. N workers keep up with them while it is at most N."""
    window = ARRIVALS_WINDOW.total_seconds()
    slots = slots or {}
    return sum(
        n / window * (run_times[k] + BETWEEN_JOBS) / slots.get(k, 1) for k, n in arrivals.items()
    )


def share(turnarounds: list[float], goal_seconds: float = GOAL_SECONDS) -> float:
    """The share of the jobs with their result within `goal_seconds` of their submission; without jobs, all."""
    return (
        sum(time < goal_seconds for time in turnarounds) / len(turnarounds) if turnarounds else 1.0
    )


def label(scenario: dict) -> str:
    """A scenario as the reasons name it: down, same, up, up+2, ..."""
    step = scenario.get("step", 1)
    return scenario["action"] + (f"+{step}" if scenario["action"] == "up" and step > 1 else "")


def recommend(
    scenarios: list[dict], policy: DecisionPolicy | None = None, floor: int = 0
) -> tuple[dict | None, str]:
    """The scenario to take, and why: the one with the fewest workers that meets the goal; when none does,
    the one that comes closest (the highest share, of as close ones the lowest median turnaround, then the
    fewest workers), never a down. Then
    at least `floor` workers (the busy ones and the reserve), as near it as the scenarios go. None without
    scenarios."""
    policy = policy or DecisionPolicy()
    if not scenarios:
        return None, "no scenario"
    shares = ", ".join(
        f"{label(s)} ({s['workers']} worker{'' if s['workers'] == 1 else 's'}) {s['share']:.0%}"
        for s in scenarios
    )
    goal = f"{policy.goal_share:.0%} of the jobs within {policy.goal_seconds:g} s"
    if policy.plan_share > policy.goal_share:
        goal += f", planned for {policy.plan_share:.0%}"
    meeting = [s for s in scenarios if s["meets"]]
    if meeting:
        best = min(meeting, key=lambda s: s["workers"])
        reason = f"{label(best)} has the fewest workers that meet the goal of {goal}: {shares}"
    else:
        closer = [s for s in scenarios if s["action"] != "down"] or scenarios
        best = min(closer, key=lambda s: (-s["share"], s.get("turnaround_p50_s", 0), s["workers"]))
        reason = f"no scenario meets the goal of {goal}, {label(best)} comes closest: {shares}"
    if best["workers"] < floor:
        # as many workers as the reserve asks for, or as many as there are
        above = [s for s in scenarios if s["workers"] >= floor]
        reserve = min(above, key=lambda s: s["workers"]) if above else None
        reserve = reserve or max(scenarios, key=lambda s: s["workers"])
        if reserve["workers"] > best["workers"]:
            idle = policy.idle_reserve
            best = reserve
            reason += (
                f"; {label(best)} keeps {idle} worker{'' if idle == 1 else 's'} idle in reserve"
            )
    return best, reason


class DecisionMaker:
    """Follows the cluster states and the completed jobs; every `seconds`, from the latest state, simulates
    the scenarios and records what it recommends, by its `policy`."""

    def __init__(
        self,
        runner: OpenDCRunner,
        folder: Path,
        seconds: float,
        cpu_profiles: dict[str, float] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        policy: DecisionPolicy | None = None,
    ):
        self.runner, self.folder, self.every = runner, folder, timedelta(seconds=seconds)
        self.cpu_profiles, self.now = cpu_profiles or {}, now
        self.policy = policy or DecisionPolicy()
        self.submitted: dict[str, datetime] = {}  # the jobs seen, by name: when each was submitted
        self.run_times: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=RUN_TIMES))
        self.asked: dict[str, tuple[int, int]] = {}  # what a job of a kind asks: CPUs, memory [MB]
        self.decided: datetime | None = None  # the state of the last evaluation
        self.since: datetime | None = None  # the first state: arrivals before it are not all seen
        # the wait before a down: since when the workers left have kept up with the arriving jobs at every
        # evaluation, the last of these evaluations, the jobs that had arrived by it, the workers taking jobs
        self.keeping_up: tuple[datetime, datetime, dict[str, int], int] | None = None

    @property
    def remembered(self) -> timedelta:
        """How long a submission is kept: for the arrival rate, and for the trend."""
        return max(ARRIVALS_WINDOW, timedelta(minutes=self.policy.history_minutes))

    def completed(
        self, name: str, submitted: datetime, seconds: float, complete: bool = True
    ) -> None:
        """A job that is done: its submission joins the arrivals; its run time its kind's, unless it failed,
        which says nothing of how long the kind runs."""
        if complete:
            self.run_times[kind(name)].append(seconds)
        self.submitted.setdefault(name, submitted)

    def observe(
        self, state: dict, topology: Topology | None, scheduler: str | None = None
    ) -> dict | None:
        """A cluster state: its jobs join the arrivals; the record of an evaluation when one is due, the
        state is at most STATE_MAX_AGE old, and the twin has a topology (the shape of a worker)."""
        try:
            now = datetime.fromisoformat(state["timestamp"])
            for job in (j for jobs in state["jobs"].values() for j in jobs):
                self.submitted.setdefault(
                    job["job_name"], datetime.fromisoformat(job["creation_time"])
                )
                self.asked[kind(job["job_name"])] = (
                    math.ceil(job["requested_cpu_count"]),
                    math.ceil(job["requested_memory_mb"]),
                )
        except (KeyError, TypeError, ValueError, AttributeError):
            logger.warning("A cluster state the decision maker cannot read", exc_info=True)
            return None
        self.since = self.since or now
        earliest = now - self.remembered
        self.submitted = {name: time for name, time in self.submitted.items() if time > earliest}
        if self.decided and now - self.decided < self.every:
            return None
        if topology is None:
            return None
        current = self.now()
        if current - now > STATE_MAX_AGE:
            logger.warning(
                f"Refused a cluster state from {now.isoformat()}: it is {current.isoformat()} (UTC), "
                f"{(current - now).total_seconds():g} s later, more than {STATE_MAX_AGE.seconds} s"
            )
            return None
        self.decided = now
        record = self.evaluate(state, now, topology, scheduler)
        with (self.folder / "recommendations.jsonl").open("a") as file:
            file.write(json.dumps(record) + "\n")
        logger.info(f"Recommendation: {record['recommended'] or 'none'}; {record['reason']}")
        return record

    def kept_up(
        self, now: datetime, fits: bool, arrivals: dict[str, int], workers: int
    ) -> timedelta:
        """For how long the workers left have kept up with the arriving jobs at every evaluation up to this
        one, where they do (`fits`) or not. The time starts again when they do not, when the load rises
        (more jobs of a kind arrived in the last ARRIVALS_WINDOW than by the evaluation before), when the
        number of `workers` taking jobs changes (after a down, the next one waits its own time), and when
        the evaluation before is more than two intervals back: one was missed, there was no data."""
        if not fits:
            self.keeping_up = None
            return timedelta(0)
        since = now
        if self.keeping_up:
            start, last, arrived, taking = self.keeping_up
            rose = any(count > arrived.get(k, 0) for k, count in arrivals.items())
            if not rose and workers == taking and now - last <= 2 * self.every:
                since = start
        self.keeping_up = (since, now, arrivals, workers)
        return now - since

    def expected(
        self, kind_: str, recent: int, now: datetime, ahead: int
    ) -> tuple[list[float], str]:
        """The jobs of a kind expected in each of the `ahead` bins, and how: by the trend of its arrivals per
        bin over the history, once MIN_BINS bins have been seen since the first state; else flat, at the rate
        of the `recent` jobs submitted in the last ARRIVALS_WINDOW."""
        policy = self.policy
        width = timedelta(seconds=policy.bin_seconds)
        seen = min(
            int(timedelta(minutes=policy.history_minutes) / width), int((now - self.since) / width)
        )
        if policy.forecast == "trend" and seen >= MIN_BINS:
            times = [time for name, time in self.submitted.items() if kind(name) == kind_]
            counts = binned(times, now, width, seen)
            return trend(counts, ahead, policy.trend_alpha, policy.trend_beta), "trend"
        rate = recent / ARRIVALS_WINDOW.total_seconds()
        return [rate * policy.bin_seconds] * ahead, "flat"

    def evaluate(
        self, state: dict, now: datetime, topology: Topology, scheduler: str | None
    ) -> dict:
        """What the scenarios of one cluster state come to: per scenario its workers, its jobs and the share
        of them within the goal; the recommended one and the reason."""
        policy = self.policy
        workers = state.get("workers", [])
        taking = [w["node_name"] for w in workers if w["ready"] and w["schedulable"]]
        spare = [w["node_name"] for w in workers if w["ready"] and not w["schedulable"]]
        waiting, running = state["jobs"].get("queued", []), state["jobs"].get("active", [])
        busy = {job.get("node_name") for job in waiting + running}
        # the jobs of each kind seen over the history, counted over the last ARRIVALS_WINDOW
        window = now - ARRIVALS_WINDOW
        arrivals = dict.fromkeys(sorted({kind(name) for name in self.submitted}), 0)
        for name, time in self.submitted.items():
            arrivals[kind(name)] += time > window
        arrivals = {k: n for k, n in arrivals.items() if n or policy.forecast == "trend"}
        record = {
            "time": state["timestamp"],
            "workers_taking_jobs": len(taking),
            "jobs_waiting": len(waiting),
            "jobs_running": len(running),
            "jobs_submitted_in_window": arrivals,
        }
        kinds = {kind(job["job_name"]) for job in waiting + running} | set(arrivals)
        unknown = sorted(k for k in kinds if not self.run_times[k])
        if unknown:  # no run time to give its jobs
            self.keeping_up = None  # nor a load to keep up with: the wait for a down starts again
            reason = f"no completed {', '.join(unknown)} job yet to take a run time from"
            return record | {"scenarios": [], "recommended": None, "reason": reason}
        median = {k: statistics.median(self.run_times[k]) for k in sorted(kinds)}
        # the jobs of a kind a worker runs at once, as OpenDC places them: its cores at the allocation ratio
        # over the CPUs a job asks (1 on 2-CPU workers, 4 on 5-core ones)
        cores = topology.clusters[0].hosts[0].cpu.coreCount * (
            self.runner.cpu_allocation_ratio or 1
        )
        slots = {k: max(1, math.floor(cores / self.asked.get(k, (1, 1))[0] + 1e-9)) for k in kinds}
        need = needed(arrivals, median, slots)

        def here(job: dict, seconds: float, worker: str | None = None) -> Job:
            age = (now - datetime.fromisoformat(job["creation_time"])).total_seconds()
            name = job["job_name"]
            return Job(name, kind(name), -age, seconds, *self.asked[kind(name)], worker)

        jobs = []
        for job in running:
            started = job.get("execution_start_time")
            elapsed = (now - datetime.fromisoformat(started)).total_seconds() if started else 0.0
            times = list(self.run_times[kind(job["job_name"])])
            # before its pod's node is known, it runs on some worker that takes jobs (None), not a cordoned one
            jobs.append(here(job, remaining(elapsed, times), job.get("node_name") or None))
        jobs += [here(job, median[kind(job["job_name"])]) for job in waiting]
        width = policy.bin_seconds
        bins = {
            mode: max(1, round(minutes * 60 / width))
            for mode, minutes in (
                ("fixed", policy.forecast_minutes),
                ("least", policy.min_forecast_minutes),
                ("most", policy.max_forecast_minutes),
            )
        }
        ahead = bins["fixed"] if policy.horizon == "fixed" else bins["most"]
        per_kind, methods = {}, set()
        for k, recent in arrivals.items():
            per_kind[k], method = self.expected(k, recent, now, ahead)
            methods.add(method)
        # the workers the jobs expected over the least horizon keep busy, and the work queued now
        load = sum(
            sum(per_bin[: bins["least"]])
            / (bins["least"] * width)
            * (median[k] + BETWEEN_JOBS)
            / slots[k]
            for k, per_bin in per_kind.items()
        )
        backlog = sum(
            (median[kind(job["job_name"])] + BETWEEN_JOBS) / slots[kind(job["job_name"])]
            for job in waiting
        )
        if policy.horizon == "dynamic":
            seconds, why = horizon(
                load,
                len(taking),
                backlog,
                policy.goal_seconds,
                bins["least"] * width,
                bins["most"] * width,
                width,
            )
            ahead = math.ceil(seconds / width - 1e-9)
        else:
            why = "fixed"
        coming, expected = [], {}
        for k, per_bin in per_kind.items():
            per_bin = per_bin[:ahead]
            expected[k] = round(sum(per_bin), 2)
            arriving = forecast(per_bin, policy.bin_seconds, policy.forecast_quantile)
            coming += [
                Job(f"forecast-{k}-{n}", k, time, median[k], *self.asked.get(k, (1, 1)))
                for n, time in enumerate(arriving, 1)
            ]
        jobs += coming

        idle = [name for name in taking if name not in busy]
        # the workers to keep: the busy ones and the reserve, of as many as the datacenter has
        floor = min(len(taking) - len(idle) + policy.idle_reserve, policy.max_workers)
        scenarios = [("same", 0, taking)]
        # the ones to open first: without a job still on them, if there are such workers
        openable = sorted(spare, key=lambda name: (name in busy, name))
        most = min(policy.max_step_up, len(openable), policy.max_workers - len(taking))
        scenarios += [("up", step, [*taking, *openable[:step]]) for step in range(1, most + 1)]
        # a worker without a job now is not closed for that alone: the workers left have to keep up with the
        # jobs that arrived over the last ARRIVALS_WINDOW, to have done so at every evaluation for
        # down_after_seconds, and to leave the reserve idle
        fits = len(taking) > 1 and need <= len(taking) - 1
        waited = self.kept_up(now, fits, arrivals, len(taking))
        down_after = timedelta(seconds=policy.down_after_seconds)
        if len(idle) > policy.idle_reserve and fits and waited >= down_after:
            scenarios.insert(0, ("down", 1, [name for name in taking if name != idle[0]]))
        named = [(label({"action": a, "step": s}), names) for a, s, names in scenarios]
        with ThreadPoolExecutor() as pool:
            results = list(
                pool.map(lambda s: self.turnarounds(*s, jobs, now, topology, scheduler), named)
            )
        if any(result is None for result in results):
            reason = "OpenDC failed on a scenario"
            return record | {"scenarios": [], "recommended": None, "reason": reason}
        outcome = [
            {
                "action": action,
                "step": step,
                "workers": len(names),
                "jobs": len(times),
                "within_goal": sum(time < policy.goal_seconds for time in times),
                "share": round(share(times, policy.goal_seconds), 4),
                "meets": share(times, policy.goal_seconds) >= policy.plan_share,
                "turnaround_p50_s": round(statistics.median(times), 1) if times else 0.0,
            }
            for (action, step, names), times in zip(scenarios, results, strict=True)
        ]
        best, reason = recommend(outcome, policy, floor)
        return record | {
            "jobs_forecast": len(coming),
            "forecast": {
                "method": "trend" if "trend" in methods else "flat",
                "expected_jobs": expected,
                "horizon_s": round(ahead * width),
                "horizon_why": why,
                "load_workers": round(load, 2),
                "quantile": policy.forecast_quantile,
            },
            "run_time_s": median,
            "workers_needed": round(need, 2),
            "workers_floor": floor,
            "kept_up_s": round(waited.total_seconds()),
            "queue_order": policy.queue_order,
            "scenarios": outcome,
            "recommended": best and best["action"],
            "recommended_step": best and best["step"],
            "recommended_workers": best and best["workers"],
            "reason": reason,
        }

    def turnarounds(
        self,
        action: str,
        workers: list[str],
        jobs: list[Job],
        now: datetime,
        topology: Topology,
        scheduler: str | None,
    ) -> list[float] | None:
        """How long each job takes from its submission to its result [s] with these workers, by OpenDC
        (in FOLDER/decision/<action>/); None if OpenDC fails. A job that runs on another worker (a
        cordoned one, where it finishes) takes no place: it is done after the time it still runs. In the
        deadline queue order, a waiting job that misses the goal whenever it starts is queued after the last
        job that arrives, so every job that can still meet the goal starts before it."""
        away = [job for job in jobs if job.worker is not None and job.worker not in workers]
        times = [job.seconds - job.submitted for job in away]
        late = set()
        if self.policy.queue_order == "deadline":
            goal = self.policy.goal_seconds
            late = {
                job.name
                for job in jobs
                if job.worker is None and job.submitted < 0 and job.seconds - job.submitted >= goal
            }
        last = max((max(job.submitted, 0.0) for job in jobs), default=0.0)

        def queued(job: Job) -> float:
            """When the job joins OpenDC's queue [s from the decision]."""
            return last if job.name in late else max(job.submitted, 0.0)

        # the order OpenDC places them in: the running ones, the waiting ones by their submission, then
        # the forecast ones as they arrive (and the late ones last, in the deadline order)
        simulated = sorted(
            (job for job in jobs if job not in away),
            key=lambda job: (job.worker is None, job.name in late, queued(job), job.submitted),
        )
        if not simulated:
            return times
        if not workers:  # no worker to run them
            return times + [math.inf] * len(simulated)
        cluster = topology.clusters[0]
        known = {host.name: host for host in cluster.hosts}
        hosts = [
            known.get(name) or cluster.hosts[0].model_copy(update={"name": name, "count": 1})
            for name in workers
        ]
        speed = cluster.hosts[0].cpu.coreSpeed
        tasks = []
        for id, job in enumerate(simulated, 1):
            # a millisecond apart, so that jobs of the same moment keep their order
            start = now + timedelta(seconds=queued(job), milliseconds=id)
            # it holds its worker BETWEEN_JOBS longer than it runs: the next job starts that much later
            duration = round((job.seconds + BETWEEN_JOBS) * 1000)
            usage = self.cpu_profiles.get(job.kind, job.cpus) / job.cpus * speed
            whole = Fragment(id=id, duration=duration, cpu_count=job.cpus, cpu_usage=usage)
            tasks.append(
                Task(
                    id=id,
                    submission_time=start,
                    duration=duration,
                    cpu_count=job.cpus,
                    cpu_capacity=speed,
                    mem_capacity=job.memory,
                    fragments=[whole],
                )
            )
        run_dir = self.folder / "decision" / action
        shutil.rmtree(run_dir, ignore_errors=True)
        scenario = Topology(clusters=[cluster.model_copy(update={"hosts": hosts})])
        # the whole tasks: the run's time a day later, so none is cut
        day = now + timedelta(days=1)
        if not self.runner.run_simulation(
            tasks, scenario, run_dir, action, day, 60, scheduler, exports=("task",)
        )[0]:
            return None
        export = next(run_dir.glob("output/now/raw-output/0/seed=0/task.parquet"), None)
        try:
            table = pd.read_parquet(export) if export else None
        except (OSError, ValueError):
            table = None
        if (
            table is None
        ):  # OpenDC ran but exported no tasks: this scenario failed, not the evaluation
            return None
        last_rows = table.drop_duplicates("task_id", keep="last").set_index("task_id")
        for id, job in enumerate(simulated, 1):
            done = float(
                last_rows["finish_time"].get(id, math.nan) - last_rows["submission_time"].get(id, 0)
            )
            waited = queued(job) - job.submitted  # before it joined OpenDC's queue
            # its result is ready when it ends, BETWEEN_JOBS before its worker is free: no part of its time
            times.append(waited + done / 1000 - BETWEEN_JOBS if math.isfinite(done) else math.inf)
        return times
