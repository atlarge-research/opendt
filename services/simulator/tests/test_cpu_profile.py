"""A job of a kind with a CPU profile is simulated at the profile's cores for as long as it runs, not with
the CPU samples it came with; the workload message, and the jobs of other kinds, keep theirs."""

import copy

import pandas as pd
import pytest
from odt_common.odc_runner import OpenDCRunner

from .test_window import T0, service


def job(id):
    """A 1-CPU job of 29 s as the in-vitro datacenter sends it: nothing for 13 s, then a full core."""
    fragment = {"id": id, "cpu_count": 1}
    return {
        "id": id,
        "submission_time": T0.isoformat(),
        "duration": 29_000,
        "cpu_count": 1,
        "cpu_capacity": 2400.0,
        "mem_capacity": 512,
        "fragments": [
            {**fragment, "duration": 13_000, "cpu_usage": 0.0},
            {**fragment, "duration": 16_000, "cpu_usage": 2400.0},
        ],
    }


def test_cpu_profile_of_the_kind_of_job(tmp_path):
    s = service(tmp_path)
    s.cpu_profiles = {"image-batch": 0.9822}
    message = {"message_type": "task", "task": job(2), "source": {"job_name": "image-batch-4ed0"}}
    sent = copy.deepcopy(message)
    s._process_workload_message(message)
    # of another kind, and without a source (dc-mock's): as they came
    s._process_workload_message({**message, "task": job(3), "source": {"job_name": "other-1"}})
    s._process_workload_message({"message_type": "task", "task": job(4)})
    assert message == sent  # the message is as Kafka gave it
    tasks = s.task_accumulator.get_all_tasks()[1:]
    assert [len(task.fragments) for task in tasks] == [1, 2, 2]

    # what OpenDC gets: the whole 29 s at 0.9822 of the job's 2400 MHz core
    runner_bin = tmp_path / "OpenDCExperimentRunner"
    runner_bin.touch(mode=0o755)
    OpenDCRunner(runner_bin)._create_fragments_parquet(tasks, tmp_path / "fragments.parquet")
    fragments = pd.read_parquet(tmp_path / "fragments.parquet")
    profiled = fragments[fragments["id"] == 2]
    assert profiled["duration"].tolist() == [29_000]
    assert profiled["cpu_usage"].tolist() == [pytest.approx(2357.28)]
    assert fragments[fragments["id"] == 3]["cpu_usage"].tolist() == [0.0, 2400.0]


def test_no_profile_without_the_setting(tmp_path):
    s = service(tmp_path)
    s.cpu_profiles = {}
    message = {"message_type": "task", "task": job(2), "source": {"job_name": "image-batch-4ed0"}}
    s._process_workload_message(message)
    assert len(s.task_accumulator.get_all_tasks()[-1].fragments) == 2
