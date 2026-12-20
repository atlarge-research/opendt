"""dc-vitro: reads the files the in-vitro datacenter's observer writes in its pod, the way Continuum's own
controller reads them (kubectl exec), and publishes each new record onto Kafka; the real-system counterpart
of dc-mock."""

import json
import logging
import os
import signal
import sys
import threading
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from odt_common import load_config_from_env
from odt_common.config import DcVitroConfig
from odt_common.utils import get_kafka_producer, send_message

from dc_vitro import automation, cpu
from dc_vitro.kube import kubectl, run

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

# the observer's files, by the logical name of the topic their records go to
FILES = {
    "workload.jsonl": "workload",
    "cluster-state.jsonl": "status",
    "resource-snapshots.jsonl": "resource_usage",
    "observer-events.jsonl": "events",
}


@dataclass
class Progress:
    """How far dc-vitro has read and sent."""

    # where the next read of each file starts; None until the file is first reached
    offsets: dict[str, int | None] = field(default_factory=lambda: dict.fromkeys(FILES))
    pods: dict[str, str] = field(default_factory=dict)  # the pod each file was last read from
    tasks: int = 0  # the jobs sent so far, which number them
    noted: str | None = None  # the new pod the last note was about
    # records the datacenter wrote before `since` are not sent; None sends all
    since: datetime | None = None
    topology: dict | None = None  # the topology the API has, sent last
    # the Kubernetes uids of the jobs (and job.failed events) sent: a new observer pod writes them again
    # shortcut: grows by one uid per job; prune by age if runs reach hundreds of thousands of jobs
    uids: set[str] = field(default_factory=set)


def load(path: Path, since: datetime | None) -> Progress:
    """The progress a run of the twin saved, to go on from there after a restart of dc-vitro: the same
    offsets, so no record comes twice or is missed, and the same count, so the jobs keep their numbers.
    A new run starts from `since`."""
    if not path.exists():
        return Progress(since=since)
    saved = json.loads(path.read_text())
    since = datetime.fromisoformat(saved["since"]) if saved["since"] else None
    offsets = dict.fromkeys(FILES) | saved["offsets"]
    progress = Progress(offsets, saved["pods"], saved["tasks"], saved["noted"], since)
    progress.uids = set(saved.get("uids", []))
    return progress


def save(path: Path, progress: Progress) -> None:
    """Keep the progress in the run's folder; written aside first, so a crash leaves the last one whole."""
    kept = {"offsets": progress.offsets, "pods": progress.pods, "tasks": progress.tasks}
    kept |= {"noted": progress.noted, "since": progress.since and progress.since.isoformat()}
    kept["uids"] = sorted(progress.uids)
    aside = path.with_suffix(".tmp")
    aside.write_text(json.dumps(kept))
    aside.replace(path)


END = 2**62  # past the end of any file: such a read tells only the file's size and pod

# runs in the pod: the file's size and the pod's name on the first line, then its bytes from the offset on
TAIL = (
    "import os,sys\n"
    "f=open(sys.argv[1],'rb');f.seek(0,2);n=f.tell();print(n,os.environ.get('HOSTNAME',''),flush=True)\n"
    "f.seek(min(int(sys.argv[2]),n));sys.stdout.buffer.write(f.read())\n"  # a seek far past the end fails
)


def command(config: DcVitroConfig, file: str, offset: int) -> list[str]:
    """The command that prints `file` from `offset` on, out of the observer's container."""
    path = f"{config.state_dir}/{file}"
    exec_ = ["exec", "-n", config.namespace, config.pod, "-c", config.container]
    return kubectl(config, *exec_, "--", "python", "-c", TAIL, path, str(offset))


def read_new(
    output: bytes, offset: int, pod: str | None
) -> tuple[list[tuple[dict, int]], int, str]:
    """The complete records in a read from `offset` of `pod`'s file, each with the offset after it, the
    offset the next read starts from, and the pod that answered."""
    header, _, data = output.partition(b"\n")
    size, _, answered = header.decode().partition(" ")
    replaced = pod is not None and answered != pod  # a new pod starts its files again
    if replaced or int(size) < offset:
        logger.warning(f"The file of {pod} is now of {answered}; reading it from the start")
        return [], 0, answered
    complete = data[: data.rfind(b"\n") + 1]  # a line still being written waits for the next read
    records, end = [], offset
    for line in complete.splitlines(keepends=True):
        end += len(line)
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        if isinstance(record, dict):
            records.append((record, end))
        else:  # passed over: waiting for it would stop the file for good
            logger.warning(f"Skipping a line that is not a record: {line[:200]!r}")
    return records, offset + len(complete), answered


def heartbeat(tasks: list[dict]) -> dict | None:
    """The heartbeat that follows newly finished jobs, at the latest of their completions: only
    heartbeats close the simulator's windows, and without a finished job a window has nothing new."""
    completions = [task["source"].get("completion_time") for task in tasks]
    latest = max((time for time in completions if isinstance(time, str)), default=None)
    return {"message_type": "heartbeat", "timestamp": latest} if latest else None


def before(record: dict, since: datetime | None) -> bool:
    """Whether the datacenter wrote the record before `since`: a job at its completion, a resource
    sample at its observation, the others at their timestamp. A record without a time is not before."""
    source = record.get("source")
    stamps = [source.get("completion_time") if isinstance(source, dict) else None]
    stamps += [record.get(key) for key in ("observation_time", "capture_time", "timestamp")]
    try:
        time = datetime.fromisoformat(next(stamp for stamp in stamps if stamp))
    except (StopIteration, TypeError, ValueError):
        return False
    return since is not None and (time if time.tzinfo else time.replace(tzinfo=UTC)) < since


def topology(status: dict, config: DcVitroConfig) -> dict | None:
    """The topology of a cluster state: each worker that is ready and takes new jobs, by its name;
    None without such a worker, as a topology needs a host. The power model is linear (mse with
    r = 1) between the configured idle and full power, which the datacenter does not measure."""
    power = {"modelType": "mse", "calibrationFactor": 1}
    power |= {
        "power": config.max_power,
        "idlePower": config.idle_power,
        "maxPower": config.max_power,
    }
    hosts = [
        {
            "name": worker["node_name"],
            "count": 1,
            "cpu": {
                "coreCount": int(worker["allocatable_cpu_count"]),
                "coreSpeed": config.core_speed,
            },
            # OpenDT's unit of memory: 1 GB is 1,000,000
            "memory": {"memorySize": round(worker["allocatable_memory_mb"] * 1000)},
            "cpuPowerModel": power,
        }
        for worker in status.get("workers", [])
        if worker["ready"] and worker["schedulable"]
    ]
    return {"clusters": [{"name": config.cluster, "hosts": hosts}]} if hosts else None


def put(config: DcVitroConfig, topology: dict) -> None:
    """Give the topology to OpenDT's API, which sends it to the simulator; raises if it refuses."""
    request = urllib.request.Request(
        f"{config.api_url}/api/topology",
        data=json.dumps(topology).encode(),
        headers={"Content-Type": "application/json"},
        method="PUT",
    )
    urllib.request.urlopen(request, timeout=10).close()


def follow(config: DcVitroConfig, progress: Progress, status: dict, put=put) -> None:
    """Send the topology of the cluster state when it differs from the one sent last: a worker came,
    went, or started or stopped taking jobs. A failure is tried again with the next cluster state."""
    try:
        new = topology(status, config)
        if new and new != progress.topology:
            put(config, new)
            progress.topology = new
            logger.info(f"Topology: {[host['name'] for host in new['clusters'][0]['hosts']]}")
    except Exception as error:
        logger.warning(f"Could not send the topology: {error!r}")


def observed(status: dict) -> dict:
    """What the Dashboard plots of a cluster state: its time, the jobs waiting and running, and the
    workers, all and those that take jobs."""
    counts = status.get("counts", {})
    return {
        "timestamp": status.get("timestamp"),
        "jobs_waiting": counts.get("queued_jobs"),
        "jobs_running": counts.get("active_jobs"),
        "workers": counts.get("workers"),
        "workers_taking_jobs": counts.get("ready_schedulable_workers"),
    }


def placed(status: dict) -> list[tuple[dict, str]]:
    """The jobs of a cluster state not done yet, each with its state: waiting (queued; its pod may already be
    placed on a worker) or running (active)."""
    jobs = status.get("jobs") or {}
    return [(job, "waiting") for job in jobs.get("queued") or []] + [
        (job, "running") for job in jobs.get("active") or []
    ]


def usage(status: dict) -> dict:
    """How each worker of a cluster state is used: busy (it takes jobs and has one), idle (it takes jobs and has
    none), draining (cordoned, still finishing a job), cordoned, or not ready; and its jobs. A job counts on its
    worker from when its pod is placed there, waiting or running, as the decision maker counts a busy worker."""
    jobs: dict[str, int] = {}
    for job, _ in placed(status):
        if job.get("node_name"):
            jobs[job["node_name"]] = jobs.get(job["node_name"], 0) + 1
    workers = {}
    for worker in status.get("workers") or []:
        name, count = worker.get("node_name"), jobs.get(worker.get("node_name"), 0)
        if not worker.get("ready"):
            state = "not ready"
        elif worker.get("schedulable"):
            state = "busy" if count else "idle"
        else:
            state = "draining" if count else "cordoned"
        workers[name] = {"state": state, "jobs": count}
    return {"timestamp": status.get("timestamp"), "workers": workers}


def unfinished(status: dict) -> dict:
    """The jobs of a cluster state not done yet, at its time: each one's name, submission, state, and worker;
    the API counts those already past the goal's time as late."""
    jobs = [
        {
            "job": job.get("job_name"),
            "submitted": job.get("creation_time"),
            "state": state,
            "node": job.get("node_name"),
        }
        for job, state in placed(status)
    ]
    return {"timestamp": status.get("timestamp"), "jobs": jobs}


def keep(path: Path, record: dict) -> None:
    """A record that replaces the last one, written aside first, so it is always whole."""
    aside = path.with_suffix(".tmp")
    aside.write_text(json.dumps(record))
    aside.replace(path)


class Recorder:
    """Writes what the API reads of the datacenter into the run's folder, as dc-vitro publishes it:

    - observed.jsonl: each cluster state's counts (jobs waiting and running, workers), for the Dashboard's plots;
    - workers.jsonl: each worker's usage (busy, idle, draining, cordoned, not ready; its jobs), a line whenever
      one of them changes, so a state holds until the next line;
    - unfinished.json: the jobs not done yet at the latest cluster state, replaced after each poll (`flush`);
    - tasks.jsonl: each finished job, for the adaptation goal; a failed one too, from the observer's job.failed
      event (it writes no workload record for it), so the goal counts it as missed."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.used: dict | None = None  # the workers' usage written last
        self.pending: dict | None = (
            None  # the jobs not done at the latest cluster state, not written yet
        )
        self.submitted: dict[str, str] = {}  # each job not done yet, by name: its submission

    def __enter__(self) -> "Recorder":
        self.states = (self.folder / "observed.jsonl").open("a")
        self.workers = (self.folder / "workers.jsonl").open("a")
        self.jobs = (self.folder / "tasks.jsonl").open("a")
        return self

    def __exit__(self, *_) -> None:
        self.flush()
        for file in (self.states, self.workers, self.jobs):
            file.close()

    def record(self, topic: str, record: dict) -> None:
        if topic == "status":
            self.states.write(json.dumps(observed(record)) + "\n")
            self.states.flush()
            used = usage(record)
            if used["workers"] != self.used:
                self.workers.write(json.dumps(used) + "\n")
                self.workers.flush()
                self.used = used["workers"]
            self.pending = unfinished(record)
            for job in self.pending["jobs"]:
                self.submitted.setdefault(job["job"], job["submitted"])
        elif topic == "workload" and (job := finished(record)):
            self.submitted.pop(job["job"], None)
            self.write(job)
        elif topic == "events" and record.get("event_type") == "job.failed":
            name = (record.get("details") or {}).get("job_name")
            self.write(failed(name, self.submitted.pop(name, None), record.get("timestamp")))

    def write(self, job: dict) -> None:
        self.jobs.write(json.dumps(job) + "\n")
        self.jobs.flush()

    def flush(self) -> None:
        """The jobs not done at the latest cluster state, once per poll: a poll of a history reads thousands of
        states, of which only the latest counts."""
        if self.pending is not None:
            keep(self.folder / "unfinished.json", self.pending)
            self.pending = None


def seconds(start: str | None, end: str | None) -> float | None:
    """The seconds from one ISO time to another; None if either is missing or no time."""
    try:
        return round(
            (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds(), 3
        )
    except (TypeError, ValueError):
        return None


def finished(record: dict) -> dict | None:
    """What the task file keeps of a finished job, for the adaptation goal: when it was submitted, started
    and done, how long it waited for a worker, ran, and took in all (its turnaround, from its submission to
    its result), and how it ended. The observer's execution times first: the container's own start and end,
    not the Job's; its completion (the Job's) is the result, as the goal counts it. None for a record that is
    no job."""
    if record.get("message_type") != "task":
        return None
    task, source = record.get("task") or {}, record.get("source") or {}
    submitted = task.get("submission_time")
    started = source.get("execution_start_time") or source.get("start_time")
    ended = source.get("execution_completion_time")
    completed = source.get("completion_time") or ended
    run = seconds(started, ended)
    if run is None and isinstance(task.get("duration"), int | float):
        run = task["duration"] / 1000
    return {
        "job": source.get("job_name"),
        "id": task.get("id"),
        "submitted": submitted,
        "started": started,
        "completed": completed,
        "status": source.get("terminal_status") or "Complete",
        "wait_s": seconds(submitted, started),
        "run_s": run,
        "turnaround_s": seconds(submitted, completed),
    }


def failed(name: str | None, submitted: str | None, ended: str | None) -> dict:
    """What the task file keeps of a failed job: its submission (None if no cluster state showed it), and the
    time the observer saw it fail as its end."""
    return {
        "job": name,
        "id": None,
        "submitted": submitted,
        "started": None,
        "completed": ended,
        "status": "Failed",
        "wait_s": None,
        "run_s": None,
        "turnaround_s": seconds(submitted, ended),
    }


def uid(record: dict) -> str | None:
    """The Kubernetes uid of a job's record or of a job.failed event; None for any other record."""
    if record.get("message_type") == "task":
        return (record.get("source") or {}).get("kubernetes_job_uid")
    if record.get("event_type") == "job.failed":
        return (record.get("details") or {}).get("kubernetes_job_uid")
    return None


def numbered(record: dict, number: int) -> dict:
    """The job as the simulator gets it, under dc-vitro's own number: the observer numbers its jobs
    from 1 again in every new pod, and the simulator takes a number it has seen for a repeat. The
    observer's number stays in the record's source."""
    task = record["task"]
    fragments = [{**fragment, "id": number} for fragment in task.get("fragments", [])]
    source = {**record.get("source", {}), "observer_task_id": task["id"]}
    return {**record, "task": {**task, "id": number, "fragments": fragments}, "source": source}


def replaced(file: str, previous: str, pod: str) -> dict:
    """The note that the observer's pod is another one, so its files started again."""
    return {
        "event_type": "pod.replaced",
        "component": "dc-vitro",
        "timestamp": datetime.now(UTC).isoformat(),
        "details": {"file": file, "previous_pod": previous, "pod": pod},
    }


def poll(
    config: DcVitroConfig,
    progress: Progress,
    publish: Callable[[str, dict], None],
    run: Callable[[list[str]], bytes] = run,
    put: Callable[[DcVitroConfig, dict], None] = put,
    meter: cpu.Meter | None = None,
) -> None:
    """Publish what each file gained since the last poll, and a heartbeat after newly finished jobs;
    a finished job with its CPU measurement, if the `meter` has one. A job whose container is still being
    read holds the jobs after it, not the other files, until a later poll (cpu.Meter.ready). A file that
    cannot be read waits for the next poll."""
    for file, topic in FILES.items():
        try:
            previous, offset = progress.pods.get(file), progress.offsets[file]
            if offset is None and config.history_minutes == 0:
                # from now on: the file's history is not even read
                size, _, pod = (
                    run(command(config, file, END)).partition(b"\n")[0].decode().partition(" ")
                )
                progress.pods[file], progress.offsets[file] = pod, int(size)
                continue
            offset = offset or 0  # with a history, the file is read from its beginning
            output = run(command(config, file, offset))
            done = offset  # the offset after the last record dealt with
            records, offset, pod = read_new(output, offset, previous)
            records = [
                (record, end) for record, end in records if not before(record, progress.since)
            ]
            if previous not in (None, pod) and progress.noted != pod:  # one note per new pod
                publish("events", replaced(file, previous, pod))
                progress.noted = pod
            tasks, finished, uids = progress.tasks, [], set(progress.uids)
            for record, end in records:
                if (known := uid(record)) in uids:  # written again by a new observer pod
                    done = end
                    continue
                if record.get("message_type") == "task":
                    if meter and not meter.ready(record):
                        offset = done  # read again from this job at the next poll
                        break
                    try:
                        record = numbered(record, tasks + 1)
                    except Exception as error:
                        # passed over, like a line that is no record: waiting would stop the file for good
                        logger.warning(
                            f"Skipping a job that cannot be numbered ({error!r}): {record}"
                        )
                        done = end
                        continue
                    record = meter.attach(record) if meter else record
                    tasks += 1
                    finished.append(record)
                publish(topic, record)
                if known:
                    uids.add(known)
                done = end
            if beat := heartbeat(finished):
                publish(topic, beat)
            if topic == "status" and records:
                follow(config, progress, records[-1][0], put)
            # after the records are on Kafka: a failure resends them under the same numbers, never skips
            progress.pods[file], progress.offsets[file], progress.tasks = pod, offset, tasks
            progress.uids = uids
        except Exception as error:
            detail = getattr(error, "stderr", b"") or b""
            logger.warning(
                f"Could not read {file}: {error} {detail[-300:].decode(errors='replace')}"
            )


def main() -> int:
    config = load_config_from_env()
    vitro = config.services.dc_vitro
    topics = {key: config.kafka.topics[key].name for key in FILES.values()}
    logger.info(
        f"Reading {vitro.state_dir} of {vitro.pod} every {vitro.poll_seconds} s into {topics}"
    )

    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())

    producer = get_kafka_producer()
    history = vitro.history_minutes
    since = None if history < 0 else datetime.now(UTC) - timedelta(minutes=history)
    logger.info(f"Sending what the datacenter wrote since {since or 'the beginning of its files'}")
    # the API reads a run's folder, not Kafka: the cluster states it plots go there too
    folder = Path(os.getenv("DATA_DIR", "/app/data")) / os.environ["RUN_ID"] / "vitro"
    folder.mkdir(parents=True, exist_ok=True)
    progress = load(folder / "progress.json", since)
    # scale decisions, made automatically by a decider: in process, every decide_seconds, or from outside
    # through the API; the operator's overrides too. Each applied through the same rails, and recorded
    decider = automation.load_decider(vitro.decider, vitro)
    executor = automation.Executor(vitro, folder, decider and decider.name)
    server = automation.serve(executor)
    mode = "dry run, only logged" if vitro.dry_run else "live"
    who = f"the decider {decider.name}" if decider else "no in-process decider"
    logger.info(f"Taking decisions at {vitro.control_url} ({mode}); {who}")
    if decider:  # its own thread: a slow decider never holds up reading the datacenter

        def decide() -> None:
            while not stop.wait(vitro.decide_seconds):
                automation.automate(executor, decider)

        threading.Thread(target=decide, daemon=True).start()
    meter = cpu.Meter(vitro)
    if vitro.cpu_container:  # each job's CPU time, from its own container, for the CPU profiles
        threading.Thread(target=meter.watch, args=(stop,), daemon=True).start()
    # what the API reads of the datacenter: the Dashboard's plots, the workers' usage, and the adaptation goal
    with Recorder(folder) as recorder:

        def publish(topic: str, record: dict) -> None:
            send_message(producer, topics[topic], record)
            if topic == "status":
                executor.observed(observed(record))  # for the decider's next observation
            recorder.record(topic, record)

        while not stop.is_set():
            poll(vitro, progress, publish, meter=meter)
            recorder.flush()
            save(folder / "progress.json", progress)
            stop.wait(vitro.poll_seconds)
    server.shutdown()
    producer.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
