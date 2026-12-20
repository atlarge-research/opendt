"""The simulation-based decision maker: the estimates its scenarios get (run times, arrivals), which scenarios
a cluster state has, what OpenDC makes of them, and which one is recommended."""

import http.server
import json
import logging
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from odt_common.config import DecisionPolicy, SimulatorConfig
from odt_common.models import Topology
from odt_common.odc_runner import OpenDCRunner
from simulator.decision import (
    LEAST_REMAINING,
    DecisionMaker,
    Job,
    binned,
    forecast,
    horizon,
    needed,
    poisson_quantile,
    recommend,
    remaining,
    share,
    trend,
)
from simulator.main import outcome

from .test_window import service

REPO = Path(__file__).resolve().parents[3]
NOW = datetime(2026, 12, 2, 21, 0, tzinfo=UTC)
# the decision maker as it was first: a flat forecast of the last 2 minutes, at about the expected number of jobs,
# one worker more at most, no margin over the goal and no idle worker in reserve; the tests of what did not
# change since run on it, so their numbers stay the same
LEGACY = DecisionPolicy(
    plan_share=0.95,
    max_step_up=1,
    idle_reserve=0,
    forecast="flat",
    horizon="fixed",
    forecast_minutes=2,
    history_minutes=2,
    forecast_quantile=0.5,
)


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


def maker(tmp_path, run_time=60, opendc=True, workers=0, policy=LEGACY):
    """A decision maker at NOW, with three completed jobs of `run_time` seconds from long before; with the
    real OpenDC, a worker taking one 1-CPU job at a time, as on node9. With `workers` taking jobs, those
    left have kept up with the arriving jobs for 2 minutes already, so a down does not wait. By the LEGACY
    policy, unless another is given."""
    binary = REPO / "opendc/bin/OpenDCExperimentRunner/bin/OpenDCExperimentRunner"
    if not opendc:
        binary = tmp_path / "OpenDCExperimentRunner"
        binary.touch(mode=0o755)
    runner = OpenDCRunner(binary, cpu_allocation_ratio=0.8)
    made = DecisionMaker(
        runner, tmp_path, 30, {"image-batch": 0.9822}, now=lambda: NOW, policy=policy
    )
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
    # flat, about the expected number: 8 jobs in 2 minutes, 2 per bin of 30 s, arrive one every 15 s
    assert forecast([0.0] * 4, 30) == []
    assert forecast([2.0] * 4, 30) == [15, 30, 45, 60, 75, 90, 105, 120]
    assert forecast([0.25] * 4, 30) == [120]


def test_a_forecast_plans_for_a_burst():
    # 8 jobs expected: at the 80% quantile of a Poisson count, 10 are planned for, spread as expected
    assert poisson_quantile(8, 0.5) == 8 and poisson_quantile(8, 0.8) == 10
    assert poisson_quantile(0, 0.8) == 0 and poisson_quantile(3, 0.5) == 3
    assert len(forecast([2.0] * 4, 30, 0.8)) == 10
    # more jobs expected later: they arrive closer together there
    rising = forecast([1.0, 2.0, 3.0, 4.0], 30)
    assert len(rising) == 10 and rising[1] - rising[0] > rising[-1] - rising[-2]


def test_the_trend_of_the_arrivals():
    assert trend([4, 4, 4, 4], 3, 0.5, 0.3) == [4, 4, 4]  # steady: as many ahead
    rising = trend([0, 2, 4, 6, 8], 2, 0.5, 0.3)
    assert rising[0] > 6 and rising[1] > rising[0]  # rising: more, and more after that
    assert trend([8, 6, 4, 2, 0], 4, 0.5, 0.3)[-1] == 0  # falling: never below none
    # the jobs per bin of 30 s, the last bin up to now, oldest first
    times = [NOW - timedelta(seconds=s) for s in (5, 29, 31, 95, 200)]
    assert binned(times, NOW, timedelta(seconds=30), 4) == [
        1,
        0,
        1,
        2,
    ]  # 200 s ago: before the bins


def test_the_workers_the_arriving_jobs_keep_busy():
    # 15 jobs in the last 2 minutes, one every 8 s, each 28 s and 3 s between jobs on a worker: 3.875 workers
    assert needed({"image-batch": 15}, {"image-batch": 28}) == pytest.approx(15 / 120 * 31)
    assert needed({}, {}) == 0
    kinds = needed({"image-batch": 4, "video": 2}, {"image-batch": 27, "video": 57})
    assert kinds == pytest.approx(4 / 120 * 30 + 2 / 120 * 60)


def test_share_within_the_goal():
    assert (
        share([119.9, 120, 300, float("inf")]) == 0.25
    )  # under 120 s, not at it; never done: missed
    assert share([]) == 1


def scenario(action, workers, part, step=1, plan=0.95):
    return {
        "action": action,
        "step": 0 if action == "same" else step,
        "workers": workers,
        "share": part,
        "meets": part >= plan,
    }


def test_recommends_the_fewest_workers_that_meet_the_goal():
    three = [scenario("down", 2, 0.5), scenario("same", 3, 0.95), scenario("up", 4, 1.0)]
    best, reason = recommend(three, LEGACY)
    assert best["action"] == "same"
    assert reason == (
        "same has the fewest workers that meet the goal of 95% of the jobs within 120 s: "
        "down (2 workers) 50%, same (3 workers) 95%, up (4 workers) 100%"
    )
    assert recommend([scenario("down", 2, 1.0), *three[1:]], LEGACY)[0]["action"] == "down"
    assert recommend([], LEGACY) == (None, "no scenario")


def test_when_no_scenario_meets_the_goal_the_closest_one_is_taken():
    """An overloaded datacenter still scales up: the scenario that comes closest to the goal, of as close ones
    the fewest workers, never a down."""
    best, reason = recommend(
        [scenario("same", 1, 0.17), scenario("up", 2, 0.6), scenario("up", 3, 0.9, step=2)], LEGACY
    )
    assert (best["action"], best["step"]) == ("up", 2)
    assert reason == (
        "no scenario meets the goal of 95% of the jobs within 120 s, up+2 comes closest: "
        "same (1 worker) 17%, up (2 workers) 60%, up+2 (3 workers) 90%"
    )
    # as close: the fewest workers; a more workers that do not help are not opened
    tied = [scenario("same", 2, 0.5), scenario("up", 3, 0.5), scenario("up", 4, 0.5, step=2)]
    assert recommend(tied, LEGACY)[0]["action"] == "same"
    # a down is never the closest, even when it comes as close
    assert (
        recommend([scenario("down", 1, 0.5), scenario("same", 2, 0.5)], LEGACY)[0]["action"]
        == "same"
    )


def test_the_goal_is_planned_with_a_margin():
    policy = DecisionPolicy(idle_reserve=0)  # 95%, planned for 97%
    close = [scenario("same", 2, 0.96, plan=0.97), scenario("up", 3, 0.98, plan=0.97)]
    best, reason = recommend(close, policy)
    assert best["action"] == "up"
    assert reason.startswith(
        "up has the fewest workers that meet the goal of 95% of the jobs within 120 s, planned for 97%"
    )
    with pytest.raises(ValueError):
        DecisionPolicy(goal_share=0.95, plan_share=0.9)


def test_an_idle_worker_is_kept_in_reserve():
    """With the busy workers and the reserve as the floor: an up where the goal alone would keep the same, as
    far as there are workers to open."""
    policy = DecisionPolicy(plan_share=0.95)  # one idle worker in reserve
    met = [scenario("same", 2, 1.0), scenario("up", 3, 1.0), scenario("up", 4, 1.0, step=2)]
    best, reason = recommend(met, policy, floor=3)
    assert best["workers"] == 3 and reason.endswith("; up keeps 1 worker idle in reserve")
    assert recommend(met, policy, floor=2)[0]["action"] == "same"  # an idle worker already
    assert recommend(met[:1], policy, floor=3)[0]["action"] == "same"  # none to open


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


def test_no_down_unless_the_workers_left_keep_up_with_the_arrivals(tmp_path):
    """A worker without a job right now is not closed while the jobs arriving need it: those submitted in
    the last 2 minutes, each holding a worker for its run time and between_jobs_seconds, must fit the workers left."""
    names = ["cloud0", "cloud1", "cloud2", "cloud3"]
    busy = [job(n, 20, 10, f"cloud{n}") for n in range(3)]  # cloud3 has no job right now

    def evaluated(arrived, policy=LEGACY):
        """The record with `arrived` jobs submitted in the last 2 minutes, the three running ones included."""
        made = maker(tmp_path, run_time=28, opendc=False, workers=4, policy=policy)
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
    no_wait = LEGACY.model_copy(update={"down_after_seconds": 0})
    assert scenarios(evaluated(15, no_wait)) == [("same", 4), ("up", 5)]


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

    # without a worker to open, nothing meets the goal: the same comes closest, and the record says so
    made.decided = None
    record = made.observe(state(["cloud0"], [], waiting, [running]), topology("cloud0"), None)
    assert record["recommended"] == "same" and [s["action"] for s in record["scenarios"]] == [
        "same"
    ]
    assert record["reason"] == (
        "no scenario meets the goal of 95% of the jobs within 120 s, same comes closest: "
        "same (1 worker) 17%"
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
    """between_jobs_seconds pass on a worker from a job's end to the next one's start, once per job: the next job
    starts that much later, and no job takes longer itself, running or waiting."""
    made, hosts = maker(tmp_path), topology("cloud0")
    assert DecisionPolicy().between_jobs_seconds == 3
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


def test_the_time_between_two_jobs_is_the_policys(tmp_path):
    """between_jobs_seconds (3 by default) holds a worker longer than its job runs: in the simulated scenarios,
    in the workers the arriving jobs need, and so in whether a down may be."""
    hosts = topology("cloud0")
    jobs = [
        Job("running", "image-batch", -30, 20, 1, 512, "cloud0"),
        Job("first", "image-batch", -10, 60, 1, 512),
        Job("second", "image-batch", -5, 60, 1, 512),
    ]
    for between in (0, 3, 10):
        policy = LEGACY.model_copy(update={"between_jobs_seconds": between})
        made = maker(tmp_path / str(between), policy=policy)
        times = made.turnarounds("same", ["cloud0"], jobs, NOW, hosts, None)
        # the first waiting job starts `between` after the running one, the second `between` after the first
        assert times == pytest.approx(
            [30 + 20, 10 + 20 + between + 60, 5 + 20 + 2 * (between + 60)], abs=0.01
        )
        assert needed({"image-batch": 12}, {"image-batch": 28}, None, between) == pytest.approx(
            12 / 120 * (28 + between)
        )

    # 12 jobs in 2 minutes, 28 s each: with 3 s between jobs they keep 3.1 workers busy, so three would not
    # keep up and four stay; with none, 2.8, and the idle fourth can be closed
    names = ["cloud0", "cloud1", "cloud2", "cloud3"]
    busy = [job(n, 20, 10, f"cloud{n}") for n in range(3)]

    def actions(between):
        policy = LEGACY.model_copy(update={"between_jobs_seconds": between})
        folder = tmp_path / f"down{between}"
        folder.mkdir()
        made = maker(folder, run_time=28, opendc=False, workers=4, policy=policy)
        made.turnarounds = lambda *_: [1.0]
        for n in range(9):
            made.completed(f"image-batch-earlier{n}", NOW - timedelta(seconds=30 + 8 * n), 28)
        record = made.observe(state(names, ["cloud4"], running=busy), topology("cloud0"))
        return [s["action"] for s in record["scenarios"]], record["workers_needed"]

    assert actions(3) == (["same", "up"], 3.1)
    assert actions(0) == (["down", "same", "up"], 2.8)


def test_a_job_on_a_cordoned_worker_takes_no_worker(tmp_path):
    """A job that finishes on a cordoned worker is counted, but leaves the workers of the scenario free."""
    made = maker(tmp_path, opendc=False)
    made.runner.run_simulation = None  # not reached: nothing left to simulate
    leaving = job("a", 150, 30, "cloud9")  # submitted 150 s ago, still runs 30 s: 180 s in all
    record = made.observe(state(["cloud0"], running=[leaving]), topology("cloud0"), None)
    assert made.submitted == {}  # submitted before the last two minutes: no arrival, no forecast
    assert record["scenarios"] == [
        {
            "action": "same",
            "step": 0,
            "workers": 1,
            "jobs": 1,
            "within_goal": 0,
            "share": 0.0,
            "meets": False,
            "turnaround_p50_s": 180.0,
        }
    ]


def test_a_cluster_state_older_than_30_s_is_refused_with_a_warning(tmp_path, caplog):
    """A state 31 s old is not decided from, and the log says when it was, the time now (UTC) and the seconds
    between; a current state is decided from as before."""
    made = maker(tmp_path, opendc=False)
    made.turnarounds = lambda *_: [1.0]
    hosts = topology("cloud0")
    old = state(["cloud0"], seconds=-31)
    with caplog.at_level(logging.WARNING, logger="simulator.decision"):
        assert made.observe(old, hosts) is None
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    message = warning.getMessage()
    assert old["timestamp"] in message and NOW.isoformat() in message and "31 s" in message
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="simulator.decision"):
        assert made.observe(state(["cloud0"]), hosts)["recommended"] == "same"
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]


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
    # what came of each one sent, for the API: a refusal is recorded nowhere else
    applied = [json.loads(line) for line in (tmp_path / "applied.jsonl").read_text().splitlines()]
    assert [(a["action"], a["outcome"]) for a in applied] == [
        ("up", "applied"),
        ("down", "refused"),
        ("down", "failed"),
        ("down", "failed"),
    ]
    assert applied[0] | {"time": 0} == {
        "time": 0,
        "action": "up",
        "count": 1,
        "request_id": f"simulator-{NOW.isoformat()}",
        "outcome": "applied",
        "nodes": ["cloud1"],
        "detail": "uncordon cloud1",
        "dry_run": False,
    }
    assert applied[1]["detail"] == "cooling down for 42 s"
    assert applied[2]["detail"] == "kubectl failed"  # the API's own detail


def test_off_without_the_setting():
    assert SimulatorConfig().decide_seconds is None and SimulatorConfig().decide_url is None


def test_no_more_workers_at_once_than_the_scale_api_opens():
    with pytest.raises(ValueError):
        DecisionPolicy(max_step_up=17)


def test_up_scenarios_open_one_to_max_step_up_workers(tmp_path):
    """up, up+2, up+3, as far as there are workers to open and below max_workers; each in its own folder,
    the ones without a job opened first."""
    policy = LEGACY.model_copy(update={"max_step_up": 3})
    made = maker(tmp_path, opendc=False, policy=policy)
    seen = {}

    def turnarounds(action, workers, *_):
        seen[action] = workers
        return [1.0]

    made.turnarounds = turnarounds
    busy = [job(n, 30, 10, f"cloud{n}") for n in range(2)]
    leaving = job("leaving", 30, 10, "cloud3")  # still finishing on a cordoned worker

    def scenarios(taking, spare):
        seen.clear()
        made.decided = None
        record = made.observe(state(taking, spare, running=busy + [leaving]), topology("cloud0"))
        return [(s["action"], s["step"], s["workers"]) for s in record["scenarios"]]

    spare = ["cloud5", "cloud3", "cloud4"]
    assert scenarios(["cloud0", "cloud1"], spare) == [
        ("same", 0, 2),
        ("up", 1, 3),
        ("up", 2, 4),
        ("up", 3, 5),
    ]
    assert seen["up+2"] == ["cloud0", "cloud1", "cloud4", "cloud5"]  # cloud3 still has a job
    assert seen["up+3"][-1] == "cloud3"
    assert scenarios(["cloud0", "cloud1"], spare[:1]) == [("same", 0, 2), ("up", 1, 3)]
    five = ["cloud0", "cloud1", "cloud2", "cloud6", "cloud7"]
    assert scenarios(five, spare) == [("same", 0, 5), ("up", 1, 6)]  # 6 is the most


def test_the_reserve_opens_a_worker_and_holds_a_down(tmp_path):
    """Every worker busy and the goal met: one more is opened, to keep one idle. Two workers idle: one can be
    closed; one idle: it is the reserve, no down."""
    policy = LEGACY.model_copy(update={"idle_reserve": 1})
    made = maker(tmp_path, opendc=False, workers=3, policy=policy)
    made.turnarounds = lambda *_: [1.0]  # every scenario meets the goal
    names = ["cloud0", "cloud1", "cloud2"]

    def evaluated(running):
        made.decided, made.keeping_up = None, waited(3)
        return made.observe(state(names, ["cloud3"], running=running), topology("cloud0"))

    record = evaluated([job(n, 20, 10, f"cloud{n}") for n in range(3)])
    assert (record["recommended"], record["workers_floor"]) == ("up", 4)
    assert record["reason"].endswith("; up keeps 1 worker idle in reserve")
    one_idle = evaluated([job(n, 20, 10, f"cloud{n}") for n in range(2)])
    assert [s["action"] for s in one_idle["scenarios"]] == ["same", "up"]
    assert one_idle["recommended"] == "same"
    two_idle = evaluated([job(0, 20, 10, "cloud0")])
    assert [s["action"] for s in two_idle["scenarios"]] == ["down", "same", "up"]
    assert two_idle["recommended"] == "down"


def test_an_overloaded_datacenter_opens_as_many_as_help(tmp_path):
    """No scenario meets the goal: the up that comes closest is recommended, and sent as one decision of that
    many workers."""
    policy = LEGACY.model_copy(update={"max_step_up": 3})
    made = maker(tmp_path, opendc=False, policy=policy)
    within = {"same": 0.2, "up": 0.5, "up+2": 0.8, "up+3": 0.8}
    made.turnarounds = lambda action, *_: (
        [1.0] * int(10 * within[action]) + [500.0] * int(10 - 10 * within[action])
    )
    record = made.observe(state(["cloud0"], ["cloud1", "cloud2", "cloud3"]), topology("cloud0"))
    assert (record["recommended"], record["recommended_step"], record["recommended_workers"]) == (
        "up",
        2,
        3,
    )
    assert "up+2 comes closest" in record["reason"]


def test_when_every_scenario_meets_none_of_the_goal_the_fastest_to_clear_the_queue_is_taken(
    tmp_path,
):
    """Overloaded, every scenario has 0% within the goal: the one with the lowest median turnaround, which
    clears the queue fastest, not the fewest workers; of as fast ones the fewest workers, and never a down."""
    policy = LEGACY.model_copy(update={"max_step_up": 3})
    made = maker(tmp_path, opendc=False, policy=policy)
    median = {"same": 900.0, "up": 600.0, "up+2": 400.0, "up+3": 400.0}
    made.turnarounds = lambda action, *_: [median[action]] * 10
    record = made.observe(state(["cloud0"], ["cloud1", "cloud2", "cloud3"]), topology("cloud0"))
    assert [s["share"] for s in record["scenarios"]] == [0, 0, 0, 0]
    assert (record["recommended"], record["recommended_step"]) == ("up", 2)
    assert [s["turnaround_p50_s"] for s in record["scenarios"]] == [900, 600, 400, 400]
    down = {**scenario("down", 1, 0.0), "turnaround_p50_s": 100.0}
    same = {**scenario("same", 2, 0.0), "turnaround_p50_s": 500.0}
    assert recommend([down, same], LEGACY)[0]["action"] == "same"


def test_the_trend_forecasts_once_four_bins_are_seen(tmp_path):
    """The forecast is flat until 2 minutes of arrivals have been seen; then it follows their trend."""
    # the trend, 4 minutes ahead
    policy = DecisionPolicy(idle_reserve=0, forecast_quantile=0.5, horizon="fixed")
    made = maker(tmp_path, run_time=20, opendc=False, policy=policy)
    made.turnarounds = lambda *_: [1.0]

    def at(seconds, arrived):
        """The record `seconds` after NOW, jobs arriving faster and faster: `arrived` per 30 s so far."""
        made.now = lambda: NOW + timedelta(seconds=seconds)
        made.decided = None
        for bin_, count in enumerate(arrived):
            for n in range(count):
                made.submitted[f"image-batch-{bin_}x{n}"] = NOW + timedelta(
                    seconds=30 * bin_ + 1 + n
                )
        return made.observe(state(["cloud0", "cloud1"], seconds=seconds), topology("cloud0"))

    first = at(0, [])
    assert first["forecast"]["method"] == "flat" and first["jobs_forecast"] == 0
    rising = at(150, [1, 2, 3, 4, 5])  # five bins: 1, 2, 3, 4, then 5 jobs per 30 s
    assert rising["forecast"]["method"] == "trend"
    # flat, the 9 jobs of the last 2 minutes would give 18 in 4 minutes; the trend expects more
    assert rising["forecast"]["expected_jobs"]["image-batch"] > 18
    assert rising["jobs_forecast"] == poisson_quantile(
        rising["forecast"]["expected_jobs"]["image-batch"], 0.5
    )


def test_waiting_jobs_start_in_the_order_they_were_submitted(tmp_path):
    """One worker; a job that waits since 100 s and one that waits since 5 s, each 60 s: by submission, as
    Kubernetes starts pending pods, the older one runs first, and both miss 120 s."""
    hosts = topology("cloud0")
    jobs = [
        Job("late", "image-batch", -100, 60, 1, 512),
        Job("fresh", "image-batch", -5, 60, 1, 512),
    ]
    fifo = maker(tmp_path / "fifo").turnarounds("same", ["cloud0"], jobs, NOW, hosts, None)
    assert fifo == pytest.approx([100 + 60, 5 + 63 + 60], abs=0.01)
    assert share(fifo) == 0


def test_the_simulator_sends_how_many_workers_to_open(tmp_path, scale_api):
    url, got, answers = scale_api
    s = service(tmp_path)
    s.status_topic, s.simulated_topology, s.decide_url = "dc.status", topology("cloud0"), url
    s.decision = maker(tmp_path, opendc=False, policy=LEGACY.model_copy(update={"max_step_up": 3}))
    # only two more workers meet the goal: one decision of two workers
    s.decision.turnarounds = lambda action, *_: [1.0] if action in ("up+2", "up+3") else [500.0]
    answers.append([{"action": "uncordon", "node": f"cloud{n}", "refused": None} for n in (1, 2)])
    s._process_status_message(state(["cloud0"], ["cloud1", "cloud2", "cloud3"]))
    assert (got[0]["action"], got[0]["count"]) == ("up", 2)


def test_the_horizon_is_as_far_as_the_situation_needs():
    """Under a load the workers do not keep up with: until the waits pass the goal, a quarter and a bin more; with
    a queue they keep up with: until it drains; else the least; within the least and the most."""

    def ahead(load, workers, backlog):
        return horizon(load, workers, backlog, 120, 120, 600, 30)

    # live-1 at 134 s: 4 jobs waiting (33 s of a worker each) on 3 workers, a load of 4.12 workers
    seconds, why = ahead(4.12, 3, 4 * 33)
    assert seconds == pytest.approx(1.25 * (120 - 44) / (1.12 / 3) + 30)
    assert why == "load 4.12 on 3 workers: waits pass 120 s in 204 s"
    # 104 s: slower growth, the waits pass the goal in 450 s: almost the most
    assert ahead(3.58, 3, 3 * 33)[0] == pytest.approx(1.25 * (120 - 33) / (0.58 / 3) + 30)
    assert ahead(3.2, 3, 0)[0] == 600  # slower still: the most
    assert ahead(3.0, 3, 0)[0] == 600  # exactly at capacity: the waits never stop growing
    assert ahead(6.0, 3, 1000)[0] == 120  # the waits pass the goal now: the least shows it
    # a queue the workers keep up with: until it drains
    assert ahead(2.5, 3, 99) == (198, "load 2.50 on 3 workers: the queue drains in 198 s")
    assert ahead(1.0, 3, 0) == (120, "load 1.00 on 3 workers, no queue")
    assert ahead(1.0, 0, 0) == (600, "no worker takes jobs")


def test_a_load_that_cannot_last_is_seen_far_enough_ahead(tmp_path):
    """Jobs arrive faster than three workers finish them: the horizon grows past the least, and the record says
    how far and why."""
    policy = DecisionPolicy(forecast="flat", idle_reserve=0)  # a dynamic horizon, 2 to 10 minutes
    made = maker(tmp_path, run_time=30, opendc=False, policy=policy)
    made.turnarounds = lambda *_: [1.0]
    # 15 jobs in 2 minutes: three running, one waiting, eleven done
    made.submitted = {f"image-batch-d{n}": NOW - timedelta(seconds=8 * n + 38) for n in range(11)}
    names = ["cloud0", "cloud1", "cloud2"]
    running = [job(n, 20, 10, f"cloud{n}") for n in range(3)]
    record = made.observe(state(names, ["cloud3"], [job("w", 5)], running), topology("cloud0"))
    assert record["jobs_submitted_in_window"] == {"image-batch": 15}
    # 15 jobs in 2 minutes, 33 s each on a worker: a load of 4.12 workers
    assert record["forecast"]["load_workers"] == pytest.approx(15 / 120 * 33, abs=0.01)
    assert record["forecast"]["horizon_s"] > 120
    assert record["forecast"]["horizon_why"].startswith("load 4.12 on 3 workers: waits pass 120 s")
    # flat, about the expected number at the 80% quantile, over that horizon
    assert record["jobs_forecast"] >= 15 / 120 * record["forecast"]["horizon_s"]


def test_what_came_of_an_up_or_a_down():
    """Applied (in a dry run, only logged), refused by a rail, unchanged for want of a worker, failed."""
    record = {"time": NOW.isoformat()}
    sent = {"action": "up", "count": 2, "request_id": "simulator-1"}
    both = [
        {"action": "uncordon", "node": "cloud1", "dry_run": True},
        {"action": "uncordon", "node": "cloud2", "dry_run": True},
    ]
    made = outcome(record, sent, both)
    assert (made["outcome"], made["nodes"], made["count"]) == ("applied", ["cloud1", "cloud2"], 2)
    assert made["detail"] == "uncordon cloud1, uncordon cloud2" and made["dry_run"] is True
    last = [{"node": None, "reason": "at least one worker keeps taking jobs", "refused": None}]
    assert outcome(record, sent, last)["outcome"] == "unchanged"
    assert outcome(record, sent, last)["detail"] == "at least one worker keeps taking jobs"
    broken = [{"node": "cloud1", "action": "uncordon", "error": "connection refused"}]
    assert outcome(record, sent, broken)["outcome"] == "failed"
    gone = outcome(record, sent, None, "connection refused")
    assert (gone["outcome"], gone["detail"], gone["dry_run"]) == (
        "failed",
        "connection refused",
        None,
    )
    assert (
        outcome(record, sent, None, "timed out")["outcome"] == "unknown"
    )  # dc-vitro may still apply it


def test_the_whole_reason_is_sent(tmp_path, scale_api):
    """A reason longer than the scale API's old 300 characters goes whole, for the Decisions log."""
    url, got, answers = scale_api
    s = service(tmp_path)
    s.decision, s.decide_url = maker(tmp_path, opendc=False), url
    answers.append([{"action": "cordon", "node": "cloud1", "refused": None}])
    reason = "down has the fewest workers that meet the goal: " + "same (3 workers) 100%, " * 20
    s._apply({"time": NOW.isoformat(), "recommended": "down", "reason": reason})
    assert got[0]["reason"] == reason and len(reason) > 300


def test_a_failed_job_is_no_run_time_but_an_arrival(tmp_path):
    """A job that failed after 2 s says nothing of how long the kind runs: only the completed ones set the
    run times the scenarios use; the failed one still arrived."""
    s = service(tmp_path)
    s.decision = maker(tmp_path, opendc=False)
    task = {"id": 7, "submission_time": NOW, "duration": 2000, "cpu_count": 1}
    task |= {"cpu_capacity": 1000.0, "mem_capacity": 100}
    for status, name in (
        ("Failed", "image-batch-f"),
        ("Complete", "image-batch-c"),
        (None, "image-batch-n"),
    ):
        source = {"job_name": name} | ({"terminal_status": status} if status else {})
        s._process_workload_message({"message_type": "task", "task": task, "source": source})
    assert (
        list(s.decision.run_times["image-batch"]).count(2.0) == 2
    )  # the completed one and the unknown one
    assert {"image-batch-f", "image-batch-c", "image-batch-n"} <= set(s.decision.submitted)


def test_a_timed_out_decision_is_unknown_not_failed(tmp_path, monkeypatch):
    """The scale API waits for dc-vitro, which may still change the workers after the simulator stops
    waiting: a timeout is recorded as unknown, and the simulator waits longer than the API does."""
    s = service(tmp_path)
    s.decision, s.decide_url = maker(tmp_path, opendc=False), "http://api/api/scale"
    waits = []

    def urlopen(request, timeout):
        waits.append(timeout)
        raise TimeoutError("timed out")

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    s._apply({"time": NOW.isoformat(), "recommended": "up", "reason": "r"})
    applied = json.loads((tmp_path / "applied.jsonl").read_text())
    assert (applied["outcome"], applied["detail"]) == ("unknown", "timed out")
    assert waits[0] > 300  # the API's own wait for dc-vitro


def test_a_running_job_without_its_worker_yet_still_takes_one(tmp_path):
    """The observer may write an active job before its pod's node is known: it runs on some worker that
    takes jobs, not on a cordoned one, so every scenario has its load."""
    made = maker(tmp_path, opendc=False)
    seen = []

    def turnarounds(action, workers, jobs, *_):
        seen.append([j.worker for j in jobs if j.name == "image-batch-r"])
        return [1.0]

    made.turnarounds = turnarounds
    made.observe(
        state(["cloud0", "cloud1"], running=[job("r", 20, started=10)]), topology("cloud0")
    )
    assert seen and all(workers == [None] for workers in seen)


def test_a_scenario_without_its_task_export_fails_alone(tmp_path):
    """OpenDC ran but wrote no task.parquet: that scenario has no turnarounds (None), and the evaluation is
    recorded as OpenDC failing on a scenario, not lost."""
    made = maker(tmp_path, opendc=False)
    made.runner.run_simulation = lambda *_, **__: (True, tmp_path / "nothing")
    waiting = [job("w", 5)]
    assert made.turnarounds("same", ["cloud0"], [], NOW, topology("cloud0"), None) == []
    record = made.observe(state(["cloud0"], waiting=waiting), topology("cloud0"))
    assert record is not None and record["reason"] == "OpenDC failed on a scenario"


def test_on_workers_that_run_several_jobs_the_need_counts_their_slots(tmp_path):
    """Continuum's reference workers have 5 cores: at OpenDC's allocation ratio of 0.8, four 1-CPU jobs fit on
    one. Four jobs on 1 of 4 workers then need about 1.05 workers, not 4.2, and a down is offered."""
    made = maker(tmp_path, run_time=123, opendc=False, workers=4)
    made.turnarounds = lambda *_: [1.0]
    names = ["cloud0", "cloud1", "cloud2", "cloud3"]
    five = topology(*names)
    for host in five.clusters[0].hosts:
        host.cpu.coreCount = 5
    running = [job(n, 20, 10, "cloud0") for n in "abcd"]
    record = made.observe(state(names, running=running), five, None)
    assert record["workers_needed"] == pytest.approx(1.05)
    assert "down" in [s["action"] for s in record["scenarios"]]


def test_the_default_policy_evaluates_a_cluster_state(tmp_path):
    """DecisionPolicy() as it ships, with the real OpenDC: two busy workers, one job waiting, two ready cordoned
    workers. The scenarios are the same and up to max_step_up (3) more, of the two there are; the forecast is
    flat, as fewer than four bins are seen, at the 0.8 quantile over a dynamic horizon; the goal is planned for
    97%. Every scenario meets it, but with no worker idle the reserve opens one: up by 1."""
    policy = DecisionPolicy()
    made = maker(tmp_path, run_time=60, workers=2, policy=policy)
    names = ["cloud0", "cloud1"]
    running = [job("a", 21, 20, "cloud0"), job("b", 31, 30, "cloud1")]
    record = made.observe(
        state(names, ["cloud2", "cloud3"], [job("c", 10)], running), topology(*names), None
    )
    assert [(s["action"], s["step"], s["workers"]) for s in record["scenarios"]] == [
        ("same", 0, 2),
        ("up", 1, 3),
        ("up", 2, 4),
    ]
    assert all(s["jobs"] == 8 and s["meets"] for s in record["scenarios"])
    forecast = record["forecast"]
    assert (forecast["method"], forecast["quantile"], forecast["horizon_s"]) == ("flat", 0.8, 150)
    assert record["workers_floor"] == 3  # the two busy workers and one in reserve
    assert (record["recommended"], record["recommended_step"], record["recommended_workers"]) == (
        "up",
        1,
        3,
    )
    assert record["reason"] == (
        "same has the fewest workers that meet the goal of 95% of the jobs within 120 s, planned for 97%: "
        "same (2 workers) 100%, up (3 workers) 100%, up+2 (4 workers) 100%; up keeps 1 worker idle in reserve"
    )
