"""The power the Dashboard plots: the twin's and the measured, or the twin's alone when none is measured."""

import pandas as pd
from api import power_query, twin
from odt_common import WorkloadContext


def run_and_workload(tmp_path, simulated_at):
    """A run with three simulated power samples from `simulated_at` on, and a workload measured on 2022-10-06."""
    run, workload = tmp_path / "run", tmp_path / "workload"
    (run / "simulator").mkdir(parents=True)
    workload.mkdir()
    times = pd.date_range(simulated_at, periods=3, freq="5min", tz="UTC")
    pd.DataFrame({"timestamp": times, "power_draw": [600.0, 650.0, 700.0]}).to_parquet(
        run / "simulator" / "agg_results.parquet"
    )
    start = pd.Timestamp("2022-10-06 22:00")
    pd.DataFrame({"submission_time": [start]}).to_parquet(workload / "tasks.parquet")
    pd.DataFrame({"timestamp": [0, 600_000], "power_draw": [500.0, 500.0]}).to_parquet(
        workload / "consumption.parquet"
    )
    return run, WorkloadContext(workload_dir=workload)


def test_where_power_is_measured_both_are_on_one_grid(tmp_path):
    run, workload = run_and_workload(tmp_path, "2022-10-06 22:00")
    data = power_query.query(run, workload, 300, None).data

    assert [(p.simulated_power, p.actual_power) for p in data] == [
        (600, 500),
        (650, 500),
        (700, 500),
    ]


def test_without_measured_power_the_twins_power_stands_alone(tmp_path):
    run, workload = run_and_workload(tmp_path, "2026-11-27 21:23")  # an in-vitro datacenter, today
    response = power_query.query(run, workload, 300, None)

    assert [(p.simulated_power, p.actual_power) for p in response.data] == [
        (600, None),
        (650, None),
        (700, None),
    ]
    points = pd.DataFrame([point.model_dump() for point in response.data])
    assert twin.accuracy(run, points).empty  # and there is nothing to compare it with


def test_from_a_start_after_the_measured_power_the_twins_power_stands_alone(tmp_path):
    """From a start past the measured trace (an in-vitro run, asked from a time of its own), nothing is
    measured there: the twin's power alone, not nothing."""
    from datetime import UTC, datetime

    run, workload = run_and_workload(tmp_path, "2026-11-27 21:23")
    start = datetime(2026, 11, 27, 21, 25, tzinfo=UTC)
    response = power_query.query(run, workload, 300, start)
    assert [(p.simulated_power, p.actual_power) for p in response.data] == [
        (650, None),
        (700, None),
    ]
