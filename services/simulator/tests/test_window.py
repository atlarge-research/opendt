"""A window runs OpenDC on the tasks so far, and reuses the run before it while nothing has changed."""

import json
from datetime import UTC, datetime, timedelta

import pandas as pd
from odt_common import ResultCache, TaskAccumulator, Topology
from odt_common.models import Task
from odt_common.result_cache import HORIZON
from simulator.calibration import CpuCalibrator
from simulator.main import SimulationService
from simulator.result_processor import SimulationResultProcessor

T0 = datetime(2022, 10, 6, 22, tzinfo=UTC)


class OpenDC:
    """Writes a run as OpenDC would: 10 kW every 30 s, from the trace's start to an hour past the
    window's end (odc_runner's HORIZON)."""

    runs = 0

    def run_simulation(self, run_dir, run_number, simulated_time, **_):
        self.runs += 1
        times = pd.date_range(T0, simulated_time + HORIZON, freq="30s")
        out = run_dir / "output/now/raw-output/0/seed=0"
        out.mkdir(parents=True)
        power = {"power_draw": 10000.0, "energy_usage": 1.0, "carbon_intensity": 1.0}
        pd.DataFrame(
            {
                "timestamp_absolute": times.as_unit("ms").astype("int64"),
                **power,
                "carbon_emission": 1.0,
            }
        ).to_parquet(out / "powerSource.parquet")
        (run_dir / "metadata.json").write_text(
            json.dumps({"run_number": run_number, "simulated_time": simulated_time.isoformat()})
        )
        return True, run_dir / "output"


def service(tmp_path):
    """A simulator without Kafka, with one task."""
    s = SimulationService.__new__(SimulationService)
    s.task_accumulator = TaskAccumulator()
    s.result_cache = ResultCache()
    s.opendc_runner = OpenDC()
    s.simulation_frequency = timedelta(minutes=5)
    s.run_number = 0
    s.resuming = False
    s.replay_until = {}
    s.completed_at, s.clock, s.changed_at = {}, None, None
    s.last_window = s.before = None
    s.last_ids, s.left_out, s.done = set(), set(), []
    s.scheduler = None
    s.cpu_profiles, s.decision, s.decide_url = {}, None, None
    s.calibrator = CpuCalibrator(s.cpu_profiles)
    s.simulated_topology = Topology.model_construct(clusters=[])
    s.output_base_dir = tmp_path
    s.result_processor = SimulationResultProcessor(tmp_path)
    task = {"duration": 1000, "cpu_count": 1, "cpu_capacity": 1000.0, "mem_capacity": 100}
    s.task_accumulator.add_task(Task(id=1, submission_time=T0, **task))
    return s


def test_reuses_the_run_before(tmp_path):
    s = service(tmp_path)
    s._run_simulation()
    s._run_simulation()
    assert s.opendc_runner.runs == 1
    metadata = json.loads((tmp_path / "opendc/run_2/metadata.json").read_text())
    assert metadata["cached"] and metadata["simulated_time"] == "2022-10-06T22:10:00+00:00"
    assert metadata["run_number"] == 2
    power = pd.read_parquet(tmp_path / "agg_results.parquet")
    assert power["timestamp"].max() == T0 + timedelta(minutes=10) and power["cached"].tolist()[-1]


def test_restart_keeps_existing_windows_and_resumes_at_the_current_boundary(tmp_path, monkeypatch):
    class Kafka:
        listener = None

        def assign(self, partitions):
            assert partitions == []

        def subscribe(self, topics, listener=None):
            Kafka.listener = listener

        def partitions_for_topic(self, _):
            return []

        def poll(self, **_):
            return {}

    output = tmp_path / "live" / "simulator"
    old = service(output)
    old._run_simulation()
    old._run_simulation()
    opendc = output / "opendc"
    old_metadata = (opendc / "run_2/metadata.json").read_bytes()
    old_power = pd.read_parquet(output / "agg_results.parquet")
    incomplete = opendc / "run_9/metadata.json"
    incomplete.parent.mkdir()
    incomplete.write_text('{"simulated_time":')
    existing_file = opendc / "run_12"
    existing_file.write_text("existing artifact")
    (opendc / "run_99-example").mkdir()

    monkeypatch.setattr("simulator.main.get_kafka_consumer", lambda **_: Kafka())
    monkeypatch.setattr("simulator.main.OpenDCRunner", lambda **_: OpenDC())
    resumed = SimulationService(
        "jobs", "topology", "sim.topology", "system", 5, str(tmp_path), "live"
    )
    resumed.simulated_topology = old.simulated_topology
    assert resumed.run_number == 12
    assert type(Kafka.listener).__name__ == "Resume"  # the tasks before the restart come back
    assert resumed.task_accumulator.last_simulation_time == T0 + timedelta(minutes=10)

    task = old.task_accumulator.get_all_tasks()[0]
    resumed.task_accumulator.add_task(task)
    stale = (T0 + timedelta(minutes=14)).isoformat()
    resumed._process_workload_message({"message_type": "heartbeat", "timestamp": stale})
    assert resumed.run_number == 12

    # A path occupied after startup must also be left alone.
    (opendc / "run_13").mkdir()
    current = (T0 + timedelta(minutes=31)).isoformat()
    resumed._process_workload_message({"message_type": "heartbeat", "timestamp": current})
    metadata = json.loads((opendc / "run_14/metadata.json").read_text())
    assert metadata == {
        "run_number": 14,
        "simulated_time": (T0 + timedelta(minutes=30)).isoformat(),
    }
    assert not list((opendc / "run_13").iterdir())
    assert (opendc / "run_2/metadata.json").read_bytes() == old_metadata
    assert incomplete.read_text() == '{"simulated_time":'
    assert existing_file.read_text() == "existing artifact"
    power = pd.read_parquet(output / "agg_results.parquet")
    pd.testing.assert_frame_equal(power.iloc[: len(old_power)], old_power)
    assert power["timestamp"].max() == T0 + timedelta(minutes=30)


def test_a_restart_reads_the_tasks_the_earlier_windows_simulated_again(tmp_path):
    """After a restart the workload topic is read from its start: a message before the group's committed
    offset only gives its task back to the accumulator (the earlier windows already ran on it, so a heartbeat
    starts no window and nothing is decided or calibrated again); the messages after it, as usual."""
    from types import SimpleNamespace

    from kafka import TopicPartition
    from simulator.main import Resume

    class Consumer:
        seeks = []

        def committed(self, partition):
            return 2 if partition.topic == "jobs" else 9

        def seek_to_beginning(self, *partitions):
            self.seeks += partitions

    s = service(tmp_path)
    s.workload_topic, s.status_topic, s.consumer, s.replay_until = (
        "jobs",
        "dc.status",
        Consumer(),
        {},
    )
    s.changes = SimpleNamespace(poll=lambda **_: {})
    jobs, status = TopicPartition("jobs", 0), TopicPartition("dc.status", 0)
    Resume(s).on_partitions_assigned([jobs, status])
    assert s.replay_until == {jobs: 2} and s.consumer.seeks == [jobs]  # never the cluster states

    def message(offset, value):
        return SimpleNamespace(topic="jobs", partition=0, offset=offset, value=value)

    task = {"duration": 1000, "cpu_count": 1, "cpu_capacity": 1000.0, "mem_capacity": 100}
    s.process_message(
        message(0, {"message_type": "task", "task": {"id": 5, "submission_time": T0, **task}})
    )
    late = (T0 + timedelta(minutes=30)).isoformat()
    s.process_message(message(1, {"message_type": "heartbeat", "timestamp": late}))
    assert {t.id for t in s.task_accumulator.get_all_tasks()} == {1, 5}
    assert s.opendc_runner.runs == 0
    s.process_message(message(2, {"message_type": "heartbeat", "timestamp": late}))
    assert s.opendc_runner.runs == 1


def test_after_a_scale_change_the_jobs_the_cluster_finished_keep_their_result(tmp_path):
    """On a live run, the cluster changes from 4 workers to 1 at T: the windows after T simulate only the
    jobs it had not finished at T, so no job finished before T waits or runs again on 1 worker. A replay
    keeps simulating its whole trace on the changed topology (a what-if)."""
    from types import SimpleNamespace

    from .test_decision import topology

    def done(id, submitted, finished):
        task = {"id": id, "submission_time": T0 + timedelta(minutes=submitted), "duration": 60_000}
        task |= {"cpu_count": 1, "cpu_capacity": 1000.0, "mem_capacity": 100}
        source = {"job_name": f"image-batch-{id}", "terminal_status": "Complete"}
        source |= {"completion_time": (T0 + timedelta(minutes=finished)).isoformat()}
        return {"message_type": "task", "task": task, "source": source}

    def beat(minutes):
        return {
            "message_type": "heartbeat",
            "timestamp": (T0 + timedelta(minutes=minutes)).isoformat(),
        }

    def simulator(live):
        s = service(tmp_path / ("live" if live else "replay"))
        s.task_accumulator = TaskAccumulator()
        s.changes = SimpleNamespace(poll=lambda **_: {})
        s.seen, s.marks = [], []
        record = s.opendc_runner.run_simulation

        def recording(tasks, **arguments):
            s.seen.append((arguments["simulated_time"], sorted(t.id for t in tasks)))
            changed = arguments["run_dir"] / "changed.json"
            s.marks.append(json.loads(changed.read_text()) if changed.exists() else None)
            return record(**arguments)

        s.opendc_runner.run_simulation = recording
        four = topology("cloud0", "cloud1", "cloud2", "cloud3").model_dump(mode="json")
        s._process_topology_update_message(four)
        for id in (1, 2, 3):
            message = done(id, id, id + 1)
            s._process_workload_message(message if live else {**message, "source": None})
        s._process_workload_message(beat(12))  # a window, on 4 workers
        # finished before T, but after that window ran: no window before T has it
        message = done(6, 7, 9)
        s._process_workload_message(message if live else {**message, "source": None})
        s._process_topology_update_message(topology("cloud0").model_dump(mode="json"))  # T: 12 min
        for id, submitted, finished in ((4, 11, 14), (5, 13, 16)):
            message = done(id, submitted, finished)
            s._process_workload_message(message if live else {**message, "source": None})
        s._process_workload_message(beat(21))  # a window after T, on 1 worker
        # a second change, at 21 min: the jobs left out at T stay out
        s._process_topology_update_message(topology("cloud0", "cloud1").model_dump(mode="json"))
        message = done(7, 20, 23)
        s._process_workload_message(message if live else {**message, "source": None})
        s._process_workload_message(beat(30))
        return s.seen, s.marks

    (before, after, again), marks = simulator(live=True)
    # job 6 does not wait or run again on 1 worker
    assert before[1] == [1, 2, 3] and after[1] == [4, 5] and again[1] == [7]
    # the API takes the jobs left out from the window before the change, and job 6 with the cluster's times
    at = [(T0 + timedelta(minutes=m)).isoformat() for m in (12, 21)]
    six = {"task_id": 6} | {
        key: (T0 + timedelta(minutes=m)).isoformat()
        for key, m in (("submit", 7), ("start", 8), ("finish", 9))
    }
    assert marks == [
        None,
        {"at": at[0], "before": "run_1", "done": [six]},
        {"at": at[1], "before": "run_2", "done": []},
    ]
    (before, after, again), marks = simulator(live=False)
    assert marks == [None, None, None]
    assert before[1] == [1, 2, 3] and again[1] == [1, 2, 3, 4, 5, 6, 7]


def live(tmp_path):
    """A live simulator on 4 workers that ran a window at 12 min on jobs 1-3, and a job as dc-vitro sends it once
    the cluster finished it."""
    from types import SimpleNamespace

    from .test_decision import topology

    def done(id, submitted, finished):
        task = {"id": id, "submission_time": T0 + timedelta(minutes=submitted), "duration": 60_000}
        task |= {"cpu_count": 1, "cpu_capacity": 1000.0, "mem_capacity": 100}
        source = {"job_name": f"image-batch-{id}", "terminal_status": "Complete"}
        source |= {"completion_time": (T0 + timedelta(minutes=finished)).isoformat()}
        return {"message_type": "task", "task": task, "source": source}

    def beat(minutes):
        return {
            "message_type": "heartbeat",
            "timestamp": (T0 + timedelta(minutes=minutes)).isoformat(),
        }

    def scale(*names):
        s._process_topology_update_message(topology(*names).model_dump(mode="json"))

    s = service(tmp_path)
    s.task_accumulator = TaskAccumulator()
    s.changes = SimpleNamespace(poll=lambda **_: {})
    s.seen, s.marks = [], []
    record = s.opendc_runner.run_simulation

    def recording(tasks, **arguments):
        s.seen.append(sorted(t.id for t in tasks))
        changed = arguments["run_dir"] / "changed.json"
        s.marks.append(json.loads(changed.read_text()) if changed.exists() else None)
        return record(**arguments)

    s.opendc_runner.run_simulation = recording
    scale("cloud0", "cloud1", "cloud2", "cloud3")
    for id in (1, 2, 3):
        s._process_workload_message(done(id, id, id + 1))
    s._process_workload_message(beat(12))
    return s, done, beat, scale


def test_several_scale_changes_before_one_window_keep_every_finished_job(tmp_path):
    """Job 6 finished at 9 min, after the window at 12 min ran; two changes come before the next window (dc-vitro
    scales one worker at a time). The second change does not drop job 6: it stays done, not simulated."""
    s, done, beat, scale = live(tmp_path)
    s._process_workload_message(done(6, 7, 9))
    scale("cloud0", "cloud1", "cloud2")
    scale("cloud0", "cloud1")
    s._process_workload_message(done(4, 11, 20))
    s._process_workload_message(beat(21))
    assert s.seen == [[1, 2, 3], [4]]
    assert [job["task_id"] for job in s.marks[1]["done"]] == [6]
    assert s.marks[1]["before"] == "run_1"


def test_a_job_read_after_a_scale_change_it_finished_before_is_not_simulated(tmp_path):
    """dc-vitro sends job 6, finished at 9 min, only after the change at 13 min was read: it keeps the cluster's
    times like a job read before the change, and no window after the change simulates it."""
    s, done, beat, scale = live(tmp_path)
    s._process_workload_message(beat(13))
    scale("cloud0")
    s._process_workload_message(done(6, 7, 9))
    s._process_workload_message(done(6, 7, 9))  # Kafka delivers at least once
    s._process_workload_message(done(4, 11, 20))
    s._process_workload_message(beat(21))
    assert s.seen == [[1, 2, 3], [4]]
    assert [job["task_id"] for job in s.marks[1]["done"]] == [6]
