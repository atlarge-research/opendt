"""The CPU self-calibration on the Dashboard: the profile now, its checks and updates, and each completed job's
measured CPU time against the one modeled for it, as the simulator writes them (simulator/calibration.py)."""

import json
from datetime import datetime

import pytest
from api import main


def data(response):
    return json.loads(response.body) if hasattr(response, "body") else response


def write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


@pytest.fixture
def profiled(api):
    main.app.state.config.services.simulator.cpu_profiles = {"image-batch": 0.9822}
    yield
    main.app.state.config.services.simulator.cpu_profiles = {}


def test_before_any_check_the_configured_profile(profiled):
    [row] = data(main.get_cpu_calibration())["data"]
    assert row == {
        "kind": "image-batch",
        "profile": 0.9822,
        "measurements": 0,
        "checked": None,
        "update": "None yet",
        "updated": None,
    }


def test_the_latest_check_and_the_latest_update(profiled, run_dir):
    simulator = run_dir / "simulator"
    checked = {"image-batch": {"profile": 0.9810, "measurements": 23}}
    (simulator / "cpu_calibration.json").write_text(
        json.dumps({"checked": "2026-12-06T14:30:05+00:00", "profiles": checked})
    )
    write(
        simulator / "cpu_profile.jsonl",
        [
            {
                "time": "2026-12-06T14:20:00+00:00",
                "kind": "image-batch",
                "from": 0.9822,
                "to": 0.9802,
            },
            {
                "time": "2026-12-06T14:25:00+00:00",
                "kind": "image-batch",
                "from": 0.9802,
                "to": 0.9810,
            },
        ],
    )
    [row] = data(main.get_cpu_calibration())["data"]
    assert row == {
        "kind": "image-batch",
        "profile": 0.9810,
        "measurements": 23,
        "checked": "2026-12-06T14:30:05+00:00",  # checked after the update: no update of its own
        "update": "0.9802 → 0.9810 at 14:25:00",
        "updated": "2026-12-06T14:25:00+00:00",
    }


def test_no_cpu_profiles_no_cpu_calibration(api):
    assert data(main.get_cpu_calibration())["data"] == []
    assert data(main.get_cpu_jobs())["data"] == []


def test_the_profile_over_time_from_the_configured_one(profiled, run_dir):
    write(
        run_dir / "simulator" / "cpu_profile.jsonl",
        [
            {
                "time": "2026-12-06T14:20:00+00:00",
                "kind": "image-batch",
                "from": 0.9822,
                "to": 0.9802,
            },
            {
                "time": "2026-12-06T14:25:00+00:00",
                "kind": "image-batch",
                "from": 0.9802,
                "to": 0.9810,
            },
        ],
    )
    start, end = "2026-12-06T14:22:00+00:00", "2026-12-06T14:40:00+00:00"
    rows = data(main.get_cpu_profile(datetime.fromisoformat(start), datetime.fromisoformat(end)))[
        "data"
    ]
    # the profile at the start, each update in between, and the profile at the end
    assert [(r["timestamp"][11:19], r["profile"]) for r in rows] == [
        ("14:22:00", 0.9802),
        ("14:25:00", 0.9810),
        ("14:40:00", 0.9810),
    ]


def job(uid, measured, modeled, minute=0, task_id=1, observer=7):
    run = None if measured is None else 30.0
    return {
        "uid": uid,
        "task_id": task_id,
        "observer_task_id": observer,
        "job": f"image-batch-{uid}",
        "kind": "image-batch",
        "completed": f"2026-12-06T14:{minute:02d}:00+00:00",
        "run_s": run,
        "measured_cpu_s": measured,
        "profile": 0.9822,
        "modeled_cpu_s": modeled,
    }


def test_the_same_jobs_on_both_sides_and_no_measurement_is_not_zero(profiled, run_dir):
    rows = [
        job("a", 29.0, 29.466, minute=1, task_id=1, observer=41),
        job("b", None, None, minute=2, task_id=2, observer=42),  # no measurement
        job("c", 30.0, 29.466, minute=3, task_id=3, observer=43),
    ]
    write(
        run_dir / "simulator" / "cpu_jobs.jsonl", [*rows, rows[0]]
    )  # one listed again after a restart
    answer = data(main.get_cpu_jobs())
    assert answer["summary"] == {
        "matched": 2,
        "unmeasured": 1,
        "measured_cpu_s": pytest.approx(59.0),
        "modeled_cpu_s": pytest.approx(58.932),
        "difference_cpu_s": pytest.approx(-0.068),
        "difference_pct": pytest.approx(-0.068 / 59.0 * 100),
    }
    a, b, c = answer["data"]
    # OpenDC's task and the observer's, matched by the job's uid
    assert (a["uid"], a["task_id"], a["observer_task_id"]) == ("a", 1, 41)
    assert a["difference_cpu_s"] == pytest.approx(0.466)
    assert b["measured_cpu_s"] is None and b["difference_cpu_s"] is None


def test_the_jobs_of_the_range(profiled, run_dir):
    write(
        run_dir / "simulator" / "cpu_jobs.jsonl",
        [job("a", 29.0, 29.466, minute=1), job("c", 30.0, 29.466, minute=3)],
    )
    answer = data(
        main.get_cpu_jobs(
            datetime.fromisoformat("2026-12-06T14:02:00+00:00"),
            datetime.fromisoformat("2026-12-06T14:10:00+00:00"),
        )
    )
    assert [r["uid"] for r in answer["data"]] == ["c"] and answer["summary"]["matched"] == 1


def test_the_status_tells_the_dashboard_which_calibration_it_shows(api, profiled):
    status = data(main.get_status())
    assert (status["cpu_calibration"], status["calibration_card"]) == ("on", "CPU calibration")
    main.app.state.config.services.simulator.cpu_profiles = {}
    status = data(main.get_status())
    assert (status["cpu_calibration"], status["calibration_card"]) == ("off", "Accuracy")
