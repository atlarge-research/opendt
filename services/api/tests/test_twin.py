"""What the live twin has computed: its complete windows, the cluster over time, and its current state."""

import json

import pandas as pd
import pytest
from api import levers, twin
from conftest import JOBS, T0, write_window
from odt_common.odc_runner import COLUMNS


def test_windows(run_dir):
    assert [w.name for w in twin.windows(run_dir)] == ["run_1", "run_2"]


def test_restarted_window_numbers_do_not_set_the_clock_back(run_dir):
    write_window(run_dir, 21, 8, hosts=277, active=[15])

    assert [w.name for w in twin.windows(run_dir)] == ["run_1", "run_21", "run_2"]
    assert twin.status(run_dir)["twin_time"] == pd.Timestamp("2022-10-06T22:10:00Z")


def test_window_counts_after_its_metadata_is_complete(run_dir):
    metadata = run_dir / "simulator" / "opendc" / "run_3" / "metadata.json"
    metadata.write_text('{"simulated_time":')

    assert [w.name for w in twin.windows(run_dir)] == ["run_1", "run_2"]

    metadata.write_text(json.dumps({"simulated_time": "2022-10-06T22:15:00Z"}))
    assert [w.name for w in twin.windows(run_dir)] == ["run_1", "run_2", "run_3"]


def test_cluster_slices(run_dir):
    cluster = twin.cluster(run_dir)
    assert cluster["timestamp"].dt.strftime("%H:%M:%S").tolist() == [
        "22:02:30",
        "22:05:00",
        "22:07:30",
        "22:10:00",
    ]
    assert cluster["tasks_active"].tolist() == [10, 11, 22, 23]
    assert cluster["hosts_up"].tolist() == [277, 277, 2770, 2770]


def test_hosts_in_use(run_dir):
    assert twin.cluster(run_dir)["hosts_in_use"].tolist() == [1, 1, 1, 1]  # H01-2 only


def test_idle_power(run_dir):
    assert twin.cluster(run_dir)["idle_power_kw"].tolist() == pytest.approx([0.1] * 4)  # H01-1 only


def test_cluster_cpu(run_dir):
    cluster = twin.cluster(run_dir)
    last = cluster.iloc[-1]
    # the mean of all hosts, the median of the hosts running a job (most hosts are idle; over all, it is 0)
    assert last[["cpu_utilization", "cpu_utilization_busy_median"]].tolist() == pytest.approx(
        [0.4, 0.6]
    )
    # 3 + 12 of 2 x 16 cores
    assert last[["cpu_demand_cores", "cpu_capacity_cores"]].tolist() == [15, 32]


def test_totals(run_dir):
    # per sample: 1 kWh, 100 g CO2, and 2 hosts x 500 g embodied CO2; samples at 22:02:30, 22:05, 22:07:30, 22:10
    [hour] = twin.totals(run_dir, "hour").to_dict("records")
    assert hour["timestamp"] == pd.Timestamp("2022-10-06 22:00", tz="UTC")
    assert (hour["energy_kwh"], hour["co2_kg"], hour["embodied_co2_kg"]) == pytest.approx(
        (4, 0.4, 4)
    )
    minutes = twin.totals(run_dir, "minute")
    assert minutes["timestamp"].dt.strftime("%H:%M").tolist()[::3] == ["22:02", "22:05", "22:08"]
    assert minutes["energy_kwh"].tolist() == [1, 0, 0, 1, 0, 1, 0, 0, 1]


def test_scheduling(run_dir):
    scheduling = twin.scheduling(run_dir)
    assert scheduling["timestamp"].dt.strftime("%H:%M").tolist() == ["22:05", "22:10"]
    # the last job submitted so far ends at 23:00, then (with job 3) at 01:10
    assert scheduling["completion_h"].tolist() == pytest.approx([55 / 60, 3])
    # jobs started in each window's own slice: 1, 2, and 5 (0, 2, 1 min), then 3 (3 min)
    assert scheduling["queue_median_min"].tolist() == [1, 3]


def test_started_in_10_min(run_dir):
    write_window(run_dir, 3, 25, hosts=2770, active=[30])
    # by 22:25, jobs 1, 2, 5, 3 start within 3 minutes, job 4 after 12
    assert twin.scheduling(run_dir)["started_in_10_min_pct"].tolist() == [100, 100, 80]


def test_jobs_arriving_per_hour(run_dir):
    write_window(run_dir, 3, 70, hosts=2770, active=[30], jobs=[*JOBS, (6, 65, 65, 90)])
    assert twin.arrivals(run_dir)["jobs"].tolist() == [5, 1]  # submitted 22:00-22:08, then 23:05


def test_jobs_finished_before_a_scale_change_stay_counted(tmp_path):
    """A live run: by 23:00 the twin ran jobs 1, 2, and 5 on 277 hosts; at 23:02 the cluster scaled, and the window
    after it simulates only job 6. The jobs finished before stay finished, and arrived, in what the API answers."""
    run = tmp_path / "run"
    write_window(run, 1, 60, hosts=277, active=[0] * 28, jobs=JOBS[:3], completed=3)
    after = write_window(run, 2, 70, hosts=1, active=[0] * 28, jobs=[(6, 65, 65, 68)], completed=1)
    (after / "changed.json").write_text(
        json.dumps({"at": "2022-10-06T23:02:00+00:00", "before": "run_1"})
    )
    finished = twin.cluster(run).set_index("timestamp")["tasks_completed"]
    assert (finished[:"2022-10-06 23:00"] == 3).all() and (
        finished["2022-10-06 23:00:01":] == 4
    ).all()
    assert twin.arrivals(run)["jobs"].tolist() == [3, 1]  # 22:00-22:01, then 23:05
    assert twin.scheduling(run)["started_in_10_min_pct"].tolist() == [100, 100]
    assert twin.jobs(run).empty  # none of them waits or runs


def test_a_job_finished_before_a_scale_change_that_no_window_had_stays_done(tmp_path):
    """Job 7 came at 23:01, after the last window before the change (23:00), and the cluster finished it at 23:03;
    the change at 23:04 lists it as done with those times. It counts as finished and arrived, and does not wait
    or run again in the windows after the change."""
    run = tmp_path / "run"
    write_window(run, 1, 60, hosts=277, active=[0] * 28, jobs=JOBS[:3], completed=3)
    after = write_window(run, 2, 70, hosts=1, active=[0] * 28, jobs=[(6, 65, 65, 68)], completed=1)
    done = {
        "task_id": 7,
        "submit": "2022-10-06T23:01:00+00:00",
        "start": "2022-10-06T23:02:00+00:00",
    }
    done["finish"] = "2022-10-06T23:03:00+00:00"
    (after / "changed.json").write_text(
        json.dumps({"at": "2022-10-06T23:04:00+00:00", "before": "run_1", "done": [done]})
    )
    finished = twin.cluster(run).set_index("timestamp")["tasks_completed"]
    assert finished["2022-10-06 23:02:30"] == 4 and (finished["2022-10-06 23:05":] == 5).all()
    assert twin.arrivals(run)["jobs"].tolist() == [3, 2]  # 22:00-22:01, then 23:01 and 23:05
    assert twin.scheduling(run)["started_in_10_min_pct"].tolist() == [100, 100]
    assert twin.jobs(run).empty


def test_cpu_buckets(run_dir):
    last = twin.cluster(run_dir).iloc[-1]
    buckets = [f"cpu_{low}_{low + 20}" for low in range(0, 100, 20)]
    assert last[buckets].tolist() == [0, 1, 0, 1, 0]  # one host at 20%, one at 60%


def test_jobs_left(run_dir):
    jobs = twin.jobs(run_dir)
    assert jobs["task_id"].tolist() == [3, 1, 4, 2]  # job 5 is done
    assert jobs["state"].tolist() == ["running", "running", "waiting", "running"]
    assert jobs["time_left_h"].tolist() == pytest.approx([3, 50 / 60, 40 / 60, 20 / 60])
    assert jobs["finish"].iloc[0] == pd.Timestamp("2022-10-07 01:10", tz="UTC")


def test_events(run_dir):
    write_window(run_dir, 3, 15, hosts=2770, active=[30], zone_path=twin.CARBON_TRACES["RO"])
    events = twin.events(run_dir)
    assert events["time"].dt.strftime("%H:%M").tolist() == ["22:05", "22:10"]
    assert events["kind"].tolist() == ["servers", "carbon_zone"]
    # as a person reads them: how much, and the grid by its country
    assert events["text"].tolist() == [
        "Hosts: 277 SURF-SARA → 2,770 SURF-SARA (+900% hosts)",
        "CO₂ zone: Netherlands (NL) → Romania (RO), the workload runs on another grid",
    ]
    assert events["by"].tolist() == ["Manual", "Manual"]  # the operator's, from the control panel


def test_observed_workers_are_no_decision(run_dir):
    # in vitro, the hosts follow the workers dc-vitro observes; the scale decisions are the decisions
    write_window(run_dir, 3, 15, hosts=2770, active=[30], zone_path=twin.CARBON_TRACES["RO"])
    (run_dir / "vitro").mkdir()
    assert twin.events(run_dir)["kind"].tolist() == ["carbon_zone"]


def test_new_r_is_automatic(run_dir):
    write_window(run_dir, 3, 15, hosts=2770, active=[30], r=9.0)
    event = twin.events(run_dir).iloc[-1]
    assert (event["text"], event["by"]) == (
        "Power model r: 4.0 → 9.0, the self-calibrator's best fit to the measured power",
        "Automatic",  # the calibrator's
    )


def calibrated(run_dir, sweeps):
    """The calibrator's records: (run, twin time [min after T0], best r, its MAPE, published, MAPE per r)."""
    folder = run_dir / "calibrator"
    for n, _, _, _, _, mapes in sweeps:
        (folder / "opendc" / f"run_{n}").mkdir(parents=True)
        (folder / "opendc" / f"run_{n}" / "metadata.json").write_text(
            json.dumps({"run_number": n, "mape_values": mapes})
        )
    pd.DataFrame(
        {
            "timestamp": [
                pd.Timestamp(T0, unit="ms", tz="UTC") + pd.Timedelta(minutes=m)
                for _, m, *_ in sweeps
            ],
            "run_number": [n for n, *_ in sweeps],
            "best_value": [r for _, _, r, *_ in sweeps],
            "best_mape": [mape for *_, mape, _, _ in sweeps],
            "topology_changed": [changed for *_, changed, _ in sweeps],
        }
    ).to_parquet(folder / "agg_results.parquet")


def test_new_r_says_why(run_dir):
    write_window(run_dir, 3, 15, hosts=2770, active=[30], r=9.0)
    calibrated(
        run_dir,
        [
            # the sweep that published r = 9; then one after the window, not this decision
            (1, 12, 9.0, 3.1, True, {"4.00": 12.4, "9.00": 3.1}),
            (2, 20, 9.0, 2.0, False, {"4.00": 15.0, "9.00": 2.0}),
        ],
    )
    assert twin.events(run_dir)["text"].iloc[-1] == (
        "Power model r: 4.0 → 9.0, the self-calibrator's best fit to the measured power "
        "(power error 12.4% → 3.1%)"
    )


def test_new_r_off_the_grid(run_dir):
    # the r the twin started with is none of the sweep's values: its error is not known
    write_window(run_dir, 3, 15, hosts=2770, active=[30], r=9.0)
    calibrated(run_dir, [(1, 12, 9.0, 3.1, True, {"9.00": 3.1})])
    assert twin.events(run_dir)["text"].iloc[-1].endswith("(power error 3.1%)")


def test_scheduler(run_dir):
    write_window(run_dir, 3, 15, hosts=2770, active=[30], scheduler="ActiveServers")
    assert twin.status(run_dir)["scheduler"] == "ActiveServers"
    # without a scheduler, OpenDC runs Mem; then what the new one prefers
    assert (
        twin.events(run_dir)["text"].tolist()[-1]
        == "Scheduler: Mem → ActiveServers, busiest hosts first, packing jobs"
    )


def test_every_scheduler_is_described():
    assert set(twin.PLACEMENT) == set(levers.SCHEDULERS)


def test_every_zone_has_a_country():
    assert set(twin.ZONES) == set(twin.CARBON_TRACES)


def test_accuracy(run_dir):
    times = pd.to_datetime(["2022-10-06 22:00", "2022-10-06 22:30", "2022-10-06 23:00"], utc=True)
    power = pd.DataFrame(
        {"timestamp": times, "actual_power": 100.0, "simulated_power": [90.0, 110.0, 120.0]}
    )
    accuracy = twin.accuracy(run_dir, power)
    assert accuracy["timestamp"].dt.strftime("%H:%M").tolist() == ["22:00", "23:00"]
    assert accuracy["mape"].tolist() == pytest.approx([10, 20])
    # OpenDT minus measured, signed
    assert accuracy["error_kw"].tolist() == pytest.approx([0, 0.02])
    # the energy so far: 200 vs. 200, then 320 vs. 300
    assert accuracy["energy_error_pct"].tolist() == pytest.approx([0, 20 / 3])
    assert accuracy["r"].tolist() == [4, 4]  # the r of the last window so far
    assert twin.accuracy(run_dir, power, minutes=30)["mape"].tolist() == pytest.approx([10, 10, 20])


def test_status(run_dir):
    status = twin.status(run_dir)
    assert status["twin_time"] == pd.Timestamp("2022-10-06 22:10", tz="UTC")
    # window 2 runs 2,770 hosts
    assert (status["hosts"], status["calibration_factor"], status["carbon_zone"]) == (
        2770,
        4.0,
        "NL",
    )


def test_carbon_zone(tmp_path):
    write_window(tmp_path, 1, 5, hosts=277, active=[1], zone_path=twin.CARBON_TRACES["RO"])
    assert twin.status(tmp_path)["carbon_zone"] == "RO"


def test_a_topology_without_a_power_source_has_no_zone_and_takes_one():
    # as dc-vitro builds it from an in-vitro datacenter, where nothing tells the CO2 zone
    power = {
        "modelType": "mse",
        "power": 200,
        "idlePower": 100,
        "maxPower": 200,
        "calibrationFactor": 1,
    }
    host = {"name": "cloud0", "count": 1, "cpu": {"coreCount": 2, "coreSpeed": 2400}}
    host |= {"memory": {"memorySize": 7845}, "cpuPowerModel": power}
    topology = {"clusters": [{"name": "node9", "hosts": [host]}]}

    assert twin.setup(topology)["carbon_zone"] is None
    changed = levers.topology(None, topology, zone="RO")
    assert twin.setup(changed)["carbon_zone"] == "RO"


def test_no_measured_power_gives_no_accuracy(run_dir):
    assert twin.accuracy(run_dir, pd.DataFrame()).empty  # nothing to compare the twin's power with


def test_opendc_writes_the_columns_read():
    """The simulator's OpenDC writes only some columns: the host ones read here among them."""
    assert set(twin.HOST) <= set(COLUMNS["hostExportColumns"])
