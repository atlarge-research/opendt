"""The simulator: runs OpenDC on the replayed workload, one window of operation at a time."""

import copy
import json
import logging
import os
import shutil
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from kafka import ConsumerRebalanceListener, TopicPartition
from odt_common import ResultCache, TaskAccumulator, load_config_from_env
from odt_common.config import SCHEDULER, DecisionPolicy, DynamicConfigEvent
from odt_common.models import Fragment, Task, Topology, TopologySnapshot
from odt_common.odc_runner import OpenDCRunner
from odt_common.utils import get_kafka_bootstrap_servers, get_kafka_consumer

from simulator.calibration import CpuCalibrator
from simulator.decision import DecisionMaker
from simulator.result_processor import SimulationResultProcessor

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

REASON_MOST = 2000  # the characters of a reason the scale API takes
# longer than the scale API waits for dc-vitro (300 s), so the simulator hears what it did
SCALE_TIMEOUT = 330


def saved_windows(directory: Path, latest: datetime | None) -> tuple[int, datetime | None]:
    """The highest occupied window number and the newest completed time, including earlier results."""
    number = 0
    for path in directory.glob("run_*"):
        suffix = path.name.removeprefix("run_")
        if not (suffix.isascii() and suffix.isdecimal()):
            continue
        number = max(number, int(suffix))
        try:
            stamp = datetime.fromisoformat(
                json.loads((path / "metadata.json").read_text())["simulated_time"]
            )
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if stamp.tzinfo is None:  # older metadata may store UTC without an offset
            stamp = stamp.replace(tzinfo=UTC)
        latest = stamp if latest is None else max(latest, stamp)
    return number, latest


def profiled(task: Task, cores: float) -> Task:
    """The task with a fixed CPU profile in place of the fragments it came with: `cores` cores for as
    long as it runs, in the fragments' unit (the share of the task's CPUs, as MHz)."""
    usage = cores / task.cpu_count * task.cpu_capacity
    whole = Fragment(id=task.id, duration=task.duration, cpu_count=task.cpu_count, cpu_usage=usage)
    return task.model_copy(update={"fragments": [whole]})


def ran(task: Task, finished: datetime) -> dict[str, Any]:
    """A job the cluster finished, as the API keeps it: submitted, started (its run time before the finish),
    and finished."""
    started = finished - timedelta(milliseconds=task.duration)
    times = {"submit": task.submission_time, "start": started, "finish": finished}
    return {"task_id": task.id} | {key: time.isoformat() for key, time in times.items()}


def failure(error: Exception) -> str:
    """Why a request to the scale API failed: the API's own detail when it answered one (e.g., kubectl's
    error), "timed out" when it did not answer in time, else the error."""
    if isinstance(error, TimeoutError) or isinstance(getattr(error, "reason", None), TimeoutError):
        return "timed out"
    if isinstance(error, urllib.error.HTTPError):
        try:
            return str(json.loads(error.read())["detail"])[:300]
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return str(error)[:300]


def outcome(
    record: dict[str, Any], sent: dict[str, Any], made: list[dict] | None, error: str | None = None
) -> dict[str, Any]:
    """What came of an evaluation's up or down, sent to the scale API: applied (the workers changed, or only
    logged in a dry run), refused by a rail (paused, cooling down, held after a manual change), unchanged (no
    worker to change, e.g. the last one that takes jobs), or failed (the API failed or was not there; kubectl
    failed). `made`, the decisions the API answered; None when it failed, with the `error`."""
    applied = {
        "time": record["time"],
        "action": sent["action"],
        "count": sent.get("count", 1),
        "request_id": sent["request_id"],
    }
    if made is None:
        # timed out: dc-vitro may still change the workers
        result = "unknown" if error == "timed out" else "failed"
        return applied | {"outcome": result, "nodes": [], "detail": error, "dry_run": None}
    nodes = [d["node"] for d in made if d.get("node")]
    errors = [d["error"] for d in made if d.get("error")]
    refused = next((d["refused"] for d in made if d.get("refused")), None)
    if errors:
        result, detail = "failed", "; ".join(errors)
    elif nodes:
        result, detail = (
            "applied",
            ", ".join(f"{d.get('action')} {d['node']}" for d in made if d.get("node")),
        )
    elif refused:
        result, detail = "refused", refused
    else:
        result, detail = "unchanged", next((d.get("reason") for d in made if d.get("reason")), None)
    dry_run = any(d.get("dry_run") for d in made) if made else None
    return applied | {"outcome": result, "nodes": nodes, "detail": detail, "dry_run": dry_run}


class Resume(ConsumerRebalanceListener):
    """On a restart, the workload topic again from its start: the tasks before the group's committed offsets
    are those the earlier windows simulated, and each window simulates all tasks from the trace's start."""

    def __init__(self, service: "SimulationService"):
        self.service = service

    def on_partitions_revoked(self, revoked):
        pass

    def on_partitions_assigned(self, assigned):
        s = self.service
        for partition in assigned:
            if partition.topic == s.workload_topic and partition not in s.replay_until:
                s.replay_until[partition] = s.consumer.committed(partition) or 0
                s.consumer.seek_to_beginning(partition)


class SimulationService:
    """Core simulation service that processes workload and runs OpenDC simulations.

    The service:
    1. Listens to dc.workload (tasks) and dc.topology (topology snapshots)
    2. Accumulates tasks chronologically
    3. Triggers simulations at specified frequency (simulated time)
    4. Caches results based on topology hash + task count
    5. With `decide_seconds`, follows dc.status too (the in-vitro datacenter's cluster states), for the
       decision maker (decision.py); with `decide_url`, sends the up or down it recommends to the scale API
    """

    def __init__(
        self,
        workload_topic: str,
        topology_topic: str,
        sim_topology_topic: str,
        system_topic: str,
        simulation_frequency_minutes: int,
        run_output_dir: str,
        run_id: str,
        consumer_group: str = "simulators",
        cpu_allocation_ratio: float | None = None,
        cpu_profiles: dict[str, float] | None = None,
        status_topic: str | None = None,
        decide_seconds: float | None = None,
        decide_url: str | None = None,
        decision_policy: DecisionPolicy | None = None,
    ):
        """Initialize the simulation service."""
        self.cpu_profiles = cpu_profiles or {}
        # the profiles follow the measured jobs (calibration.py): it changes them in place, for the next
        # jobs here and for the decision maker's scenarios; the windows and the evaluations keep their times
        self.calibrator = CpuCalibrator(self.cpu_profiles)
        self.status_topic = status_topic
        self.decide_url = decide_url
        self.consumer_group = consumer_group
        self.workload_topic = workload_topic
        self.topology_topic = topology_topic
        self.sim_topology_topic = sim_topology_topic
        self.system_topic = system_topic
        self.simulation_frequency = timedelta(minutes=simulation_frequency_minutes)
        self.run_id = run_id

        self.output_base_dir = Path(run_output_dir) / run_id / "simulator"
        self.output_base_dir.mkdir(parents=True, exist_ok=True)
        self.calibrator.folder = self.output_base_dir  # the checks, updates and jobs, for the API

        logger.info(f"Simulator output directory: {self.output_base_dir}")

        self.result_processor = SimulationResultProcessor(self.output_base_dir)
        logger.info("Initialized result processor")

        topics = [workload_topic] + ([status_topic] if decide_seconds and status_topic else [])
        # a decision waits up to SCALE_TIMEOUT for the scale API: longer than Kafka's default 300 s between polls
        self.consumer = get_kafka_consumer(
            topics=[], group_id=consumer_group, max_poll_interval_ms=(SCALE_TIMEOUT + 60) * 1000
        )
        # the topology and the changes from the control panel (the simulated topology, the
        # scheduler) apart, all of them from the start, read before each window: behind the workload
        # of a fast replay, which runs far ahead of the simulator, a change waited minutes; and a
        # restarted simulator finds the topology again, which dc-mock sends once
        self.changes = get_kafka_consumer(
            topics=[],
            group_id=None,
            enable_auto_commit=False,
        )
        self.changes.assign(
            [
                TopicPartition(topic, partition)
                for topic in (topology_topic, sim_topology_topic, system_topic)
                for partition in self.changes.partitions_for_topic(topic)
            ]
        )

        self.task_accumulator = TaskAccumulator()

        self.opendc_runner = OpenDCRunner(cpu_allocation_ratio=cpu_allocation_ratio)
        # the decision maker, when it is on: OpenDC on scenarios of the cluster states (decision.py)
        self.decision = (
            DecisionMaker(
                self.opendc_runner,
                self.output_base_dir,
                decide_seconds,
                self.cpu_profiles,
                policy=decision_policy,
            )
            if len(topics) > 1
            else None
        )

        # Topology state
        self.real_topology: Topology | None = None
        self.simulated_topology: Topology | None = None
        self.scheduler: str | None = None  # OpenDC's default until the control panel picks one

        self.run_number, last_window = saved_windows(
            self.output_base_dir / "opendc", self.result_processor.last_processed_time
        )
        self.task_accumulator.last_simulation_time = last_window
        # a live run: when the cluster finished each job, the latest time seen, and the last scale change
        self.completed_at: dict[int, datetime] = {}
        self.clock: datetime | None = None
        self.changed_at: datetime | None = None
        self.last_window: str | None = (
            None  # the folder of the last window, and of the last before the change
        )
        self.before: str | None = None
        self.last_ids: set[int] = set()  # the jobs of the last window
        # the jobs finished before a scale change, kept by a window before it
        self.left_out: set[int] = set()
        # of those, the ones no window had yet, with the times the cluster ran them: changed.json gives them to the API
        self.done: list[dict[str, Any]] = []
        self.resuming = last_window is not None
        self.replay_until: dict[
            TopicPartition, int
        ] = {}  # per partition, the offsets read before a restart
        self.consumer.subscribe(topics, listener=Resume(self) if self.resuming else None)

        self.result_cache = ResultCache()

        logger.info(f"Initialized SimulationService with run ID: {run_id}")
        logger.info(f"Consumer group: {consumer_group}")
        logger.info(
            f"Subscribed: {workload_topic}; from the start: {topology_topic}, {sim_topology_topic}, {system_topic}"
        )
        logger.info(
            f"Simulation frequency: {simulation_frequency_minutes} minutes (simulated time)"
        )

    def _run_simulation(self, heartbeat_time: datetime | None = None) -> None:
        """One window of operation: OpenDC on the tasks so far, up to the window's end, or the run of
        the window before if nothing changed since; then the window's power to agg_results.parquet."""
        tasks = self.task_accumulator.get_all_tasks()
        if self.simulated_topology is None or not tasks:
            return
        end = self.task_accumulator.get_next_simulation_time(self.simulation_frequency)
        if end is None:
            return
        if self.resuming and heartbeat_time is not None and heartbeat_time > end:
            # Resume on the previous time grid, without waiting for a heartbeat for each elapsed window.
            elapsed_windows = (heartbeat_time - end) // self.simulation_frequency
            end += elapsed_windows * self.simulation_frequency
        if self.changed_at:
            # the jobs the cluster finished before a scale change keep the result of a window before it
            tasks = [t for t in tasks if t.id not in self.left_out]
            if not tasks:
                return
        topology = self.simulated_topology
        while True:
            self.run_number += 1
            run_dir = self.output_base_dir / "opendc" / f"run_{self.run_number}"
            try:
                run_dir.mkdir(parents=True)
            except FileExistsError:
                continue
            break
        if self.changed_at:
            # what the API keeps of the jobs left out: the window before the change ran them
            changed = {"at": self.changed_at.isoformat(), "before": self.before, "done": self.done}
            (run_dir / "changed.json").write_text(json.dumps(changed))
        cached = self.result_cache.can_reuse(topology, self.scheduler, len(tasks), end)
        if cached:
            self._reuse(self.result_cache.last_run_dir, run_dir, end)
        else:
            ok, _ = self.opendc_runner.run_simulation(
                tasks=tasks,
                topology=topology,
                run_dir=run_dir,
                run_number=self.run_number,
                simulated_time=end,
                timeout_seconds=120,
                scheduler=self.scheduler,
                # what the API reads: the cluster up to now, and the jobs' finish times
                exports=("powerSource", "host", "service"),
                future=True,
            )
            if not ok:
                logger.error(f"Simulation {self.run_number} failed")
                return
            self.result_cache.update(topology, self.scheduler, len(tasks), end, run_dir)
        logger.info(
            f"Window {self.run_number}, up to {end.isoformat()}: {len(tasks)} tasks"
            + (", the run before reused" if cached else "")
        )
        try:
            self.result_processor.process_simulation_results(
                self.run_number, run_dir / "output", end, cached
            )
        except Exception as e:
            logger.error(f"Failed to process simulation results: {e}", exc_info=True)
        self.task_accumulator.last_simulation_time = end
        self.resuming = False
        self.last_window = run_dir.name
        self.last_ids = {t.id for t in tasks}

    def _reuse(self, cached: Path, run_dir: Path, end: datetime) -> None:
        """The run of the window before, copied for this window; its metadata.json, with this
        window's time, written last, as a run with metadata.json counts as complete."""
        shutil.copytree(
            cached,
            run_dir,
            ignore=shutil.ignore_patterns("metadata.json", "changed.json"),
            dirs_exist_ok=True,
        )
        metadata = json.loads((cached / "metadata.json").read_text())
        metadata["run_number"] = self.run_number
        metadata["simulated_time"] = end.replace(microsecond=0).isoformat()
        metadata["wall_clock_time"] = (
            datetime.now(UTC).replace(microsecond=0, tzinfo=None).isoformat()
        )
        metadata["cached"] = True
        (run_dir / "metadata.json").write_text(json.dumps(metadata, indent=2))

    def _process_workload_message(self, message_data: dict[str, Any]) -> None:
        """A task joins the accumulated ones; a heartbeat may start a window of operation."""
        message_type = message_data.get("message_type")
        if message_type == "task":
            task, name, kind = self._task(message_data)
            finished = self.completed_at.get(task.id)
            if (
                self.changed_at
                and finished
                and finished < self.changed_at
                and task.id not in self.task_accumulator.ids
            ):
                # finished before the last scale change, read after it: it keeps the times the cluster ran it
                self.left_out.add(task.id)
                self.done.append(ran(task, finished))
            if kind:
                self._measured(kind, task.id, message_data["source"])
            if self.decision and name:  # a job that is done: its run time, for the decision maker
                complete = (message_data.get("source") or {}).get("terminal_status") in (
                    None,
                    "Complete",
                )
                self.decision.completed(name, task.submission_time, task.duration / 1000, complete)
            logger.debug(f"Received task {task.id} at {task.submission_time}")
            self.task_accumulator.add_task(task)
        elif message_type == "heartbeat":
            heartbeat_time = datetime.fromisoformat(message_data["timestamp"])
            self.clock = max(self.clock or heartbeat_time, heartbeat_time)
            self.calibrator.calibrate(heartbeat_time)
            if self.task_accumulator.should_simulate(heartbeat_time, self.simulation_frequency):
                for records in self.changes.poll(timeout_ms=100).values():
                    for message in records:
                        self.process_message(message)
                self._run_simulation(heartbeat_time)
        else:
            logger.warning(f"Unknown message_type: {message_type}")

    def _task(self, message_data: dict[str, Any]) -> tuple[Task, str, str | None]:
        """A task of dc.workload, its job's name, and its kind with a CPU profile; only the simulation takes the
        profile: the workload on Kafka keeps what was measured."""
        task = Task(**message_data["task"])
        source = message_data.get("source") or {}
        if completed := source.get("completion_time"):
            self.completed_at[task.id] = datetime.fromisoformat(completed)
        name = source.get("job_name") or ""
        kind = next((kind for kind in self.cpu_profiles if name.startswith(f"{kind}-")), None)
        if kind and task.cpu_count:
            task = profiled(task, self.cpu_profiles[kind])
        return task, name, kind

    def _measured(self, kind: str, task_id: int, source: dict[str, Any]) -> None:
        """A completed job of a kind with a profile: listed with its CPU measurement (dc-vitro's, cpu.py) against
        the CPU time modeled for it, the profile it is simulated with over the same run time; the measurement,
        if it is valid (numbers, a run time), for the calibrator. Without one, neither side has a value."""
        uid, completed = source.get("kubernetes_job_uid"), source.get("completion_time")
        if source.get("terminal_status") != "Complete" or not uid or not completed:
            return
        cpu, run = source.get("cpu_seconds"), source.get("run_seconds")
        valid = all(isinstance(value, int | float) for value in (cpu, run)) and run > 0 and cpu >= 0
        profile = self.cpu_profiles[kind]  # before the calibrator takes this job: the one it got
        self.calibrator.job(
            {"uid": uid, "task_id": task_id, "observer_task_id": source.get("observer_task_id")}
            | {"job": source.get("job_name"), "kind": kind, "completed": completed}
            | {"run_s": run if valid else None, "measured_cpu_s": cpu if valid else None}
            | {"profile": profile, "modeled_cpu_s": profile * run if valid else None}
        )
        if valid:
            self.calibrator.measured(uid, kind, datetime.fromisoformat(completed), cpu, run)

    def _process_status_message(self, message_data: dict[str, Any]) -> None:
        """A cluster state of the in-vitro datacenter, for the decision maker. It takes the shape of a
        worker from the twin's topology, which a new run otherwise reads only before its first window:
        until there is one, the changes are read here."""
        if self.simulated_topology is None:
            for records in self.changes.poll(timeout_ms=100).values():
                for message in records:
                    self.process_message(message)
        if stamp := message_data.get("timestamp"):
            self.clock = max(
                self.clock or datetime.fromisoformat(stamp), datetime.fromisoformat(stamp)
            )
            self.calibrator.calibrate(datetime.fromisoformat(stamp))
        record = self.decision.observe(message_data, self.simulated_topology, self.scheduler)
        if record and self.decide_url and record["recommended"] in ("up", "down"):
            self._apply(record)

    def _apply(self, record: dict[str, Any]) -> None:
        """Send the up or down an evaluation recommends to the scale API, as an automated decision of the
        decider "simulator": the in-vitro datacenter picks the workers, and applies it or refuses it by
        its rules (paused, cooling down, held after a manual change, the last worker). An up+2 or more
        opens that many workers at once (`count`), under one cooldown. A same or a none is no decision.
        An API that fails or is not there is logged: the simulator goes on. What came of it is recorded
        (applied.jsonl, by the evaluation's time), as a refusal is nowhere else: see `outcome`."""
        action = record["recommended"]
        # the whole reason, for the Decisions log; the scale API takes up to REASON_MOST characters
        body = {"action": action, "decider": "simulator", "reason": record["reason"][:REASON_MOST]}
        if (record.get("recommended_step") or 1) > 1:
            body["count"] = record["recommended_step"]
        body["request_id"] = f"simulator-{record['time']}"  # a retry would not be applied twice
        request = urllib.request.Request(self.decide_url, json.dumps(body).encode(), method="POST")
        request.add_header("Content-Type", "application/json")
        try:
            # the in-vitro datacenter reads the cluster, changes the worker and reads it again
            with urllib.request.urlopen(request, timeout=SCALE_TIMEOUT) as response:
                made = json.loads(response.read())["data"]
        except (OSError, ValueError, KeyError) as error:
            logger.warning(f"The {action} was not applied: {error}")
            self._record(outcome(record, body, None, failure(error)))
            return
        for decision in made:
            if decision.get("node"):
                logger.info(f"Applied {action}: {decision.get('action')} {decision['node']}")
            else:
                why = decision.get("refused") or decision.get("reason")
                logger.info(f"The {action} was not applied: {why}")
        self._record(outcome(record, body, made))

    def _record(self, applied: dict[str, Any]) -> None:
        with (self.decision.folder / "applied.jsonl").open("a") as file:
            file.write(json.dumps(applied) + "\n")

    def _process_topology_message(self, message_data: dict[str, Any]) -> None:
        """The real topology; the simulated one starts as a copy of it."""
        self.real_topology = TopologySnapshot(**message_data).topology
        if self.simulated_topology is None:
            self.simulated_topology = copy.deepcopy(self.real_topology)
            logger.info("Initialized simulated topology from real topology")

    def _process_topology_update_message(self, message_data: dict[str, Any]) -> None:
        """A new simulated topology (a Topology, not a TopologySnapshot). On a live run (its jobs have the
        time the cluster finished them), a new one is a scale change at the latest time seen: the windows
        after it simulate only the jobs not finished by then. A replay's is a what-if over the whole trace."""
        new = Topology(**message_data)
        # a change before the first window leaves nothing out: no window has the jobs' results yet
        if (
            self.completed_at
            and self.clock
            and self.last_window
            and self.simulated_topology not in (None, new)
        ):
            # every job done by now; one no window had yet keeps the times the cluster ran it, and so do those of
            # the changes since the last window: several changes can come before one window
            tasks = {t.id: t for t in self.task_accumulator.get_all_tasks()}
            finished = {i for i in tasks if self.completed_at.get(i, self.clock) < self.clock}
            done = [
                ran(tasks[i], self.completed_at[i])
                for i in sorted(finished - self.last_ids - self.left_out)
            ]
            self.done = (self.done if self.before == self.last_window else []) + done
            self.changed_at, self.before = self.clock, self.last_window
            self.left_out |= finished
            logger.info(
                f"Scale change at {self.clock.isoformat()}: the jobs finished before it keep their result"
            )
        self.simulated_topology = new
        logger.info(f"Simulated topology: {self.simulated_topology.total_host_count()} hosts")

    def _process_config_event(self, message_data: dict[str, Any]) -> None:
        """Follow a scheduler change; the other runtime settings are not the simulator's."""
        event = DynamicConfigEvent(**message_data)
        if event.setting_key == SCHEDULER and event.new_value != self.scheduler:
            self.scheduler = event.new_value
            logger.info(f"Scheduler: {self.scheduler}")

    def process_message(self, message):
        """Process a single Kafka message."""
        topic = message.topic
        value = message.value

        try:
            replayed = topic == self.workload_topic and message.offset < self.replay_until.get(
                TopicPartition(topic, message.partition), 0
            )
            if replayed:
                # read before a restart: only its task, which the earlier windows simulated, comes back
                if value.get("message_type") == "task":
                    self.task_accumulator.add_task(self._task(value)[0])
            elif topic == self.workload_topic:
                self._process_workload_message(value)
            elif topic == self.status_topic:
                self._process_status_message(value)
            elif topic == self.topology_topic:
                self._process_topology_message(value)
            elif topic == self.sim_topology_topic:
                self._process_topology_update_message(value)
            else:  # the system topic, the last one the consumer follows
                self._process_config_event(value)
        except Exception as e:
            logger.error(f"Error processing message from {topic}: {e}", exc_info=True)

    def run(self):
        """Run the simulation service (main event loop)."""
        logger.info("Starting Simulation Service")
        logger.info("Waiting for messages...")

        try:
            for message in self.consumer:
                self.process_message(message)

        except KeyboardInterrupt:
            logger.info("Received interrupt signal, shutting down...")
        finally:
            logger.info("Closing Kafka connections...")
            self.consumer.close()
            self.changes.close()
            logger.info("Simulation service stopped")


def main():
    config = load_config_from_env()
    logger.info(f"Loaded configuration for workload: {config.workload}")
    workload_topic = config.kafka.topics["workload"].name
    topology_topic = config.kafka.topics["topology"].name
    sim_topology_topic = config.kafka.topics["sim_topology"].name
    system_topic = config.kafka.topics["system"].name

    simulation_frequency_minutes = config.services.simulator.simulation_frequency_minutes
    cpu_allocation_ratio = config.services.simulator.cpu_allocation_ratio
    cpu_profiles = config.services.simulator.cpu_profiles
    decide_seconds = config.services.simulator.decide_seconds
    decide_url = config.services.simulator.decide_url
    decision_policy = config.services.simulator.decision
    run_output_dir = Path(os.getenv("DATA_DIR", "/app/data"))

    logger.info(f"Kafka bootstrap servers: {get_kafka_bootstrap_servers()}")
    logger.info(f"Workload topic: {workload_topic}")
    logger.info(f"Topology topic: {topology_topic}")
    logger.info(f"Simulated topology topic: {sim_topology_topic}")
    logger.info(f"Simulation frequency: {simulation_frequency_minutes} minutes")
    logger.info(f"CPU allocation ratio: {cpu_allocation_ratio or 'OpenDC default (1)'}")
    logger.info(f"CPU profiles [cores]: {cpu_profiles or 'none (the measured CPU of every job)'}")
    applies = f"its up and down go to {decide_url}" if decide_url else "recommends only"
    logger.info(
        f"Decision maker: {f'every {decide_seconds:g} s, {applies}' if decide_seconds else 'off'}"
    )
    if decide_seconds:
        logger.info(f"Decision policy: {decision_policy.model_dump()}")
    logger.info(f"Data directory: {run_output_dir}")

    run_id = os.getenv("RUN_ID")
    if not run_id:
        logger.error("RUN_ID environment variable not set")
        raise ValueError("RUN_ID environment variable is required")

    logger.info(f"Run ID: {run_id}")

    consumer_group = os.getenv("CONSUMER_GROUP", "simulators")

    # kafka-init has made the topics, so Kafka is up (docker-compose starts this service after it)
    service = SimulationService(
        workload_topic=workload_topic,
        topology_topic=topology_topic,
        sim_topology_topic=sim_topology_topic,
        system_topic=system_topic,
        simulation_frequency_minutes=simulation_frequency_minutes,
        run_output_dir=str(run_output_dir),
        run_id=run_id,
        consumer_group=consumer_group,
        cpu_allocation_ratio=cpu_allocation_ratio,
        cpu_profiles=cpu_profiles,
        status_topic=config.kafka.topics["status"].name,
        decide_seconds=decide_seconds,
        decide_url=decide_url,
        decision_policy=decision_policy,
    )
    service.run()


if __name__ == "__main__":
    main()
