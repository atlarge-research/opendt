"""The simulation-based decision maker: the estimates its scenarios get (run times, arrivals), which scenarios
a cluster state has, what OpenDC makes of them, and which one is recommended."""

import http.server
import json
import logging
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from odt_common.config import SimulatorConfig
from odt_common.models import Topology
from odt_common.odc_runner import OpenDCRunner
from simulator import decision
from simulator.decision import (
    BETWEEN_JOBS,
    LEAST_REMAINING,
    DecisionMaker,
    Job,
    forecast,
    needed,
    recommend,
    remaining,
    share,
)

from .test_window import service

REPO = Path(__file__).resolve().parents[3]
NOW = datetime(2026, 12, 2, 21, 0, tzinfo=UTC)


def waited(workers):
    """The wait before a down as served with `workers` taking jobs: those left have kept up since 2 minutes,
    the evaluation before was 30 s ago, with no fewer jobs."""
    return NOW - timedelta(minutes=2), NOW - timedelta(seconds=30), {"image-batch": 100}, workers


def host(name):
    """A worker of the in-vitro datacenter as the twin has it: 2 cores."""
    power = {"modelType": "mse", "power": 200, "idlePower": 100, "maxPower": 200}
    cpu = {"coreCount": 2, "coreSpeed": 2400}
    return {
        "name": name,
        "count": 1,
        "cpu": cpu,
        "memory": {"memorySize": 7_845_867},
        "cpuPowerModel": power,
    }


def topology(*names):
    return Topology(clusters=[{"name": "node9", "hosts": [host(name) for name in names]}])


def job(name, age, started=None, worker=None):
    """A job of a cluster state, submitted `age` seconds before it; running since `started` seconds."""
    time = started is not None and (NOW - timedelta(seconds=started)).isoformat()
    return {
        "job_name": f"image-batch-{name}",
        "creation_time": (NOW - timedelta(seconds=age)).isoformat(),
        "execution_start_time": time or None,
        "node_name": worker,
        "requested_cpu_count": 1.0,
        "requested_memory_mb": 512.0,
    }


def state(taking, spare=(), waiting=(), running=(), seconds=0):
    """A cluster state `seconds` after NOW: the workers that take jobs, the ready cordoned ones, the jobs."""
    workers = [{"node_name": name, "ready": True, "schedulable": True} for name in taking]
    workers += [{"node_name": name, "ready": True, "schedulable": False} for name in spare]
    jobs = {"queued": list(waiting), "active": list(running), "finished": []}
    time = (NOW + timedelta(seconds=seconds)).isoformat()
    return {"timestamp": time, "workers": workers, "jobs": jobs}


def maker(tmp_path, run_time=60, opendc=True, workers=0):
    """A decision maker at NOW, with three completed jobs of `run_time` seconds from long before; with the
    real OpenDC, a worker taking one 1-CPU job at a time, as on node9. With `workers` taking jobs, those
    left have kept up with the arriving jobs for 2 minutes already, so a down does not wait."""
    binary = REPO / "opendc/bin/OpenDCExperimentRunner/bin/OpenDCExperimentRunner"
    if not opendc:
        binary = tmp_path / "OpenDCExperimentRunner"
        binary.touch(mode=0o755)
    runner = OpenDCRunner(binary, cpu_allocation_ratio=0.8)
    made = DecisionMaker(runner, tmp_path, 30, {"image-batch": 0.9822}, now=lambda: NOW)
    for n in range(3):
        made.completed(f"image-batch-done{n}", NOW - timedelta(minutes=10), run_time)
    if workers:
        made.keeping_up = waited(workers)
    return made


def test_remaining_run_time():
    assert remaining(10, [20, 30, 40]) == 20  # the median of all three, 30, less its 10
    # past the median: of the jobs that ran at least as long, not done
    assert remaining(35, [20, 30, 40]) == 5
    assert remaining(45, [20, 30, 40]) == LEAST_REMAINING  # longer than any: still not done
    assert remaining(40, [20, 30, 40]) == LEAST_REMAINING


def test_forecast_at_the_rate_of_the_last_two_minutes():
    assert forecast(0) == []
    assert forecast(8) == [15, 30, 45, 60, 75, 90, 105, 120]  # 8 jobs in 2 minutes: one every 15 s
    assert forecast(1) == [120]


def test_the_workers_the_arriving_jobs_keep_busy():
    # 15 jobs in the last 2 minutes, one every 8 s, each 28 s and BETWEEN_JOBS on a worker: 3.875 workers
    assert needed({"image-batch": 15}, {"image-batch": 28}) == pytest.approx(15 / 120 * 31)
    assert needed({}, {}) == 0
    kinds = needed({"image-batch": 4, "video": 2}, {"image-batch": 27, "video": 57})
    assert kinds == pytest.approx(4 / 120 * 30 + 2 / 120 * 60)


def test_share_within_the_goal():
    assert (
        share([119.9, 120, 300, float("inf")]) == 0.25
    )  # under 120 s, not at it; never done: missed
    assert share([]) == 1


def test_recommends_the_fewest_workers_that_meet_the_goal():
    def scenario(action, workers, part):
        return {"action": action, "workers": workers, "share": part, "meets": part >= 0.95}

    three = [scenario("down", 2, 0.5), scenario("same", 3, 0.95), scenario("up", 4, 1.0)]
    action, reason = recommend(three)
    assert action == "same"
    assert reason == (
        "same has the fewest workers that meet the goal of 95% of the jobs within 120 s: "
        "down (2 workers) 50%, same (3 workers) 95%, up (4 workers) 100%"
    )
    assert recommend([scenario("down", 2, 1.0), *three[1:]])[0] == "down"
    action, reason = recommend([scenario("same", 1, 0.17), scenario("up", 2, 0.9)])
    assert action is None
    assert reason == (
        "no scenario meets the goal of 95% of the jobs within 120 s: "
        "same (1 worker) 17%, up (2 workers) 90%"
    )


def test_the_scenarios_of_a_cluster_state(tmp_path):
    """Which scenarios a state has: up below 6 workers with a ready cordoned one, down with an idle worker that
    takes jobs; all with the same jobs."""
    made = maker(tmp_path, opendc=False)
    seen = []

    def turnarounds(action, workers, jobs, *_):
        seen.append((action, workers, [job.name for job in jobs]))
        return [1.0]

    made.turnarounds = turnarounds
    busy = [job(n, 30, 10, f"cloud{n}") for n in range(3)]

    def scenarios(*args, **kwargs):
        seen.clear()
        made.decided, made.keeping_up = None, waited(len(args[0]))
        made.observe(state(*args, **kwargs), topology("cloud0"))
        return sorted((action, len(workers)) for action, workers, _ in seen)

    names = ["cloud0", "cloud1", "cloud2"]
    assert scenarios(names, ["cloud3"], running=busy) == [("same", 3), ("up", 4)]
    assert len({tuple(jobs) for *_, jobs in seen}) == 1  # the same jobs for every scenario
    # a worker without a job: the one a down closes
    assert scenarios(names, ["cloud3"], running=busy[:2]) == [("down", 2), ("same", 3), ("up", 4)]
    assert next(workers for action, workers, _ in seen if action == "down") == ["cloud0", "cloud1"]
    assert scenarios(names, running=busy[:2]) == [("down", 2), ("same", 3)]  # none to open
    # a waiting job already placed on the worker: not idle; and the last worker is never closed
    placed = job("placed", 2, worker="cloud2")
    assert scenarios(names, waiting=[placed], running=busy[:2]) == [("same", 3)]
    assert scenarios(["cloud0"]) == [("same", 1)]
    six = [f"cloud{n}" for n in range(6)]
    assert scenarios(six, ["cloud6"], running=busy) == [("down", 5), ("same", 6)]  # 6 is the most


def test_no_down_unless_the_workers_left_keep_up_with_the_arrivals(tmp_path, monkeypatch):
    """A worker without a job right now is not closed while the jobs arriving need it: those submitted in
    the last 2 minutes, each holding a worker for its run time and BETWEEN_JOBS, must fit the workers left."""
    names = ["cloud0", "cloud1", "cloud2", "cloud3"]
    busy = [job(n, 20, 10, f"cloud{n}") for n in range(3)]  # cloud3 has no job right now

    def evaluated(arrived):
        """The record with `arrived` jobs submitted in the last 2 minutes, the three running ones included."""
        made = maker(tmp_path, run_time=28, opendc=False, workers=4)
        made.turnarounds = lambda *_: [1.0]  # every scenario meets the goal
        for n in range(arrived - 3):
            made.completed(f"image-batch-earlier{n}", NOW - timedelta(seconds=30 + 8 * n), 28)
        return made.observe(state(names, ["cloud4"], running=busy), topology("cloud0"))

    def scenarios(record):
        return [(s["action"], s["workers"]) for s in record["scenarios"]]

    # a job every 8 s, 28 + 3 s each on a worker, keeps 3.88 workers busy: three would not keep up
    record = evaluated(15)
    assert scenarios(record) == [("same", 4), ("up", 5)]
    assert (record["recommended"], record["workers_needed"]) == ("same", 3.88)
    # 12 jobs in 2 minutes keep 3.1 busy: still more than three
    assert scenarios(evaluated(12)) == [("same", 4), ("up", 5)]
    # 11 jobs in 2 minutes keep 2.84 busy: three workers keep up, and the one without a job can be closed
    record = evaluated(11)
    assert scenarios(record) == [("down", 3), ("same", 4), ("up", 5)]
    assert (record["recommended"], record["workers_needed"]) == ("down", 2.84)
    # the wait before a down is a condition of its own: without one, the workers left still have to keep up
    monkeypatch.setattr(decision, "DOWN_AFTER", timedelta(0))
    assert scenarios(evaluated(15)) == [("same", 4), ("up", 5)]


def test_a_down_waits_until_the_workers_left_kept_up_for_two_minutes(tmp_path):
    """A down only once the workers left have kept up with the arriving jobs at every evaluation for 2
    minutes. The wait starts again when they do not keep up, when the load rises, after a missed evaluation
    and without a run time. Only a down waits."""
    made = maker(tmp_path, run_time=28, opendc=False)
    made.turnarounds = lambda *_: [1.0]  # every scenario meets the goal
    names, hosts = ["cloud0", "cloud1", "cloud2"], topology("cloud0")

    def at(seconds, arrived=0, **jobs):
        """What is recommended `seconds` after NOW, `arrived` jobs submitted in the last 2 minutes."""
        made.now = lambda: NOW + timedelta(seconds=seconds)
        recent = NOW + timedelta(seconds=seconds - 10)
        made.submitted = {f"image-batch-{n}": recent for n in range(arrived)}
        return made.observe(state(names, ["cloud3"], seconds=seconds, **jobs), hosts)["recommended"]

    # no job arrives: two of the three workers would keep up; the down comes 2 minutes on
    assert [at(seconds) for seconds in (0, 30, 60, 90, 120, 150)] == ["same"] * 4 + ["down"] * 2
    # the load rises, to one that two workers still keep up with: the wait starts again
    assert [at(seconds, 2) for seconds in (180, 210, 240, 270, 300)] == ["same"] * 4 + ["down"]
    assert at(330, 1) == "down"  # a lower load: no new wait
    # a load two workers do not keep up with: no down, nor in the 2 minutes after it
    assert at(360, 9) == "same"
    assert [at(seconds, 2) for seconds in (390, 420, 450, 480, 510)] == ["same"] * 4 + ["down"]
    # an evaluation was missed (none for more than two intervals): the wait starts again
    assert [at(seconds, 2) for seconds in (600, 630, 660, 690, 720)] == ["same"] * 4 + ["down"]
    # a kind of job without a run time: the load is not known, and the wait starts again
    other = {**job("x", 5), "job_name": "video-1"}
    assert at(750, 2, waiting=[other]) is None
    assert [at(seconds, 2) for seconds in (780, 810, 840, 870, 900)] == ["same"] * 4 + ["down"]
    # an up does not wait: the first evaluation that asks for one recommends it
    fresh = maker(tmp_path, run_time=28, opendc=False)
    fresh.turnarounds = lambda action, *_: [1.0] if action == "up" else [500.0]
    assert fresh.observe(state(names, ["cloud3"]), hosts)["recommended"] == "up"


def test_the_wait_for_a_down_starts_again_when_the_number_of_workers_changes(tmp_path):
    """After a down from 4 workers to 3, the next one, from 3 to 2, waits its own 2 minutes; so does a
    down after a worker was opened."""
    made = maker(tmp_path, run_time=28, opendc=False)
    made.turnarounds = lambda *_: [1.0]  # every scenario meets the goal

    def at(seconds, names):
        made.now = lambda: NOW + timedelta(seconds=seconds)
        return made.observe(state(names, seconds=seconds), topology("cloud0"))["recommended"]

    four = ["cloud0", "cloud1", "cloud2", "cloud3"]
    assert [at(seconds, four) for seconds in (0, 30, 60, 90, 120)] == ["same"] * 4 + ["down"]
    # the down is applied: three workers take jobs now
    assert [at(seconds, four[:3]) for seconds in (150, 180, 210, 240, 270)] == ["same"] * 4 + [
        "down"
    ]
    # a worker is opened again: four, and the wait starts again as well
    assert [at(seconds, four) for seconds in (300, 330, 360, 390, 420)] == ["same"] * 4 + ["down"]


def test_no_down_with_at_most_one_worker_taking_jobs(tmp_path):
    """The last worker that takes jobs is never closed: with one worker open, idle, and no job waiting, there
    is no down scenario, so none to recommend; nor with no worker open."""
    made = maker(tmp_path, opendc=False)
    made.runner.run_simulation = None  # not reached: no job to simulate
    record = made.observe(state(["cloud0"], ["cloud1", "cloud2"]), topology("cloud0"))
    assert (record["workers_taking_jobs"], record["jobs_waiting"], record["jobs_running"]) == (
        1,
        0,
        0,
    )
    assert [(s["action"], s["workers"]) for s in record["scenarios"]] == [("same", 1), ("up", 2)]
    assert record["recommended"] == "same"
    made.decided = None
    record = made.observe(state([], ["cloud1"]), topology("cloud0"))
    assert [(s["action"], s["workers"]) for s in record["scenarios"]] == [("same", 0), ("up", 1)]


def test_up_when_only_one_more_worker_meets_the_goal(tmp_path):
    """One worker with a job that still runs 40 s, two jobs waiting, three forecast (three were submitted in
    the last 2 minutes): with one worker one job of six is within 120 s, with two all six."""
    made = maker(tmp_path)
    running = job("a", 21, 20, "cloud0")
    waiting = [job("b", 30), job("c", 10)]
    record = made.observe(
        state(["cloud0"], ["cloud1"], waiting, [running]), topology("cloud0"), None
    )
    assert record["jobs_submitted_in_window"] == {"image-batch": 3}
    assert record["jobs_forecast"] == 3 and record["run_time_s"] == {"image-batch": 60}
    same, up = record["scenarios"]
    assert (same["action"], same["workers"], same["jobs"], same["within_goal"]) == ("same", 1, 6, 1)
    assert (up["action"], up["workers"], up["jobs"], up["within_goal"]) == ("up", 2, 6, 6)
    assert (same["share"], same["meets"], up["share"], up["meets"]) == (0.1667, False, 1.0, True)
    assert record["recommended"] == "up"
    assert record["reason"] == (
        "up has the fewest workers that meet the goal of 95% of the jobs within 120 s: "
        "same (1 worker) 17%, up (2 workers) 100%"
    )
    # what OpenDC ran: the profile's CPU, one job on a worker at a time
    assert json.loads((tmp_path / "recommendations.jsonl").read_text()) == record
    experiment = json.loads((tmp_path / "decision/up/input/experiment.json").read_text())
    assert {"type": "VCpu", "allocationRatio": 0.8} in experiment["allocationPolicies"][0][
        "filters"
    ]
    hosts = json.loads((tmp_path / "decision/up/input/topology.json").read_text())
    assert [h["name"] for h in hosts["clusters"][0]["hosts"]] == ["cloud0", "cloud1"]

    # without a worker to open, nothing meets the goal, and that is what the record says
    made.decided = None
    record = made.observe(state(["cloud0"], [], waiting, [running]), topology("cloud0"), None)
    assert record["recommended"] is None and [s["action"] for s in record["scenarios"]] == ["same"]
    assert record["reason"] == (
        "no scenario meets the goal of 95% of the jobs within 120 s: same (1 worker) 17%"
    )


def test_down_when_fewer_workers_still_meet_the_goal(tmp_path):
    """Three workers, two with a job, one idle: two workers still finish every job within 120 s."""
    made = maker(tmp_path, run_time=30, workers=3)
    running = [job("a", 11, 10, "cloud0"), job("b", 11, 10, "cloud1")]
    names = ["cloud0", "cloud1", "cloud2"]
    record = made.observe(state(names, running=running), topology(*names), None)
    assert [(s["action"], s["workers"], s["share"]) for s in record["scenarios"]] == [
        ("down", 2, 1.0),
        ("same", 3, 1.0),
    ]
    assert record["recommended"] == "down" and record["scenarios"][0]["jobs"] == 4


def test_a_worker_starts_its_next_job_a_few_seconds_after_the_last(tmp_path):
    """BETWEEN_JOBS pass on a worker from a job's end to the next one's start, once per job: the next job
    starts that much later, and no job takes longer itself, running or waiting."""
    made, hosts = maker(tmp_path), topology("cloud0")
    assert BETWEEN_JOBS == 3
    # one job submitted 30 s ago that runs 20 s more; two that wait: the first starts at 20 + 3 and is done
    # at 83, the second starts at 83 + 3 and is done at 146
    jobs = [
        Job("running", "image-batch", -30, 20, 1, 512, "cloud0"),
        Job("first", "image-batch", -10, 60, 1, 512),
        Job("second", "image-batch", -5, 60, 1, 512),
    ]
    times = made.turnarounds("same", ["cloud0"], jobs, NOW, hosts, None)
    assert times == pytest.approx([30 + 20, 10 + 83, 5 + 146], abs=0.01)
    # a job that finds the worker free starts at once: its run time is all it takes
    alone = [Job("alone", "image-batch", 0, 60, 1, 512)]
    assert made.turnarounds("same", ["cloud0"], alone, NOW, hosts, None) == pytest.approx([60])
    # with a second worker, free: the first waiting job starts there (within OpenDC's scheduling cycle of a
    # second), the second one on the first worker, after the running job as before
    running, first, second = made.turnarounds("up", ["cloud0", "cloud1"], jobs, NOW, hosts, None)
    assert (running, second) == pytest.approx((30 + 20, 5 + 20 + 3 + 60), abs=0.01)
    assert 10 + 60 <= first < 10 + 60 + 1


def test_a_job_on_a_cordoned_worker_takes_no_worker(tmp_path):
    """A job that finishes on a cordoned worker is counted, but leaves the workers of the scenario free."""
    made = maker(tmp_path, opendc=False)
    made.runner.run_simulation = None  # not reached: nothing left to simulate
    leaving = job("a", 150, 30, "cloud9")  # submitted 150 s ago, still runs 30 s: 180 s in all
    record = made.observe(state(["cloud0"], running=[leaving]), topology("cloud0"), None)
    assert made.submitted == {}  # submitted before the last two minutes: no arrival, no forecast
    assert record["scenarios"] == [
        {"action": "same", "workers": 1, "jobs": 1, "within_goal": 0, "share": 0.0, "meets": False}
    ]


def test_no_evaluation_that_would_mislead(tmp_path):
    made = maker(tmp_path, opendc=False)
    made.turnarounds = lambda *_: [1.0]
    hosts = topology("cloud0")
    assert made.observe(state(["cloud0"]), None) is None  # the twin has no topology yet
    assert made.observe(state(["cloud0"], seconds=-31), hosts) is None  # a state 31 s old
    assert made.observe({"timestamp": "yesterday"}, hosts) is None
    assert made.observe(state(["cloud0"]), hosts)["recommended"] == "same"
    assert made.observe(state(["cloud0"], seconds=29), hosts) is None  # the next one 30 s later
    made.now = lambda: NOW + timedelta(seconds=30)
    assert made.observe(state(["cloud0"], seconds=30), hosts)
    # a kind of job that has not completed once: no run time to give it
    made.decided = None
    other = {**job("x", 5), "job_name": "video-1"}
    record = made.observe(state(["cloud0"], waiting=[other], seconds=30), hosts)
    assert record["recommended"] is None and record["scenarios"] == []
    assert record["reason"] == "no completed video job yet to take a run time from"
    assert len((tmp_path / "recommendations.jsonl").read_text().splitlines()) == 3


def test_the_simulator_feeds_the_decision_maker(tmp_path):
    """Completed jobs give the run times, the cluster states are evaluated; without the setting, neither."""
    s = service(tmp_path)
    s.workload_topic, s.status_topic, s.simulated_topology = (
        "dc.workload",
        "dc.status",
        topology("cloud0"),
    )
    s.decision = maker(tmp_path, opendc=False)
    s.decision.turnarounds = lambda *_: [1.0]
    task = {"id": 2, "submission_time": NOW.isoformat(), "duration": 29_000}
    task |= {"cpu_count": 1, "cpu_capacity": 2400.0, "mem_capacity": 512}
    source = {"job_name": "image-batch-4ed0"}
    s._process_workload_message({"message_type": "task", "task": task, "source": source})
    assert list(s.decision.run_times["image-batch"]) == [60, 60, 60, 29]

    class Message:
        topic, value = "dc.status", state(["cloud0"])

    # a new run: the twin's topology is still on Kafka, and is read for the first cluster state
    class Changes:
        def poll(self, timeout_ms):
            update = type("Update", (), {"topic": "sim.topology", "value": s.topology.model_dump()})
            return {"sim.topology": [update]}

    s.topology, s.simulated_topology, s.changes = s.simulated_topology, None, Changes()
    s.topology_topic, s.sim_topology_topic = "dc.topology", "sim.topology"
    s.process_message(Message)
    assert s.simulated_topology == s.topology
    assert (tmp_path / "recommendations.jsonl").exists()
    s.decision = None
    s._process_workload_message({"message_type": "task", "task": {**task, "id": 3}})


@pytest.fixture
def scale_api():
    """A scale API on this machine: its address, the decisions it was sent, and what it answers in turn
    (the decisions made, or the HTTP status it fails with)."""
    got, answers = [], []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            answer = answers.pop(0)
            failed = isinstance(answer, int)
            body = json.dumps({"detail": "kubectl failed"} if failed else {"data": answer}).encode()
            self.send_response(answer if failed else 200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/api/scale", got, answers
    server.shutdown()


def test_the_simulator_sends_an_up_or_a_down_to_the_scale_api(tmp_path, scale_api, caplog):
    """With `decide_url`, a recommended up or down goes to the scale API as an automated decision of the
    simulator, which the in-vitro datacenter may refuse; a same is not sent, and an API that fails or is
    not there does not stop the simulator."""
    caplog.set_level(logging.INFO)
    url, got, answers = scale_api
    s = service(tmp_path)
    s.status_topic, s.simulated_topology, s.decide_url = "dc.status", topology("cloud0"), url
    s.decision = maker(tmp_path, opendc=False)

    def observe(taking, spare=()):
        s.decision.decided, s.decision.keeping_up = None, waited(len(taking))
        s._process_status_message(state(taking, spare))

    # only one more worker meets the goal: an up
    s.decision.turnarounds = lambda action, *_: [1.0] if action == "up" else [500.0]
    answers.append([{"action": "uncordon", "node": "cloud1", "refused": None}])
    observe(["cloud0"], ["cloud1"])
    reason = (
        "up has the fewest workers that meet the goal of 95% of the jobs within 120 s: "
        "same (1 worker) 0%, up (2 workers) 100%"
    )
    sent = {"action": "up", "decider": "simulator", "reason": reason}
    assert got == [sent | {"request_id": f"simulator-{NOW.isoformat()}"}]
    assert "Applied up: uncordon cloud1" in caplog.text
    # every scenario meets it: a same, which is no decision to send
    s.decision.turnarounds = lambda *_: [1.0]
    observe(["cloud0"], ["cloud1"])
    assert len(got) == 1
    # a down, which the in-vitro datacenter refuses for now
    answers.append([{"action": None, "node": None, "refused": "cooling down for 42 s"}])
    observe(["cloud0", "cloud1"])
    assert (
        got[1]["action"] == "down"
        and "The down was not applied: cooling down for 42 s" in caplog.text
    )
    # an API that fails, and one that is not there
    answers.append(502)
    observe(["cloud0", "cloud1"])
    s.decide_url = "http://127.0.0.1:1/api/scale"
    observe(["cloud0", "cloud1"])
    assert len(got) == 3 and caplog.text.count("The down was not applied") == 3


def test_off_without_the_setting():
    assert SimulatorConfig().decide_seconds is None and SimulatorConfig().decide_url is None
