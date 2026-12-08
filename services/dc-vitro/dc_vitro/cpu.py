"""The CPU time of each job, measured in its own container, for the simulator's CPU profiles (its calibration).

When a job's pod runs, a reader in its container prints, every PERIOD, the monotonic clock, the container's CPU
counter (cgroup v1 cpuacct.usage, from 0 when the container is made) and its own CPU time, until the container
exits. The job's CPU time and run time are of the same interval, from the first reading to the last: the
counter's and the clock's differences, less the reader's own CPU time. They go with the job's record onto
dc.workload, in its source, as cpu_seconds and run_seconds, by the job's uid (kubernetes_job_uid)."""

import base64
import logging
import subprocess
import threading
import time
from collections.abc import Iterable

from odt_common.config import DcVitroConfig

from dc_vitro.kube import kubectl

logger = logging.getLogger(__name__)

PERIOD = (
    0.05  # s between two readings: the last one is at most this long before the container exits
)
# shortcut: cgroup v1 only (the workers of node9's cluster); cgroup v2 has usage_usec in cpu.stat
READER = f"""
import time
while True:
    with open("/sys/fs/cgroup/cpuacct/cpuacct.usage") as counter:
        used = counter.read().strip()
    print(time.monotonic_ns(), used, time.process_time_ns(), flush=True)
    time.sleep({PERIOD})
"""
WAIT = 10  # s a job's record waits for its reader, which ends with the container, at most
KEPT = 1000  # measurements kept, the latest: a record that is sent again finds its own
# a pod, the kind and uid of what owns it, and when its container started running (<none> until then)
COLUMNS = (
    "custom-columns=NAME:.metadata.name,KIND:.metadata.ownerReferences[0].kind,"
    "UID:.metadata.ownerReferences[0].uid,STARTED:.status.containerStatuses[0].state.running.startedAt"
)


def measure(lines: Iterable[str]) -> tuple[float, float] | None:
    """The CPU time and the run time [s] between the first and the last reading; None without an interval
    or with a counter that went back."""
    first = last = None
    for line in lines:
        try:
            clock, counter, own = (int(value) for value in line.split())
        except ValueError:  # kubectl's notes, a line cut at the exit
            continue
        first = first or (clock, counter, own)
        last = (clock, counter, own)
    if first is None:
        return None
    run = (last[0] - first[0]) / 1e9
    cpu = (last[1] - first[1] - (last[2] - first[2])) / 1e9
    return (cpu, run) if run > 0 and cpu >= 0 else None


def started(line: str) -> tuple[str, str] | None:
    """The pod and its job's uid, in a line of the watch, if it is a job's pod that runs."""
    try:
        pod, kind, uid, since = line.split()
    except ValueError:
        return None
    return (pod, uid) if kind == "Job" and since.startswith("20") else None


class Meter:
    """Follows the jobs' pods (the jobs' namespace and selector, as scale.py's) and keeps each job's measurement
    by its uid; `attach` puts it in the job's record."""

    def __init__(self, config: DcVitroConfig | None = None):
        self.config = config or DcVitroConfig()
        self.measured: dict[str, tuple[float, float]] = {}
        self.readers: dict[str, threading.Thread] = {}
        self.waiting: dict[
            str, float
        ] = {}  # when a job's record first waited for its reader (monotonic)

    def ready(self, record: dict) -> bool:
        """Whether the job's record can go: its reader ended (or there is none), or it waited WAIT for it. Never
        waits itself: the poll that asks goes on with the other files."""
        uid = (record.get("source") or {}).get("kubernetes_job_uid")
        reader = self.readers.get(uid)
        if reader is None or not reader.is_alive():
            return True
        asked = self.waiting.setdefault(uid, time.monotonic())
        if time.monotonic() - asked < WAIT:
            return False
        logger.warning(f"The CPU of job {uid} is still being read after {WAIT} s; it goes without")
        return True

    def attach(self, record: dict) -> dict:
        """The job's record with its measurement; as it is without one."""
        uid = (record.get("source") or {}).get("kubernetes_job_uid")
        if uid not in self.measured:
            return record
        cpu, run = self.measured[uid]
        return {**record, "source": {**record["source"], "cpu_seconds": cpu, "run_seconds": run}}

    def watch(self, stop: threading.Event) -> None:
        """Follow each job's pod that starts running, until `stop`; a watch that ends is started again."""
        scope = ["-l", self.config.jobs_selector] if self.config.jobs_selector else []
        namespace = self.config.jobs_namespace or self.config.namespace
        command = kubectl(
            self.config, "get", "pods", "-n", namespace, *scope, "-w", "--no-headers", "-o", COLUMNS
        )
        while not stop.is_set():
            try:
                with subprocess.Popen(
                    command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True
                ) as watch:
                    for line in watch.stdout:
                        self.seen(line)
            except OSError as error:
                logger.warning(f"Cannot watch the jobs' pods: {error!r}")
            stop.wait(1)

    def seen(self, line: str) -> None:
        """A line of the watch: a job's pod that runs and is not followed yet is followed, in its own thread."""
        if (job := started(line)) and job[1] not in self.readers:
            self.readers[job[1]] = threading.Thread(target=self.follow, args=job, daemon=True)
            self.readers[job[1]].start()
            while len(self.readers) > KEPT:
                self.waiting.pop(old := next(iter(self.readers)), None)
                self.readers.pop(old)

    def follow(self, pod: str, uid: str) -> None:
        """Read the job's container from now until it exits; its measurement, if valid, is kept."""
        code = base64.b64encode(READER.encode()).decode()
        inside = f"import base64;exec(base64.b64decode('{code}'))"
        namespace = self.config.jobs_namespace or self.config.namespace
        container = ["-c", self.config.cpu_container]
        command = kubectl(
            self.config,
            "exec",
            "-n",
            namespace,
            pod,
            *container,
            "--",
            "python3",
            "-u",
            "-c",
            inside,
        )
        for _ in range(5):  # the container may not take a process yet
            try:
                with subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                ) as reader:
                    measurement = measure(reader.stdout)
            except OSError as error:
                logger.warning(f"Cannot read the CPU of {pod}: {error!r}")
                return
            if measurement:
                self.measured[uid] = measurement
                while len(self.measured) > KEPT:
                    self.measured.pop(next(iter(self.measured)))
                logger.info(f"CPU of {pod}: {measurement[0]:.2f} s over {measurement[1]:.2f} s")
                return
            time.sleep(0.3)
        logger.warning(f"No valid CPU measurement of {pod}")
