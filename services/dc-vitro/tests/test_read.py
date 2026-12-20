"""dc-vitro publishes each record of the observer's files once, from where the last read stopped."""

import json
import shlex
import subprocess
import sys
import threading
import time

from dc_vitro import cpu, main
from odt_common.config import DcVitroConfig
from odt_common.models import Task, Topology

COMPLETED = "2026-10-05T09:30:40+00:00"
FRAGMENT = {"id": 7, "duration": 5000, "cpu_count": 1, "cpu_usage": 1992.0}
# a record of workload.jsonl, as Continuum's observer writes it
TASK = {
    "schema_version": 1,
    "message_type": "task",
    "timestamp": "2026-10-05T09:30:00.000000Z",
    "task": {
        "id": 7,
        "submission_time": "2026-10-05T09:30:00.000000Z",
        "duration": 31000,
        "cpu_count": 1,
        "cpu_capacity": 2400.0,
        "mem_capacity": 512,
        "fragments": [FRAGMENT],
    },
    "source": {
        "job_name": "image-batch-7",
        "image_count": 4,
        "completion_time": COMPLETED,
    },
}


def pod(files: dict[str, bytes], name: str = "adapter-1"):
    """A `run` that answers as the pod `name` would, by running the in-pod script on `files`."""

    def run(arguments: list[str]) -> bytes:
        *_, script, path, offset = arguments
        file = path.rsplit("/", 1)[1]
        if file not in files:
            raise subprocess.CalledProcessError(1, arguments, stderr=b"No such file")
        source = script.replace("open(sys.argv[1],'rb')", "__import__('io').BytesIO(DATA)")
        code = f"DATA={files[file]!r}\n{source}"
        return subprocess.run(
            [sys.executable, "-c", code, path, offset],
            capture_output=True,
            check=True,
            env={"HOSTNAME": name},
        ).stdout

    return run


def polled(
    files, progress, name="adapter-1", config=None, put=lambda config, topology: None, meter=None
):
    published = []
    main.poll(
        config or DcVitroConfig(),
        progress,
        lambda topic, record: published.append((topic, record)),
        pod(files, name),
        put,
        *([meter] if meter else []),
    )
    return published


def started():
    """The progress of a dc-vitro that has reached every file, at its start."""
    return main.Progress(offsets=dict.fromkeys(main.FILES, 0))


def job(number):
    """A line of workload.jsonl: the observer's job `number`."""
    task = {**TASK["task"], "id": number, "fragments": [{**FRAGMENT, "id": number}]}
    return json.dumps({**TASK, "task": task}).encode() + b"\n"


def test_each_record_is_published_once_from_where_the_last_read_stopped():
    files = {"cluster-state.jsonl": b'{"n": 1}\n{"n": 2}\n{"n":'}  # the third line is being written
    progress = started()

    assert polled(files, progress) == [("status", {"n": 1}), ("status", {"n": 2})]
    assert polled(files, progress) == []  # nothing new, the half line still waits

    files["cluster-state.jsonl"] += b' 3}\n{"n": 4}\n'
    assert polled(files, progress) == [("status", {"n": 3}), ("status", {"n": 4})]


def test_every_file_goes_to_its_topic_and_a_missing_file_does_not_stop_the_others():
    files = {"workload.jsonl": job(7), "observer-events.jsonl": b'{"e": 1}\n'}
    progress = started()

    (_, task), beat, event = polled(files, progress)
    # the heartbeat follows the finished job, at its completion
    assert beat == ("workload", {"message_type": "heartbeat", "timestamp": COMPLETED})
    assert event == ("events", {"e": 1})
    assert Task(**task["task"]).duration == 31000  # the observer's record is a task of OpenDT
    assert progress.offsets["cluster-state.jsonl"] == 0  # read again once the observer writes it
    assert polled(files, progress) == []  # no job finished since: no heartbeat


def measured_job(number, uid):
    record = json.loads(job(number))
    record["source"]["kubernetes_job_uid"] = uid
    return json.dumps(record).encode() + b"\n"


def test_a_finished_job_goes_with_its_cpu_measurement():
    meter = cpu.Meter()
    meter.measured["u-7"] = (29.4, 30.0)
    files = {"workload.jsonl": measured_job(7, "u-7") + job(8)}

    (_, measured), (_, unmeasured), _ = polled(files, started(), meter=meter)
    assert measured["source"] | {"cpu_seconds": 29.4, "run_seconds": 30.0} == measured["source"]
    assert measured["task"]["id"] == 1  # numbered by dc-vitro, as any job
    assert "cpu_seconds" not in unmeasured["source"]


def reading(meter, uid):
    """A reader of the job `uid` that runs until the event it returns is set, then keeps a measurement."""
    done = threading.Event()

    def reader():
        done.wait(5)
        meter.measured[uid] = (29.4, 30.0)

    meter.readers[uid] = threading.Thread(target=reader)
    meter.readers[uid].start()
    return done


def test_a_measurement_still_being_read_holds_its_job_not_the_cluster_states():
    meter = cpu.Meter()
    done = reading(meter, "u-2")
    files = {
        "workload.jsonl": measured_job(1, "u-1") + measured_job(2, "u-2") + job(3),
        "cluster-state.jsonl": b'{"n": 1}\n',
    }
    progress = started()

    began = time.monotonic()
    first = polled(files, progress, meter=meter)
    assert time.monotonic() - began < 1  # no wait for the reader
    # the job before it, its heartbeat and the cluster state go now; job 2 and the one after it wait
    assert [
        (topic, record.get("task", record).get("id", record.get("n"))) for topic, record in first
    ] == [
        ("workload", 1),
        ("workload", None),
        ("status", 1),
    ]
    assert polled(files, progress, meter=meter) == []  # still being read

    done.set()
    meter.readers["u-2"].join()
    (_, two), (_, three), _ = polled(files, progress, meter=meter)
    assert (
        two["task"]["id"] == 2 and two["source"]["cpu_seconds"] == 29.4
    )  # its number, and its measurement
    assert three["task"]["id"] == 3
    assert polled(files, progress, meter=meter) == []  # each job once


def test_a_job_waits_for_its_measurement_10_seconds_at_most(monkeypatch):
    meter = cpu.Meter()
    done = reading(meter, "u-1")
    files = {"workload.jsonl": measured_job(1, "u-1")}
    progress = started()
    clock = [100.0]
    monkeypatch.setattr(cpu.time, "monotonic", lambda: clock[0])

    assert polled(files, progress, meter=meter) == []
    clock[0] += cpu.WAIT + 1
    (_, one), _ = polled(files, progress, meter=meter)
    assert one["task"]["id"] == 1 and "cpu_seconds" not in one["source"]
    done.set()


def test_a_file_that_shrank_is_read_from_its_start_and_a_broken_line_is_skipped():
    files = {"resource-snapshots.jsonl": b'{"n": 1}\n{"n": 2}\n'}
    progress = started()
    polled(files, progress)

    files["resource-snapshots.jsonl"] = b'bad\n{"n": 9}\n'
    assert polled(files, progress) == []  # the shrink is noticed
    assert polled(files, progress) == [("resource_usage", {"n": 9})]


def test_a_new_pod_is_noted_once_and_read_from_its_start_even_with_longer_files():
    files = {"cluster-state.jsonl": b'{"n": 1}\n', "observer-events.jsonl": b'{"e": 1}\n'}
    progress = started()
    polled(files, progress)

    # another pod, its files already longer than what was read of the first
    files = {
        "cluster-state.jsonl": b'{"n": 7}\n{"n": 8}\n',
        "observer-events.jsonl": b'{"e": 2}\n{"e": 3}\n',
    }
    [(topic, note)] = polled(files, progress, "adapter-2")  # both files changed pod: one note
    assert (topic, note["event_type"]) == ("events", "pod.replaced")
    assert note["details"] == {
        "file": "cluster-state.jsonl",
        "previous_pod": "adapter-1",
        "pod": "adapter-2",
    }
    assert polled(files, progress, "adapter-2") == [
        ("status", {"n": 7}),
        ("status", {"n": 8}),
        ("events", {"e": 2}),
        ("events", {"e": 3}),
    ]


def test_jobs_keep_dc_vitros_own_numbers_across_pods():
    progress = started()
    first = polled({"workload.jsonl": job(1) + job(2)}, progress)
    polled({"workload.jsonl": job(1)}, progress, "adapter-2")  # the new pod is noticed
    second = polled({"workload.jsonl": job(1)}, progress, "adapter-2")  # and numbers from 1 again

    tasks = [record for _, record in first + second if record.get("message_type") == "task"]
    assert [task["task"]["id"] for task in tasks] == [1, 2, 3]
    assert [task["task"]["fragments"][0]["id"] for task in tasks] == [1, 2, 3]
    assert [task["source"]["observer_task_id"] for task in tasks] == [
        1,
        2,
        1,
    ]  # as the pod gave them


def test_through_ssh_the_command_is_one_quoted_argument():
    config = DcVitroConfig(ssh=["ssh", "-i", "/keys/id", "controller"])
    *ssh, remote = main.command(config, "workload.jsonl", 12)

    assert ssh == config.ssh
    assert shlex.split(remote) == main.command(DcVitroConfig(), "workload.jsonl", 12)
    assert shlex.split(remote)[-2:] == ["/var/lib/opendt/workload.jsonl", "12"]


def test_a_line_or_a_job_that_cannot_be_used_does_not_stop_the_file():
    task = TASK["task"]
    broken = [
        {"message_type": "task"},
        {"message_type": "task", "task": None},
        {**TASK, "task": {**task, "fragments": None}},
        {**TASK, "task": {**task, "fragments": [None]}},
        {**TASK, "source": None},
    ]
    jobs = b"".join(json.dumps(record).encode() + b"\n" for record in broken)
    files = {
        "cluster-state.jsonl": b'{"n": 1}\nnull\n[1]\nnot json\n{"n": 2}\n',
        "workload.jsonl": job(3) + jobs + job(4),
    }
    progress = started()

    *tasks, beat = [record for topic, record in polled(files, progress) if topic == "workload"]
    # the jobs around the broken ones arrive, numbered without a gap
    assert [(job["task"]["id"], job["source"]["observer_task_id"]) for job in tasks] == [
        (1, 3),
        (2, 4),
    ]
    assert beat["message_type"] == "heartbeat"
    assert progress.offsets["workload.jsonl"] == len(files["workload.jsonl"])
    assert polled(files, progress) == []  # and nothing is sent again


def test_after_kafka_fails_the_records_come_again_under_the_same_numbers():
    files = {"workload.jsonl": job(1) + job(2)}
    progress, sent = started(), []

    def kafka(topic, record):
        if len(sent) == 1 and "failed" not in progress.pods:  # the second record, once
            progress.pods["failed"] = "once"
            raise RuntimeError("Kafka does not answer")
        sent.append(record.get("task", {}).get("id"))

    for _ in range(2):
        main.poll(DcVitroConfig(), progress, kafka, pod(files))
    assert sent == [1, 1, 2, None]  # job 1 twice under number 1: the simulator takes it once


def test_dc_vitro_sends_what_is_written_after_it_starts_not_the_history():
    files = {"cluster-state.jsonl": b'{"n": 1}\n{"n": 2}\n', "workload.jsonl": job(1)}
    progress = main.Progress()

    assert polled(files, progress) == []  # what the files held before is not sent
    assert polled(files, progress) == []

    files["cluster-state.jsonl"] += b'{"n": 3}\n'
    files["workload.jsonl"] += job(2)
    (_, task), _beat, status = polled(files, progress)
    assert status == ("status", {"n": 3})
    assert (task["task"]["id"], task["source"]["observer_task_id"]) == (1, 2)  # numbered from 1


def test_with_a_history_dc_vitro_starts_that_many_minutes_back():
    def state(minute):
        return json.dumps({"timestamp": f"2026-11-27T10:{minute:02d}:00+00:00"}).encode() + b"\n"

    files = {"cluster-state.jsonl": state(0) + state(50) + state(58)}
    now = main.datetime(2026, 11, 27, 11, 0, tzinfo=main.UTC)

    def sent(minutes):
        config = DcVitroConfig(history_minutes=minutes)
        since = None if minutes < 0 else now - main.timedelta(minutes=minutes)
        records = polled(files, main.Progress(since=since), config=config)
        return [record["timestamp"][14:16] for _, record in records]

    assert sent(0) == []  # from when it starts
    assert sent(5) == ["58"]  # the last 5 minutes
    assert sent(15) == ["50", "58"]
    assert sent(100) == ["00", "50", "58"]  # further back than the files go: from their beginning
    assert sent(-1) == ["00", "50", "58"]  # from their beginning


def test_a_job_counts_by_its_completion_and_a_record_without_a_time_is_sent():
    since = main.datetime(2026, 10, 5, 9, 30, 30, tzinfo=main.UTC)
    assert not main.before(
        TASK, since
    )  # submitted at 09:30:00, before; completed at 09:30:40, after
    assert main.before({**TASK, "source": {"completion_time": "2026-10-05T09:30:10+00:00"}}, since)
    assert not main.before({"n": 1}, since)
    assert not main.before(TASK, None)


def state(*workers):
    """A line of cluster-state.jsonl with `workers`, each (name, ready, schedulable)."""
    workers = [
        {
            "node_name": name,
            "ready": ready,
            "schedulable": schedulable,
            "allocatable_cpu_count": 2.0,
            "allocatable_memory_mb": 7845.87,
        }
        for name, ready, schedulable in workers
    ]
    return json.dumps({"workers": workers}).encode() + b"\n"


def test_the_topology_is_the_workers_that_are_ready_and_take_jobs_by_name():
    status = json.loads(
        state(("cloud0", True, True), ("cloud1", True, False), ("cloud2", False, True))
    )
    topology = main.topology(status, DcVitroConfig(cluster="node9"))

    [cluster] = Topology(**topology).clusters  # a topology OpenDT accepts
    [host] = cluster.hosts
    assert (cluster.name, host.name, host.count) == ("node9", "cloud0", 1)
    assert (host.cpu.coreCount, host.cpu.coreSpeed, host.memory.memorySize) == (2, 2400, 7845870)
    power = host.cpuPowerModel
    assert (power.idlePower, power.maxPower, power.calibrationFactor) == (100, 200, 1)  # linear
    assert main.topology(json.loads(state(("cloud0", True, False))), DcVitroConfig()) is None


def test_the_topology_is_sent_when_the_workers_that_take_jobs_change():
    sent, progress = [], started()

    def put(config, topology):
        sent.append([host["name"] for host in topology["clusters"][0]["hosts"]])

    files = {"cluster-state.jsonl": state(("cloud0", True, True), ("cloud1", True, True))}
    polled(files, progress, put=put)
    files["cluster-state.jsonl"] += state(
        ("cloud0", True, True), ("cloud1", True, True)
    )  # the same
    polled(files, progress, put=put)
    files["cluster-state.jsonl"] += state(
        ("cloud0", True, True), ("cloud1", True, False)
    )  # one stops
    polled(files, progress, put=put)
    files["cluster-state.jsonl"] += state(
        ("cloud0", True, True), ("cloud1", True, True)
    )  # and is back
    polled(files, progress, put=put)

    assert sent == [["cloud0", "cloud1"], ["cloud0"], ["cloud0", "cloud1"]]


def test_a_topology_the_api_did_not_take_is_sent_again_and_the_states_still_arrive():
    calls, progress = [], started()

    def put(config, topology):
        calls.append(topology)
        if len(calls) == 1:
            raise OSError("the API does not answer")

    files = {"cluster-state.jsonl": state(("cloud0", True, True))}
    assert len(polled(files, progress, put=put)) == 1  # the state is on Kafka all the same
    files["cluster-state.jsonl"] += state(("cloud0", True, True))
    polled(files, progress, put=put)

    assert len(calls) == 2 and progress.topology == calls[1]


def test_the_dashboard_gets_the_counts_of_a_cluster_state():
    counts = {"queued_jobs": 3, "active_jobs": 8, "finished_jobs": 0, "workers": 6}
    status = {
        "timestamp": "2026-11-27T21:30:00+00:00",
        "counts": counts | {"ready_schedulable_workers": 4},
    }

    assert main.observed(status) == {
        "timestamp": "2026-11-27T21:30:00+00:00",
        "jobs_waiting": 3,
        "jobs_running": 8,
        "workers": 6,
        "workers_taking_jobs": 4,
    }


def test_after_a_restart_dc_vitro_goes_on_where_it_stopped(tmp_path):
    saved = tmp_path / "progress.json"
    since = main.datetime(2026, 10, 5, 9, tzinfo=main.UTC)
    files = {"workload.jsonl": job(1) + job(2)}
    progress = main.load(saved, since)  # a new run
    progress.offsets = dict.fromkeys(main.FILES, 0)
    polled(files, progress)
    main.save(saved, progress)

    files["workload.jsonl"] += job(3)  # written while dc-vitro was down
    again = main.load(saved, main.datetime(2030, 1, 1, tzinfo=main.UTC))  # dc-vitro starts again
    (_, task), _beat = polled(files, again)

    assert again.since == since  # of the run, not of the restart
    assert (task["task"]["id"], task["source"]["observer_task_id"]) == (
        3,
        3,
    )  # the next number, once
    assert polled(files, again) == []


def test_the_task_file_keeps_each_finished_job_with_its_times():
    """A job as the observer records it on node9: submitted, started in its container a second later, done there
    after 26 s, and complete as a Job 4 s after that; its turnaround is to the Job's completion, its result."""
    source = {
        "job_name": "image-batch-722529baa6b8",
        "start_time": "2026-12-03T10:43:50+00:00",
        "execution_start_time": "2026-12-03T10:43:51+00:00",
        "execution_completion_time": "2026-12-03T10:44:17+00:00",
        "completion_time": "2026-12-03T10:44:21+00:00",
        "terminal_status": "Complete",
    }
    task = {**TASK["task"], "submission_time": "2026-12-03T10:43:50+00:00", "duration": 26000}
    assert main.finished({**TASK, "task": task, "source": source}) == {
        "job": "image-batch-722529baa6b8",
        "id": 7,
        "submitted": "2026-12-03T10:43:50+00:00",
        "started": "2026-12-03T10:43:51+00:00",
        "completed": "2026-12-03T10:44:21+00:00",
        "status": "Complete",
        "wait_s": 1.0,
        "run_s": 26.0,
        "turnaround_s": 31.0,
    }
    # without the execution times: no start, the run time the task's duration
    kept = main.finished(TASK)
    assert (kept["started"], kept["wait_s"], kept["run_s"]) == (None, None, 31.0)
    assert kept["turnaround_s"] == 40.0  # 09:30:00 to 09:30:40
    # a failed job is kept as one: it missed the goal
    assert (
        main.finished({**TASK, "source": {**source, "terminal_status": "Failed"}})["status"]
        == "Failed"
    )
    # a heartbeat, a cluster state: no job
    assert main.finished({"message_type": "heartbeat", "timestamp": COMPLETED}) is None
    assert main.finished({"message_type": "cluster_state"}) is None


def cluster(time, *workers, queued=(), active=()):
    """A cluster state: workers as (name, ready, schedulable), jobs as (name, submitted, worker)."""

    def jobs(found):
        return [{"job_name": n, "creation_time": t, "node_name": w} for n, t, w in found]

    return {
        "timestamp": time,
        "workers": [{"node_name": n, "ready": r, "schedulable": s} for n, r, s in workers],
        "jobs": {"queued": jobs(queued), "active": jobs(active), "finished": []},
        "counts": {"queued_jobs": len(queued), "active_jobs": len(active), "workers": len(workers)},
    }


def test_how_each_worker_is_used():
    """A job counts on its worker from when its pod is placed there, waiting or running."""
    found = cluster(
        "2026-12-03T10:00:00+00:00",
        ("cloud0", True, True),
        ("cloud1", True, True),
        ("cloud2", True, False),
        ("cloud3", True, False),
        ("cloud4", False, True),
        queued=[("job-1", "2026-12-03T09:59:00+00:00", "cloud0"), ("job-2", "x", None)],
        active=[("job-3", "2026-12-03T09:58:00+00:00", "cloud2")],
    )
    assert main.usage(found)["workers"] == {
        "cloud0": {"state": "busy", "jobs": 1},
        "cloud1": {"state": "idle", "jobs": 0},
        "cloud2": {"state": "draining", "jobs": 1},
        "cloud3": {"state": "cordoned", "jobs": 0},
        "cloud4": {"state": "not ready", "jobs": 0},
    }
    assert [(j["job"], j["state"], j["node"]) for j in main.unfinished(found)["jobs"]] == [
        ("job-1", "waiting", "cloud0"),
        ("job-2", "waiting", None),
        ("job-3", "running", "cloud2"),
    ]


def test_the_run_folder_has_what_the_api_reads(tmp_path):
    """The cluster states' counts each time; the workers' usage only when it changes; the jobs not done at the
    latest state; the finished jobs."""
    taking = ("cloud0", True, True)
    with main.Recorder(tmp_path) as recorder:
        recorder.record("status", cluster("2026-12-03T10:00:00+00:00", taking))
        recorder.record("status", cluster("2026-12-03T10:00:01+00:00", taking))  # the same usage
        late = ("job-1", "2026-12-03T09:58:00+00:00", "cloud0")
        recorder.record("status", cluster("2026-12-03T10:00:02+00:00", taking, active=[late]))
        assert not (tmp_path / "unfinished.json").exists()  # once per poll
        recorder.flush()
        assert json.loads((tmp_path / "unfinished.json").read_text())["jobs"][0]["job"] == "job-1"
        recorder.record("status", cluster("2026-12-03T10:00:03+00:00", taking))
        recorder.record("workload", TASK)
        recorder.record("events", {"e": 1})

    def lines(name):
        return [json.loads(line) for line in (tmp_path / name).read_text().splitlines()]

    assert len(lines("observed.jsonl")) == 4
    assert [u["workers"]["cloud0"]["state"] for u in lines("workers.jsonl")] == [
        "idle",
        "busy",
        "idle",
    ]
    # the last state's, written when the recorder closes
    pending = json.loads((tmp_path / "unfinished.json").read_text())
    assert pending == {"timestamp": "2026-12-03T10:00:03+00:00", "jobs": []}
    assert [t["job"] for t in lines("tasks.jsonl")] == ["image-batch-7"]


def test_a_failed_job_is_written_as_a_job_that_missed_the_goal(tmp_path):
    """The observer writes no workload record for a failed job, only a job.failed event: the job goes into
    tasks.jsonl with the status Failed, its submission as the cluster states showed it, and the event's time as
    its end, so the goal counts it as missed rather than never seen."""
    taking = ("cloud0", True, True)
    running = ("job-1", "2026-12-03T09:59:00+00:00", "cloud0")
    failed = {
        "event_type": "job.failed",
        "timestamp": "2026-12-03T10:00:30+00:00",
        "details": {"kubernetes_job_uid": "u-1", "job_name": "job-1"},
    }
    with main.Recorder(tmp_path) as recorder:
        recorder.record("status", cluster("2026-12-03T10:00:00+00:00", taking, active=[running]))
        recorder.record("events", failed)
        recorder.record(
            "events", {**failed, "details": {"job_name": "job-2"}}
        )  # never seen running
    [one, two] = [json.loads(line) for line in (tmp_path / "tasks.jsonl").read_text().splitlines()]
    assert one == {
        "job": "job-1",
        "id": None,
        "submitted": "2026-12-03T09:59:00+00:00",
        "started": None,
        "completed": "2026-12-03T10:00:30+00:00",
        "status": "Failed",
        "wait_s": None,
        "run_s": None,
        "turnaround_s": 90.0,
    }
    assert (two["job"], two["status"], two["turnaround_s"]) == ("job-2", "Failed", None)


def test_a_restarted_observer_writes_its_jobs_again_and_dc_vitro_sends_each_job_once(tmp_path):
    """A new observer pod writes the jobs (and the job.failed events) of the Jobs still in the cluster again: a
    job whose Kubernetes uid was sent already is passed over, also after dc-vitro itself restarts."""

    def uid(number, name):
        record = json.loads(job(number))
        record["source"]["kubernetes_job_uid"] = name
        return json.dumps(record).encode() + b"\n"

    def failed(name):
        details = {"kubernetes_job_uid": name, "job_name": f"job-{name}"}
        return json.dumps({"event_type": "job.failed", "details": details}).encode() + b"\n"

    progress = started()
    first = polled(
        {"workload.jsonl": uid(1, "u-1") + uid(2, "u-2"), "observer-events.jsonl": failed("u-9")},
        progress,
    )
    main.save(tmp_path / "progress.json", progress)
    progress = main.load(tmp_path / "progress.json", None)  # dc-vitro restarts too
    again = {
        "workload.jsonl": uid(1, "u-1") + uid(2, "u-2") + uid(3, "u-3"),
        "observer-events.jsonl": failed("u-9"),
    }
    polled(again, progress, "adapter-2")  # the new pod is noticed
    second = polled(again, progress, "adapter-2")

    def sent(published):
        return [
            r.get("source", r.get("details", {})).get("kubernetes_job_uid") for _, r in published
        ]

    assert sent(first) == ["u-1", "u-2", None, "u-9"]  # None: the heartbeat
    assert sent(second) == ["u-3", None]
    assert [r["task"]["id"] for _, r in second if r.get("message_type") == "task"] == [3]
