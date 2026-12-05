"""The adaptation goal, as the in-vitro datacenter's jobs met it, and the decision maker, as it decided."""

import json

import pandas as pd
import pytest
from api import decider, goal, main
from odt_common.config import DecisionPolicy


def data(response):
    return json.loads(response.body) if hasattr(response, "body") else response


def done(minute, second, turnaround, wait=1.0, status="Complete", name=None):
    """A line of vitro/tasks.jsonl: a job completed at 10:<minute>:<second> after `turnaround` s."""
    completed = pd.Timestamp(f"2026-12-03T10:{minute:02d}:{second:02d}Z")
    return {
        "job": name or f"image-batch-{minute}-{second}",
        "submitted": (completed - pd.Timedelta(seconds=turnaround)).isoformat(),
        "completed": completed.isoformat(),
        "status": status,
        "wait_s": wait,
        "run_s": turnaround - wait,
        "turnaround_s": turnaround,
    }


def write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


@pytest.fixture
def jobs(run_dir):
    """Ten jobs over three minutes: eight within 120 s, one over it, one failed; and one sent twice."""
    rows = [done(0, 10 * n, 30 + n) for n in range(5)]  # 10:00, all within
    rows += [done(1, 0, 300, wait=270), done(1, 30, 40, status="Failed")]  # 10:01: both miss
    rows += [done(3, 10 * n, 50) for n in range(3)]  # 10:03, all within; none at 10:02
    rows += [rows[0], "not json"]  # resent after a restart; a line still being written
    lines = "".join((json.dumps(r) if isinstance(r, dict) else r) + "\n" for r in rows)
    (run_dir / "vitro").mkdir()
    (run_dir / "vitro" / "tasks.jsonl").write_text(lines.rstrip("\n"))
    return run_dir


def test_a_job_meets_the_goal_when_it_completed_within_its_time(jobs):
    table = goal.jobs(jobs, 120)
    assert len(table) == 10  # the resent one once, the broken line skipped
    assert table["within_goal"].tolist() == [True] * 5 + [False, False] + [True] * 3
    assert table["timestamp"].is_monotonic_increasing


def test_the_goal_so_far_and_recently(jobs):
    now = pd.Timestamp("2026-12-03T10:05:00Z")
    summary = goal.summary(goal.jobs(jobs, 120), DecisionPolicy(), now, recent_minutes=3)
    assert summary | {"last_completed": None} == {
        "goal_seconds": 120,
        "goal_share": 0.95,
        "jobs": 10,
        "within_goal": 8,
        "missed": 2,
        "finished": 10,
        "failed": 1,
        "late_unfinished": 0,
        "unfinished": 0,
        "share": 0.8,
        "met": False,
        "recent_minutes": 3,
        "jobs_recent": 3,  # the three of 10:03
        "share_recent": 1.0,
        "met_recent": True,
        "turnaround_p50_s": 37.0,  # of 30-34, 40, 50, 50, 50, 300
        "turnaround_p95_s": 187.5,
        "turnaround_max_s": 300.0,
        "turnaround_p95_recent_s": 50.0,
        "wait_mean_s": 27.9,
        "last_completed": None,
    }
    assert summary["last_completed"] == "2026-12-03T10:03:20+00:00"


def test_the_goal_per_period_over_time(jobs):
    rows = goal.periods(goal.jobs(jobs, 120), DecisionPolicy(), minutes=1, recent_minutes=2)
    assert rows["timestamp"].dt.minute.tolist() == [0, 1, 2, 3]  # a minute without jobs too
    assert rows["jobs"].tolist() == [5, 2, 0, 3]
    assert rows["share"].tolist()[:2] == [1.0, 0.0] and pd.isna(rows["share"].iloc[2])
    # over the 2 minutes up to each period's end (by 10:02, the job of 10:00:00 is out), and so far
    assert rows["share_recent"].tolist() == [1.0, pytest.approx(4 / 6, abs=1e-4), 0.0, 1.0]
    sevenths = pytest.approx(5 / 7, abs=1e-4)
    assert rows["share_so_far"].tolist() == [1.0, sevenths, sevenths, 0.8]
    assert set(rows["goal_share"]) == {0.95}
    # from a time on: the shares still count the jobs before
    late = goal.periods(
        goal.jobs(jobs, 120), DecisionPolicy(), 1, 2, start=pd.Timestamp("2026-12-03T10:02:30Z")
    )
    assert late["timestamp"].dt.minute.tolist() == [2, 3] and late["share_so_far"].iloc[-1] == 0.8


def pending(run_dir, time, *jobs):
    """dc-vitro's vitro/unfinished.json at 10:<time>: the jobs not done, as (name, submitted at 10:<...>, state)."""
    found = [
        {"job": name, "submitted": f"2026-12-03T10:{at}Z", "state": state, "node": "cloud0"}
        for name, at, state in jobs
    ]
    (run_dir / "vitro" / "unfinished.json").write_text(
        json.dumps({"timestamp": f"2026-12-03T10:{time}+00:00", "jobs": found})
    )


def test_a_late_job_not_done_yet_missed_the_goal(jobs):
    """Waiting since 10:00:30 at 10:04:00, it is late: a miss at 10:04, with 210 s so far. One waiting since
    10:03:30 may still meet the goal; one already in the task file is counted there, once."""
    pending(
        jobs,
        "04:00",
        ("stuck", "00:30", "waiting"),
        ("fresh", "03:30", "running"),
        ("image-batch-3-20", "01:00", "running"),  # done by now: in tasks.jsonl
    )
    table = goal.jobs(jobs, 120)
    late = table[~table["finished"]]
    assert late[["job", "status", "turnaround_s", "wait_s"]].values.tolist() == [
        ["stuck", "Waiting", 210.0, 210.0]
    ]
    assert late["timestamp"].iloc[0] == pd.Timestamp("2026-12-03T10:04:00Z")
    now = pd.Timestamp("2026-12-03T10:05:00Z")
    summary = goal.summary(table, DecisionPolicy(), now, recent_minutes=3, unfinished_now=3)
    assert (summary["jobs"], summary["finished"], summary["late_unfinished"]) == (11, 10, 1)
    assert (summary["missed"], summary["share"], summary["unfinished"]) == (3, round(8 / 11, 4), 3)
    assert summary["jobs_recent"] == 4 and summary["share_recent"] == 0.75  # the late one is recent
    assert summary["last_completed"] == "2026-12-03T10:03:20+00:00"  # of the finished ones
    rows = goal.periods(table, DecisionPolicy(), minutes=1, recent_minutes=2)
    assert rows["jobs"].tolist() == [5, 2, 0, 3, 1]  # the late one in the minute it was seen


def test_goal_endpoints(api, jobs):
    answer = data(main.get_goal(minutes=1, recent=10, start=None, end=None))
    assert answer["summary"]["jobs"] == 10 and answer["summary"]["share"] == 0.8
    assert [row["jobs"] for row in answer["data"]] == [5, 2, 0, 3]
    each = data(main.get_goal_jobs(start=None, end=None, points=2))["data"]
    assert [row["turnaround_s"] for row in each] == [50, 50]  # the latest two
    assert each[0]["goal_seconds"] == 120 and each[0]["within_goal"] is True
    # a late job not done yet has its own column, for its own colour
    pending(jobs, "04:00", ("stuck", "00:30", "waiting"))
    late = data(main.get_goal_jobs(start=None, end=None, points=1))["data"][0]
    assert (late["job"], late["late_s"], late["turnaround_s"]) == ("stuck", 210.0, None)
    assert (
        data(main.get_goal(minutes=1, recent=10, start=None, end=None))["summary"]["unfinished"]
        == 1
    )
    (jobs / "vitro" / "unfinished.json").unlink()
    # the goal as the simulator's policy sets it
    main.app.state.config.services.simulator.decision = DecisionPolicy(goal_seconds=45)
    # 30 to 34 s within it; the failed job of 40 s misses it all the same
    assert (
        data(main.get_goal(minutes=5, recent=10, start=None, end=None))["summary"]["share"] == 0.5
    )


def test_no_goal_without_the_in_vitro_datacenter(api):
    answer = data(main.get_goal(minutes=1, recent=10, start=None, end=None))
    assert answer["data"] == [] and answer["summary"]["jobs"] == 0
    assert answer["summary"]["share"] is None and answer["summary"]["met"] is None
    assert data(main.get_goal_jobs(start=None, end=None, points=10))["data"] == []


def evaluation(second, recommended, shares, step=1, **more):
    """An evaluation as the decision maker records it, at 10:00:<second>: the share of each scenario."""
    scenarios = [
        {
            "action": name.split("+")[0],
            "step": int(name.split("+")[1]) if "+" in name else 1,
            "workers": workers,
            "jobs": 10,
            "within_goal": round(share * 10),
            "share": share,
            "meets": share >= 0.97,
        }
        for name, workers, share in shares
    ]
    best = next((s for s in scenarios if (s["action"], s["step"]) == (recommended, step)), None)
    return {
        "time": f"2026-12-03T10:00:{second:02d}+00:00",
        "workers_taking_jobs": 3,
        "jobs_waiting": 4,
        "jobs_running": 3,
        "jobs_submitted_in_window": {"image-batch": 8},
        "jobs_forecast": 6,
        "forecast": {
            "method": "trend",
            "expected_jobs": {"image-batch": 5.5},
            "horizon_s": 300,
            "horizon_why": "load 3.40 on 3 workers: waits pass 120 s in 200 s",
            "load_workers": 3.4,
            "quantile": 0.8,
        },
        "run_time_s": {"image-batch": 31.0},
        "workers_needed": 3.2,
        "workers_floor": 4,
        "kept_up_s": 0,
        "queue_order": "fifo",
        "scenarios": scenarios,
        "recommended": recommended,
        "recommended_step": step if recommended else None,
        "recommended_workers": best and best["workers"],
        "reason": f"{recommended} because",
    } | more


SAME = [("same", 3, 0.6), ("up", 4, 0.9), ("up+2", 5, 1.0)]


@pytest.fixture
def evaluations(run_dir):
    """Five evaluations: an up+2 applied, a same, a down refused, a down unchanged, an up never answered."""
    write(
        run_dir / "simulator" / "recommendations.jsonl",
        [
            evaluation(0, "up", SAME, step=2),
            evaluation(30, "same", [("down", 2, 1.0), ("same", 3, 1.0)]),
            evaluation(31, "down", [("down", 2, 1.0), ("same", 3, 1.0)]),
            evaluation(32, "down", [("down", 2, 1.0), ("same", 3, 1.0)]),
            evaluation(33, "up", SAME),
        ],
    )
    sent = {"action": "up", "count": 2, "dry_run": False}
    write(
        run_dir / "simulator" / "applied.jsonl",
        [
            sent
            | {"time": "2026-12-03T10:00:00+00:00", "outcome": "applied", "nodes": ["c1", "c2"]}
            | {"detail": "uncordon c1, uncordon c2"},
            {"time": "2026-12-03T10:00:31+00:00", "action": "down", "outcome": "refused"}
            | {"detail": "cooling down after a change until 10:01:00", "nodes": []},
            {"time": "2026-12-03T10:00:32+00:00", "action": "down", "outcome": "unchanged"}
            | {"detail": "at least one worker keeps taking jobs", "nodes": []},
        ],
    )
    return run_dir


def test_each_evaluation_with_what_came_of_it(evaluations):
    history = decider.history(evaluations, sends=True)
    assert history["decision"].tolist() == [
        "up+2: 3 → 5 workers",
        "same: 3 workers",
        "down: 3 → 2 workers",
        "down: 3 → 2 workers",
        "up: 3 → 4 workers",
    ]
    assert history["outcome"].tolist() == ["Applied", "Kept", "Refused", "Unchanged", "Sent"]
    assert history["outcome_detail"].iloc[2] == "cooling down after a change until 10:01:00"
    # each scenario's share, in a column of its own, for the plots
    first = history.iloc[0]
    assert (first["share_same"], first["share_up"], first["share_up_2"]) == (0.6, 0.9, 1.0)
    assert pd.isna(first["share_down"]) and pd.isna(first["share_up_3"])
    assert (first["horizon_s"], first["load_workers"], first["forecast_method"]) == (
        300,
        3.4,
        "trend",
    )
    # only the ups and downs, from a time on
    changes = decider.history(
        evaluations, True, start=pd.Timestamp("2026-12-03T10:00:31Z"), changes=True
    )
    assert changes["recommended"].tolist() == ["down", "down", "up"]
    # without a scale API, the decision maker only recommends
    assert decider.history(evaluations, sends=False)["outcome"].tolist()[-1] == "Recommended"


def test_an_older_run_shows_the_changes_dc_vitro_made_for_it(evaluations):
    (evaluations / "simulator" / "applied.jsonl").unlink()
    changes = [
        {"node": f"c{n}", "action": "uncordon", "decider": "simulator", "dry_run": True}
        | {"request_id": "simulator-2026-12-03T10:00:00+00:00"}
        for n in (1, 2)
    ]
    changes.append({"node": "c3", "decider": "operator", "request_id": None})  # not the simulator's
    write(evaluations / "vitro" / "decisions.jsonl", changes)
    history = decider.history(evaluations, sends=True)
    assert history["outcome"].iloc[0] == "Applied"
    assert history["outcome_detail"].iloc[0] == "c1, c2 (dry run, only logged)"
    assert history["outcome"].iloc[2] == "Sent"


def test_the_latest_evaluation_in_full(api, evaluations):
    main.app.state.config.services.simulator.decide_url = "http://api:8000/api/scale"
    latest = main.get_decision(at=None)
    summary, scenarios = latest["summary"], latest["data"]
    assert (summary["recommended"], summary["outcome"], summary["evaluations"]) == ("up", "Sent", 5)
    assert (
        summary["expected_jobs"] == "image-batch: 5.5"
        and summary["run_time"] == "image-batch: 31 s"
    )
    assert summary["arrived"] == "image-batch: 8"
    assert (summary["goal_share"], summary["plan_share"], summary["goal_seconds"]) == (
        0.95,
        0.97,
        120,
    )
    assert [
        (s["scenario"], s["workers"], s["share"], s["meets"], s["recommended"]) for s in scenarios
    ] == [
        ("same", 3, 0.6, "no", ""),
        ("up", 4, 0.9, "no", "★"),
        ("up+2", 5, 1.0, "yes", ""),
    ]
    # the one in force at a time: the up+2, and the workers it opened
    then = main.get_decision(at=pd.Timestamp("2026-12-03T10:00:10Z"))["summary"]
    assert (then["recommended"], then["outcome"], then["nodes"]) == ("up+2", "Applied", "c1, c2")


def test_decision_history_endpoint(api, evaluations):
    main.app.state.config.services.simulator.decide_url = "http://api:8000/api/scale"
    rows = data(
        main.get_decision_history(
            start=None, end=None, changes=False, collapse=False, points=1000, limit=None
        )
    )
    assert len(rows["data"]) == 5 and rows["data"][0]["timestamp"] == "2026-12-03T10:00:00.000Z"
    latest = data(
        main.get_decision_history(
            start=None, end=None, changes=True, collapse=False, points=1000, limit=2
        )
    )
    assert [r["outcome"] for r in latest["data"]] == ["Unchanged", "Sent"]
    thinned = data(
        main.get_decision_history(
            start=None, end=None, changes=False, collapse=False, points=2, limit=None
        )
    )
    assert [r["timestamp"][17:19] for r in thinned["data"]] == [
        "00",
        "31",
        "33",
    ]  # every other, to the latest


def test_no_decision_while_the_decision_maker_is_off(api):
    assert main.get_decision(at=None) == {"summary": {}, "data": []}
    rows = data(
        main.get_decision_history(
            start=None, end=None, changes=False, collapse=False, points=10, limit=None
        )
    )
    assert rows["data"] == []


def used(time, **workers):
    """A line of vitro/workers.jsonl at 10:<time>: each worker's state, with a job when busy or draining."""
    states = {
        name: {"state": state, "jobs": int(state in ("busy", "draining"))}
        for name, state in workers.items()
    }
    return {"timestamp": f"2026-12-03T10:{time}+00:00", "workers": states}


@pytest.fixture
def workers(run_dir):
    """Two workers taking jobs for 10 minutes: c0 busy from 10:02 to 10:08, c1 busy from 10:04 to 10:06; c2
    cordoned, then draining from 10:09 (cordoned with a job), up to the latest state, at 10:10."""
    write(
        run_dir / "vitro" / "workers.jsonl",
        [
            used("00:00", c0="idle", c1="idle", c2="cordoned"),
            used("02:00", c0="busy", c1="idle", c2="cordoned"),
            used("04:00", c0="busy", c1="busy", c2="cordoned"),
            used("04:00", c0="busy", c1="busy", c2="cordoned"),  # written again, after a restart
            used("06:00", c0="busy", c1="idle", c2="cordoned"),
            used("08:00", c0="idle", c1="idle", c2="cordoned"),
            used("09:00", c0="idle", c1="idle", c2="draining"),
        ],
    )
    write(run_dir / "vitro" / "observed.jsonl", [{"timestamp": "2026-12-03T10:10:00+00:00"}])
    return run_dir


def test_how_the_workers_are_used(workers):
    from api import usage

    spans = usage.spans(workers)
    summary = usage.summary(spans, recent_minutes=4)
    # now: two idle, one draining; busy 8 of the 20 worker-minutes taking jobs
    assert (summary["workers"], summary["taking"], summary["idle"], summary["draining"]) == (
        3,
        2,
        2,
        1,
    )
    assert (summary["usage_now"], summary["usage_so_far"]) == (0.0, 0.4)
    assert (summary["minutes_taking"], summary["minutes_busy"], summary["minutes_idle"]) == (
        20,
        8,
        12,
    )
    assert summary["usage_recent"] == 0.25  # 10:06 to 10:10: c0 busy 2 of 8 minutes
    rows = usage.periods(spans, minutes=2)
    assert rows["busy"].tolist() == [0, 1, 2, 1, 0]
    assert rows["usage"].tolist() == [0, 0.5, 1, 0.5, 0]
    assert rows["draining"].tolist() == [0, 0, 0, 0, 0.5]  # draining half of the last 2 minutes
    each = usage.workers(spans).set_index("worker")
    assert each.loc["c0", ["state", "minutes_busy", "minutes_idle", "usage"]].tolist() == [
        "idle",
        6,
        4,
        0.6,
    ]
    assert each.loc["c2", "state"] == "draining" and pd.isna(each.loc["c2", "usage"])
    assert each.loc["c2", "since"] == pd.Timestamp("2026-12-03T10:09:00Z")


def test_usage_endpoints(api, workers):
    answer = data(main.get_usage(minutes=5, recent=10, start=None, end=None))
    assert answer["summary"]["usage_so_far"] == 0.4
    assert [row["busy"] for row in answer["data"]] == [0.8, 0.8]
    each = data(main.get_usage_workers())["data"]
    assert [w["worker"] for w in each] == ["c0", "c1", "c2"]


def test_no_usage_without_the_in_vitro_datacenter(api):
    answer = data(main.get_usage(minutes=1, recent=10, start=None, end=None))
    assert answer["data"] == [] and answer["summary"]["usage_so_far"] is None
    assert data(main.get_usage_workers())["data"] == []


def test_a_repeated_decision_is_one_row(evaluations, run_dir):
    """A down refused every 30 s is one row with how many times and until when; a run ends where the decision or
    its outcome changes."""
    downs = [evaluation(s, "down", [("down", 2, 1.0), ("same", 3, 1.0)]) for s in range(34, 40)]
    lines = (run_dir / "simulator" / "recommendations.jsonl").read_text()
    write(run_dir / "simulator" / "recommendations.jsonl", [])
    (run_dir / "simulator" / "recommendations.jsonl").write_text(
        lines + "".join(json.dumps(d) + "\n" for d in downs)
    )
    refused = {"action": "down", "outcome": "refused", "detail": "cooling down", "nodes": []}
    write(
        run_dir / "simulator" / "applied.jsonl",
        [refused | {"time": d["time"]} for d in downs]
        + [{"time": "2026-12-03T10:00:31+00:00"} | refused],
    )
    rows = decider.history(run_dir, sends=True, changes=True, collapse=True)
    assert [(r.decision, r.outcome, r.repeats) for r in rows.itertuples()] == [
        ("up+2: 3 → 5 workers", "Sent", 1),
        ("down: 3 → 2 workers", "Refused", 1),  # 10:00:31
        ("down: 3 → 2 workers", "Sent", 1),  # 10:00:32: not answered
        ("up: 3 → 4 workers", "Sent", 1),
        ("down: 3 → 2 workers", "Refused", 6),  # 10:00:34 to 10:00:39
    ]
    last = rows.iloc[-1]
    assert (last["timestamp"].second, last["until"].second) == (34, 39)


def test_collapsed_history_endpoint(api, evaluations):
    main.app.state.config.services.simulator.decide_url = "http://api:8000/api/scale"
    rows = data(
        main.get_decision_history(
            start=None, end=None, changes=True, collapse=True, points=1000, limit=None
        )
    )
    assert [r["repeats"] for r in rows["data"]] == [1, 1, 1, 1]
    assert rows["data"][0]["until"] == rows["data"][0]["timestamp"]
