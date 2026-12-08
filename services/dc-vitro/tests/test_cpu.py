"""A job's CPU time and run time, from the first and the last reading in its own container of the CPU counter and
the monotonic clock, go with the job's record onto dc.workload, by the job's uid."""

import pytest
from dc_vitro import cpu

S = 1_000_000_000  # ns


def reading(clock: float, counter: float, own: float = 0.0) -> str:
    """A line of the reader: the monotonic clock, the container's CPU counter, the reader's own CPU time [ns]."""
    return f"{round(clock * S)} {round(counter * S)} {round(own * S)}\n"


def test_cpu_and_run_time_from_the_first_and_the_last_reading():
    lines = [reading(100, 1.0), reading(115, 15.0), reading(130, 30.4)]
    assert cpu.measure(lines) == pytest.approx((29.4, 30.0))


def test_the_readers_own_cpu_time_is_taken_off():
    lines = [reading(100, 1.0, own=0.05), reading(130, 30.4, own=0.30)]
    assert cpu.measure(lines) == pytest.approx((29.15, 30.0))


@pytest.mark.parametrize(
    "lines",
    [
        [],
        [reading(100, 1.0)],  # one reading: no interval
        [reading(100, 1.0), reading(100, 2.0)],  # no run time
        [reading(100, 5.0), reading(130, 1.0)],  # a counter that went back: another container
        ["error: container not found\n", "\n"],
    ],
)
def test_no_measurement_without_a_valid_interval(lines):
    assert cpu.measure(lines) is None


def test_a_line_that_is_no_reading_is_passed_over():
    lines = ["Defaulted container\n", reading(100, 1.0), "half a li", reading(130, 30.4)]
    assert cpu.measure(lines) == pytest.approx((29.4, 30.0))


TASK = {"message_type": "task", "task": {"id": 3}, "source": {"kubernetes_job_uid": "u-1"}}


def test_the_measurement_goes_with_the_jobs_record_by_its_uid():
    meter = cpu.Meter()
    meter.measured["u-1"] = (29.4, 30.0)
    record = meter.attach(TASK)
    assert record["source"] == {
        "kubernetes_job_uid": "u-1",
        "cpu_seconds": 29.4,
        "run_seconds": 30.0,
    }
    assert TASK["source"] == {"kubernetes_job_uid": "u-1"}  # the record read stays as it was
    assert meter.attach(TASK) == record  # sent again after a failure: with the same measurement


def test_a_job_without_a_measurement_goes_as_it_is():
    meter = cpu.Meter()
    assert meter.attach(TASK) == TASK
    assert meter.attach({"message_type": "task", "task": {"id": 4}}) == {
        "message_type": "task",
        "task": {"id": 4},
    }


@pytest.mark.parametrize(
    "line, started",
    [
        (
            "image-batch-1a2b-x7k   Job   u-1   2026-12-06T10:00:01Z",
            ("image-batch-1a2b-x7k", "u-1"),
        ),
        ("image-batch-1a2b-x7k   Job   u-1   <none>", None),  # not running yet
        (
            "image-batch-adapter-7c9-x2k   ReplicaSet   r-1   2026-12-06T10:00:01Z",
            None,
        ),  # not a job
        ("cut", None),
    ],
)
def test_only_the_running_pods_of_jobs_are_followed(line, started):
    assert cpu.started(line) == started


def test_a_job_is_followed_once():
    followed = []
    meter = cpu.Meter()
    meter.follow = lambda pod, uid: followed.append((pod, uid))
    for _ in range(3):  # the watch prints each change of the pod
        meter.seen("image-batch-1a2b-x7k   Job   u-1   2026-12-06T10:00:01Z")
    meter.readers["u-1"].join()
    assert followed == [("image-batch-1a2b-x7k", "u-1")]
