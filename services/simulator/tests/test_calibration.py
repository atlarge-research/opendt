"""The CPU profile of a kind of job follows the jobs of that kind that finished in the last 10 minutes: with
at least 20 measurements, every 5 s, their total CPU time over their total run time; else the last one."""

import json
import logging
from datetime import timedelta

import pytest
from simulator.calibration import CpuCalibrator

from .test_cpu_profile import job
from .test_window import T0, service

UIDS = iter(range(10**6))


def measured(c, kind, finished, cpu_seconds, run_seconds):
    """A job's measurement, under a uid of its own."""
    c.measured(f"u-{next(UIDS)}", kind, finished, cpu_seconds, run_seconds)


def calibrator(jobs, cpu_seconds=27.0, run_seconds=30.0, profile=0.9822):
    """A calibrator with `jobs` measurements of image-batch, one finished every 10 s from T0 on."""
    c = CpuCalibrator({"image-batch": profile})
    for i in range(jobs):
        measured(c, "image-batch", T0 + timedelta(seconds=10 * i), cpu_seconds, run_seconds)
    return c


def test_the_total_cpu_time_over_the_total_run_time(caplog):
    c = calibrator(19)
    measured(c, "image-batch", T0 + timedelta(seconds=190), 30.0, 30.0)
    with caplog.at_level(logging.INFO):
        c.calibrate(T0 + timedelta(seconds=200))
    # the totals' ratio, not the mean of the jobs' ratios
    assert c.profiles == {"image-batch": pytest.approx((19 * 27 + 30) / 600)}
    assert "image-batch" in caplog.text and "0.9050" in caplog.text and "20 jobs" in caplog.text


def test_fewer_than_20_measurements_keep_the_last_profile(caplog):
    c = calibrator(19)
    with caplog.at_level(logging.INFO):
        c.calibrate(T0 + timedelta(seconds=200))
    assert c.profiles == {"image-batch": 0.9822} and not caplog.text


def test_only_the_jobs_that_finished_in_the_last_10_minutes():
    c = calibrator(25)  # the last one finished at 240 s
    c.calibrate(T0 + timedelta(seconds=250))
    assert c.profiles["image-batch"] == pytest.approx(0.9)
    for i in range(19):  # 19 others, 10 minutes later: the 25 are out of the window
        measured(c, "image-batch", T0 + timedelta(seconds=850 + i), 15.0, 30.0)
    c.calibrate(T0 + timedelta(seconds=900))
    assert c.profiles["image-batch"] == pytest.approx(0.9)
    measured(c, "image-batch", T0 + timedelta(seconds=901), 15.0, 30.0)
    c.calibrate(T0 + timedelta(seconds=905))
    assert c.profiles["image-batch"] == pytest.approx(0.5)


def test_the_same_value_is_no_new_profile(caplog):
    c = calibrator(20, cpu_seconds=29.466, profile=0.9822)
    with caplog.at_level(logging.INFO):
        c.calibrate(T0 + timedelta(seconds=200))
    assert c.profiles == {"image-batch": 0.9822} and not caplog.text


def test_every_5_seconds():
    c = calibrator(20)
    c.calibrate(T0 + timedelta(seconds=200))
    measured(c, "image-batch", T0 + timedelta(seconds=201), 0.0, 30.0)
    c.calibrate(T0 + timedelta(seconds=204))
    assert c.profiles["image-batch"] == pytest.approx(0.9)
    c.calibrate(T0 + timedelta(seconds=205))
    assert c.profiles["image-batch"] == pytest.approx(20 * 27 / 630)


def test_a_kind_without_a_profile_and_a_measurement_without_run_time_are_left_out():
    c = calibrator(19)
    for _ in range(20):
        measured(c, "other", T0, 10.0, 30.0)
    measured(c, "image-batch", T0 + timedelta(seconds=190), 5.0, 0.0)
    c.calibrate(T0 + timedelta(seconds=200))
    assert c.profiles == {"image-batch": 0.9822}


def test_a_new_profile_is_for_the_next_jobs_and_runs_no_opendc(tmp_path):
    s = service(tmp_path)
    s.cpu_profiles = {"image-batch": 0.9822}
    s.calibrator = CpuCalibrator(s.cpu_profiles)
    message = {"message_type": "task", "task": job(2), "source": {"job_name": "image-batch-a"}}
    s._process_workload_message(message)
    for i in range(20):
        measured(s.calibrator, "image-batch", T0 + timedelta(seconds=i), 15.0, 30.0)
    s.calibrator.calibrate(T0 + timedelta(seconds=30))
    s._process_workload_message({**message, "task": job(3)})
    before, after = s.task_accumulator.get_all_tasks()[1:]
    assert before.fragments[0].cpu_usage == pytest.approx(2357.28)  # as it was simulated
    assert after.fragments[0].cpu_usage == pytest.approx(1200.0)
    assert s.opendc_runner.runs == 0


def test_a_heartbeat_calibrates_without_a_window(tmp_path):
    s = service(tmp_path)
    s.cpu_profiles = {"image-batch": 0.9822}
    s.calibrator = CpuCalibrator(s.cpu_profiles)
    for i in range(20):
        measured(s.calibrator, "image-batch", T0 + timedelta(seconds=i), 15.0, 30.0)
    beat = (T0 + timedelta(seconds=30)).isoformat()
    s._process_workload_message({"message_type": "heartbeat", "timestamp": beat})
    assert s.cpu_profiles == {"image-batch": pytest.approx(0.5)}
    assert s.opendc_runner.runs == 0 and s.run_number == 0


def test_the_same_job_counts_once():
    c = calibrator(19)
    for _ in range(2):  # sent again by dc-vitro after a failure
        c.measured("u-twice", "image-batch", T0 + timedelta(seconds=190), 15.0, 30.0)
    c.calibrate(T0 + timedelta(seconds=200))
    assert c.profiles["image-batch"] == pytest.approx((19 * 27 + 15) / 600)


def finished(
    uid="u-1", status="Complete", cpu_seconds=15.0, run_seconds=30.0, name="image-batch-a"
):
    """A job of dc.workload as dc-vitro sends it, with its CPU measurement."""
    source = {"job_name": name, "kubernetes_job_uid": uid, "terminal_status": status}
    source |= {"completion_time": (T0 + timedelta(seconds=10)).isoformat()}
    source |= {"cpu_seconds": cpu_seconds, "run_seconds": run_seconds}
    return {"message_type": "task", "task": job(2), "source": source}


def test_the_jobs_of_dc_workload_feed_the_calibrator(tmp_path):
    s = service(tmp_path)
    s.cpu_profiles = {"image-batch": 0.9822}
    s.calibrator = CpuCalibrator(s.cpu_profiles)
    for i in range(19):
        s._process_workload_message(finished(f"u-{i}"))
    s._process_workload_message(finished("u-0"))  # the same job again
    s._process_workload_message(finished("u-failed", status="Failed"))
    s._process_workload_message({**finished("u-none"), "source": {"job_name": "image-batch-b"}})
    s._process_workload_message(finished("u-nan", cpu_seconds=None))
    s._process_workload_message(finished("u-other", name="other-a"))
    s.calibrator.calibrate(T0 + timedelta(seconds=20))
    assert s.cpu_profiles == {"image-batch": 0.9822}  # 19 jobs: not enough
    s._process_workload_message(finished("u-19"))
    s.calibrator.calibrate(T0 + timedelta(seconds=30))
    assert s.cpu_profiles == {"image-batch": pytest.approx(0.5)}


def lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_every_check_is_written_and_only_a_change_is_an_update(tmp_path):
    c = calibrator(19)
    c.folder = tmp_path
    c.calibrate(T0 + timedelta(seconds=200))
    state = json.loads((tmp_path / "cpu_calibration.json").read_text())
    assert state == {
        "checked": (T0 + timedelta(seconds=200)).isoformat(),
        "profiles": {"image-batch": {"profile": 0.9822, "measurements": 19}},
    }
    assert lines(tmp_path / "cpu_profile.jsonl") == []  # 19: no update

    measured(c, "image-batch", T0 + timedelta(seconds=201), 27.0, 30.0)
    c.calibrate(T0 + timedelta(seconds=205))
    [update] = lines(tmp_path / "cpu_profile.jsonl")
    assert update == {
        "time": (T0 + timedelta(seconds=205)).isoformat(),
        "kind": "image-batch",
        "from": 0.9822,
        "to": pytest.approx(0.9),
        "measurements": 20,
    }

    measured(c, "image-batch", T0 + timedelta(seconds=206), 27.0, 30.0)  # the same profile
    c.calibrate(T0 + timedelta(seconds=210))
    state = json.loads((tmp_path / "cpu_calibration.json").read_text())
    assert state["checked"] == (T0 + timedelta(seconds=210)).isoformat()  # checked again
    assert state["profiles"]["image-batch"] == {"profile": pytest.approx(0.9), "measurements": 21}
    assert len(lines(tmp_path / "cpu_profile.jsonl")) == 1  # but no new update


def test_each_completed_job_is_listed_once_with_its_measured_and_modeled_cpu(tmp_path):
    s = service(tmp_path)
    s.cpu_profiles = {"image-batch": 0.9822}
    s.calibrator = CpuCalibrator(s.cpu_profiles, tmp_path)
    one = finished("u-1")
    one["source"]["observer_task_id"] = 41  # the observer's number, not OpenDC's
    s._process_workload_message(one)
    s._process_workload_message(one)  # sent again
    s._process_workload_message(
        {**finished("u-2"), "source": {**finished("u-2")["source"], "cpu_seconds": None}}
    )
    s._process_workload_message(finished("u-3", status="Failed"))
    first, second = lines(tmp_path / "cpu_jobs.jsonl")
    assert first == {
        "uid": "u-1",
        "task_id": 2,  # OpenDC's task
        "observer_task_id": 41,
        "job": "image-batch-a",
        "kind": "image-batch",
        "completed": (T0 + timedelta(seconds=10)).isoformat(),
        "run_s": 30.0,
        "measured_cpu_s": 15.0,
        "profile": 0.9822,
        # the profile the job was simulated with, over the same run time as measured
        "modeled_cpu_s": pytest.approx(0.9822 * 30.0),
    }
    # no measurement: none on either side, never 0
    assert (
        second["uid"] == "u-2"
        and second["measured_cpu_s"] is None
        and second["modeled_cpu_s"] is None
    )
