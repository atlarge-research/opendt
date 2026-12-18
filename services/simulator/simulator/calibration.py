"""The CPU profiles calibrate themselves while the twin runs: the cores a kind of job uses for as long as it
runs follow the measured jobs of that kind that finished in the last WINDOW.

What the API reads, in the simulator's folder of the run: cpu_calibration.json, the latest check (when, and each
kind's profile and measurements in the window), replaced at every check; cpu_profile.jsonl, a line per update (a
profile that changed: when, from, to); cpu_jobs.jsonl, a line per completed job of a kind with a profile, its
measured CPU time against the one modeled for it."""

import json
import logging
from collections import defaultdict, deque
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

WINDOW = timedelta(minutes=10)  # the jobs that finished this long ago or later count
MIN_JOBS = 20  # with fewer measurements in the window, the last profile stays
EVERY = timedelta(seconds=5)  # between two calibrations
DIGITS = 4  # profiles that are the same to this many decimals are the same


class CpuCalibrator:
    """Keeps the measurements of the finished jobs and, every EVERY, sets the profile of each kind to the
    total CPU time of its jobs in the window over their total run time. `profiles` is changed in place:
    whoever holds it (the simulator for the next jobs, the decision maker for its scenarios) has the new
    value from then on. It runs no simulation and no evaluation."""

    def __init__(self, profiles: dict[str, float], folder: Path | None = None):
        self.profiles = profiles
        self.folder = (
            folder  # where the checks, the updates and the jobs are written; None: nowhere
        )
        # per kind, by the order they came in: when the job finished, its CPU time [s], its run time [s]
        self.jobs: dict[str, deque[tuple[datetime, float, float]]] = defaultdict(deque)
        self.calibrated: datetime | None = None
        self.seen: set[str] = set()  # the uids of the jobs kept: a job sent again counts once
        self.listed: set[str] = set()  # the uids of the jobs in cpu_jobs.jsonl

    def measured(
        self, uid: str, kind: str, finished: datetime, cpu_seconds: float, run_seconds: float
    ) -> None:
        """A finished job's measurement; one of a kind without a profile, without a run time, or of a job
        already kept, is not kept."""
        if uid not in self.seen and kind in self.profiles and run_seconds > 0 and cpu_seconds >= 0:
            self.seen.add(uid)
            self.jobs[kind].append((finished, cpu_seconds, run_seconds))

    def job(self, job: dict) -> None:
        """A completed job in cpu_jobs.jsonl, once by its uid."""
        if self.folder and job["uid"] not in self.listed:
            self.listed.add(job["uid"])
            with (self.folder / "cpu_jobs.jsonl").open("a") as file:
                file.write(json.dumps(job) + "\n")

    def calibrate(self, now: datetime) -> None:
        """Set the profiles from the window that ends at `now`, if EVERY has passed since the last time. Each
        check is written (cpu_calibration.json); an update only when a profile changed (cpu_profile.jsonl)."""
        if self.calibrated and timedelta(0) <= now - self.calibrated < EVERY:
            return
        self.calibrated = now
        updates = []
        for kind, jobs in self.jobs.items():
            while jobs and jobs[0][0] <= now - WINDOW:
                jobs.popleft()
            if len(jobs) < MIN_JOBS:
                continue
            cores = sum(cpu for _, cpu, _ in jobs) / sum(run for _, _, run in jobs)
            last = self.profiles[kind]
            if round(cores, DIGITS) != round(last, DIGITS):
                self.profiles[kind] = cores
                logger.info(
                    f"CPU profile of {kind}: {last:.{DIGITS}f} -> {cores:.{DIGITS}f} cores, "
                    f"from {len(jobs)} jobs"
                )
                updates.append(
                    {"time": now.isoformat(), "kind": kind, "from": last, "to": cores}
                    | {"measurements": len(jobs)}
                )
        if self.folder:
            self.write(now, updates)

    def write(self, now: datetime, updates: list[dict]) -> None:
        """The check at `now`, in place of the one before (written aside first, so it is always whole), and
        the updates it made."""
        profiles = {
            kind: {"profile": profile, "measurements": len(self.jobs.get(kind, ()))}
            for kind, profile in self.profiles.items()
        }
        aside = self.folder / "cpu_calibration.tmp"
        aside.write_text(json.dumps({"checked": now.isoformat(), "profiles": profiles}))
        aside.replace(self.folder / "cpu_calibration.json")
        if updates:
            with (self.folder / "cpu_profile.jsonl").open("a") as file:
                file.writelines(json.dumps(update) + "\n" for update in updates)
