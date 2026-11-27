"""dc-vitro: reads the files the in-vitro datacenter's observer writes in its pod, the way Continuum's own
controller reads them (kubectl exec), and publishes each new record onto Kafka; the real-system counterpart
of dc-mock."""

import json
import logging
import shlex
import signal
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from odt_common import load_config_from_env
from odt_common.config import DcVitroConfig
from odt_common.utils import get_kafka_producer, send_message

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
    since: datetime | None = (
        None  # records the datacenter wrote before are not sent; None sends all
    )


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
    kubectl = ["kubectl", "exec", "-n", config.namespace, config.pod, "-c", config.container]
    kubectl += ["--", "python", "-c", TAIL, path, str(offset)]
    # through ssh the remote shell parses the command again, so it goes as one quoted argument
    return [*config.ssh, shlex.join(kubectl)] if config.ssh else kubectl


def run(arguments: list[str]) -> bytes:
    """The command's output; raises if it fails or takes over 30 s."""
    return subprocess.run(arguments, capture_output=True, check=True, timeout=30).stdout


def read_new(output: bytes, offset: int, pod: str | None) -> tuple[list[dict], int, str]:
    """The complete records in a read from `offset` of `pod`'s file, the offset the next read starts
    from, and the pod that answered."""
    header, _, data = output.partition(b"\n")
    size, _, answered = header.decode().partition(" ")
    replaced = pod is not None and answered != pod  # a new pod starts its files again
    if replaced or int(size) < offset:
        logger.warning(f"The file of {pod} is now of {answered}; reading it from the start")
        return [], 0, answered
    complete = data[: data.rfind(b"\n") + 1]  # a line still being written waits for the next read
    records = []
    for line in complete.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        if isinstance(record, dict):
            records.append(record)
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
) -> None:
    """Publish what each file gained since the last poll, and a heartbeat after newly finished jobs;
    a file that cannot be read waits for the next poll."""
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
            records, offset, pod = read_new(output, offset, previous)
            records = [record for record in records if not before(record, progress.since)]
            if previous not in (None, pod) and progress.noted != pod:  # one note per new pod
                publish("events", replaced(file, previous, pod))
                progress.noted = pod
            tasks, finished = progress.tasks, []
            for record in records:
                if record.get("message_type") == "task":
                    try:
                        record = numbered(record, tasks + 1)
                    except Exception as error:
                        # passed over, like a line that is no record: waiting would stop the file for good
                        logger.warning(
                            f"Skipping a job that cannot be numbered ({error!r}): {record}"
                        )
                        continue
                    tasks += 1
                    finished.append(record)
                publish(topic, record)
            if beat := heartbeat(finished):
                publish(topic, beat)
            # after the records are on Kafka: a failure resends them under the same numbers, never skips
            progress.pods[file], progress.offsets[file], progress.tasks = pod, offset, tasks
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
    progress = Progress(since=since)
    while not stop.is_set():
        poll(vitro, progress, lambda topic, record: send_message(producer, topics[topic], record))
        stop.wait(vitro.poll_seconds)
    producer.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
