"""The simulation-based decision maker: from one cluster state of the in-vitro datacenter, OpenDC simulates
the next minutes with the workers that take jobs now (same), with one more (up) and with one fewer (down),
and the fewest workers that still meet the adaptation goal are recommended. It only records what it
recommends (recommendations.jsonl in the simulator's folder, and the log): nothing is applied.

- The goal: at least GOAL_SHARE of the jobs have their result within GOAL_SECONDS of their submission, the
  time they wait for a worker included. A job that takes longer misses it, done or not.
- The scenarios start from the same state and get the same jobs: those running (for the time they are
  estimated to still run), those waiting (in the order they were submitted), and those forecast to arrive.
- up only below MAX_WORKERS workers and with a worker to open (ready, cordoned); down only while more than one
  worker takes jobs and one of them has none, the one to close: the last worker that takes jobs never is.
- down only while the workers left would keep up with the jobs arriving: their capacity, workers left /
  (run time + BETWEEN_JOBS), is at least the rate of the jobs submitted in the last ARRIVALS_WINDOW. A worker
  that has no job for a moment is not closed for that: the load has to have been that low over the window.
- down only after a wait: the workers left have kept up at every evaluation for DOWN_AFTER. The wait starts
  again when they do not, when the load rises (more jobs arrived in the window than by the evaluation
  before), when the number of workers taking jobs changes (after a down from 4 to 3, the one from 3 to 2
  waits its own time), and without data (an evaluation missed, or no run time for a kind of job). Only a
  down waits.
- The forecast: the jobs submitted in the last ARRIVALS_WINDOW give the arrival rate; for the next FORECAST,
  jobs arrive at that rate, evenly spaced.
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
from odt_common.models import Fragment, Task, Topology
from odt_common.odc_runner import OpenDCRunner

logger = logging.getLogger(__name__)

GOAL_SECONDS = 120  # a job meets the goal with its result within this time of its submission
GOAL_SHARE = 0.95  # the share of the jobs that has to
MAX_WORKERS = 6  # the workers the datacenter has
ARRIVALS_WINDOW = timedelta(minutes=2)  # the jobs submitted within it give the arrival rate
FORECAST = timedelta(minutes=2)  # how far ahead jobs are forecast, at that rate
RUN_TIMES = 20  # the completed jobs of a kind whose run times estimate a job's
STATE_MAX_AGE = timedelta(seconds=30)  # an older cluster state is not decided from
LEAST_REMAINING = 1.0  # seconds a running job still runs when it has outrun every completed one
BETWEEN_JOBS = 3.0  # seconds from a job's end to the start of the next one on its worker (on node9)
# how long the workers left must have kept up with the arriving jobs, at every evaluation, for a down
DOWN_AFTER = timedelta(minutes=2)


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


def forecast(submitted: int) -> list[float]:
    """When the jobs of the next FORECAST arrive [s from the decision], after `submitted` jobs in the last
    ARRIVALS_WINDOW: at that rate, evenly spaced."""
    if not submitted:
        return []
    gap = ARRIVALS_WINDOW.total_seconds() / submitted
    return [gap * n for n in range(1, int(FORECAST.total_seconds() / gap + 1e-9) + 1)]


def needed(arrivals: dict[str, int], run_times: dict[str, float]) -> float:
    """The workers the arriving jobs keep busy: the jobs of each kind submitted in the last ARRIVALS_WINDOW,
    arriving at that rate, each holding a worker for its run time and BETWEEN_JOBS. N workers keep up with
    them while it is at most N: their capacity, N / (run time + BETWEEN_JOBS), is at least the arrival rate."""
    window = ARRIVALS_WINDOW.total_seconds()
    return sum(n / window * (run_times[k] + BETWEEN_JOBS) for k, n in arrivals.items())


def share(turnarounds: list[float]) -> float:
    """The share of the jobs with their result within GOAL_SECONDS of their submission; without jobs, all."""
    return (
        sum(time < GOAL_SECONDS for time in turnarounds) / len(turnarounds) if turnarounds else 1.0
    )


def recommend(scenarios: list[dict]) -> tuple[str | None, str]:
    """The scenario with the fewest workers that meets the goal, and why; None when none meets it."""
    shares = ", ".join(
        f"{s['action']} ({s['workers']} worker{'' if s['workers'] == 1 else 's'}) {s['share']:.0%}"
        for s in scenarios
    )
    goal = f"{GOAL_SHARE:.0%} of the jobs within {GOAL_SECONDS} s"
    meeting = [s for s in scenarios if s["meets"]]
    if not meeting:
        return None, f"no scenario meets the goal of {goal}: {shares}"
    best = min(meeting, key=lambda s: s["workers"])["action"]
    return best, f"{best} has the fewest workers that meet the goal of {goal}: {shares}"


class DecisionMaker:
    """Follows the cluster states and the completed jobs; every `seconds`, from the latest state, simulates
    the scenarios and records what it recommends."""

    def __init__(
        self,
        runner: OpenDCRunner,
        folder: Path,
        seconds: float,
        cpu_profiles: dict[str, float] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.runner, self.folder, self.every = runner, folder, timedelta(seconds=seconds)
        self.cpu_profiles, self.now = cpu_profiles or {}, now
        self.submitted: dict[str, datetime] = {}  # the jobs seen, by name: when each was submitted
        self.run_times: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=RUN_TIMES))
        self.asked: dict[str, tuple[int, int]] = {}  # what a job of a kind asks: CPUs, memory [MB]
        self.decided: datetime | None = None  # the state of the last evaluation
        # the wait before a down: since when the workers left have kept up with the arriving jobs at every
        # evaluation, the last of these evaluations, the jobs that had arrived by it, the workers taking jobs
        self.keeping_up: tuple[datetime, datetime, dict[str, int], int] | None = None

    def completed(self, name: str, submitted: datetime, seconds: float) -> None:
        """A job that is done: its run time joins its kind's, its submission the arrivals."""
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
        earliest = now - ARRIVALS_WINDOW
        self.submitted = {name: time for name, time in self.submitted.items() if time > earliest}
        if self.decided and now - self.decided < self.every:
            return None
        if topology is None or self.now() - now > STATE_MAX_AGE:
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

    def evaluate(
        self, state: dict, now: datetime, topology: Topology, scheduler: str | None
    ) -> dict:
        """What the scenarios of one cluster state come to: per scenario its workers, its jobs and the share
        of them within the goal; the recommended one and the reason."""
        workers = state.get("workers", [])
        taking = [w["node_name"] for w in workers if w["ready"] and w["schedulable"]]
        spare = [w["node_name"] for w in workers if w["ready"] and not w["schedulable"]]
        waiting, running = state["jobs"].get("queued", []), state["jobs"].get("active", [])
        busy = {job.get("node_name") for job in waiting + running}
        arrivals = dict.fromkeys(sorted({kind(name) for name in self.submitted}), 0)
        for name in self.submitted:
            arrivals[kind(name)] += 1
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
        need = needed(arrivals, median)

        def here(job: dict, seconds: float, worker: str | None = None) -> Job:
            age = (now - datetime.fromisoformat(job["creation_time"])).total_seconds()
            name = job["job_name"]
            return Job(name, kind(name), -age, seconds, *self.asked[kind(name)], worker)

        jobs = []
        for job in running:
            started = job.get("execution_start_time")
            elapsed = (now - datetime.fromisoformat(started)).total_seconds() if started else 0.0
            times = list(self.run_times[kind(job["job_name"])])
            jobs.append(here(job, remaining(elapsed, times), job.get("node_name") or ""))
        jobs += [here(job, median[kind(job["job_name"])]) for job in waiting]
        coming = [
            Job(f"forecast-{k}-{n}", k, time, median[k], *self.asked.get(k, (1, 1)))
            for k, count in arrivals.items()
            for n, time in enumerate(forecast(count), 1)
        ]
        jobs += coming

        scenarios = [("same", taking)]
        if len(taking) < MAX_WORKERS and spare:
            # the one to open: without a job still on it, if there is such a worker
            scenarios.append(("up", [*taking, min(spare, key=lambda name: (name in busy, name))]))
        idle = [name for name in taking if name not in busy]
        # a worker without a job now is not closed for that alone: the workers left have to keep up with the
        # jobs that arrived over the last ARRIVALS_WINDOW, and to have done so at every evaluation for DOWN_AFTER
        fits = len(taking) > 1 and need <= len(taking) - 1
        waited = self.kept_up(now, fits, arrivals, len(taking))
        if idle and fits and waited >= DOWN_AFTER:
            scenarios.insert(0, ("down", [name for name in taking if name != idle[0]]))
        with ThreadPoolExecutor() as pool:
            results = list(
                pool.map(lambda s: self.turnarounds(*s, jobs, now, topology, scheduler), scenarios)
            )
        if any(result is None for result in results):
            reason = "OpenDC failed on a scenario"
            return record | {"scenarios": [], "recommended": None, "reason": reason}
        outcome = [
            {
                "action": action,
                "workers": len(names),
                "jobs": len(times),
                "within_goal": sum(time < GOAL_SECONDS for time in times),
                "share": round(share(times), 4),
                "meets": share(times) >= GOAL_SHARE,
            }
            for (action, names), times in zip(scenarios, results, strict=True)
        ]
        recommended, reason = recommend(outcome)
        return record | {
            "jobs_forecast": len(coming),
            "run_time_s": median,
            "workers_needed": round(need, 2),
            "kept_up_s": round(waited.total_seconds()),
            "scenarios": outcome,
            "recommended": recommended,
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
        cordoned one, where it finishes) takes no place: it is done after the time it still runs."""
        away = [job for job in jobs if job.worker is not None and job.worker not in workers]
        times = [job.seconds - job.submitted for job in away]
        # the order OpenDC places them in: the running ones, the waiting ones by their submission, then
        # the forecast ones as they arrive
        simulated = sorted(
            (job for job in jobs if job not in away),
            key=lambda job: (job.worker is None, max(job.submitted, 0.0), job.submitted),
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
            start = now + timedelta(seconds=max(job.submitted, 0.0), milliseconds=id)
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
        table = pd.read_parquet(next(run_dir.glob("output/now/raw-output/0/seed=0/task.parquet")))
        last = table.drop_duplicates("task_id", keep="last").set_index("task_id")
        for id, job in enumerate(simulated, 1):
            done = float(last["finish_time"].get(id, math.nan) - last["submission_time"].get(id, 0))
            waited = max(job.submitted, 0.0) - job.submitted  # before the decision
            # its result is ready when it ends, BETWEEN_JOBS before its worker is free: no part of its time
            times.append(waited + done / 1000 - BETWEEN_JOBS if math.isfinite(done) else math.inf)
        return times
