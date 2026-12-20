"""The reactive baseline (scripts/reactive_baseline.py): 5 jobs a worker, through the scale API."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from reactive_baseline import decide, needed  # noqa: E402


def observation(waiting, running, taking, cordoned=0, not_ready=0):
    workers = [
        {"name": f"t{n}", "ready": True, "schedulable": True, "jobs": 0} for n in range(taking)
    ]
    workers += [
        {"name": f"c{n}", "ready": True, "schedulable": False, "jobs": 0} for n in range(cordoned)
    ]
    workers += [
        {"name": f"n{n}", "ready": False, "schedulable": True, "jobs": 0} for n in range(not_ready)
    ]
    cluster = {"jobs_waiting": waiting, "jobs_running": running}
    return {"workers": workers, "cluster": cluster, "automation": {"enabled": True}}


def test_needed_is_ceil_of_jobs_over_5_between_1_and_the_workers():
    assert needed(0, 0, 6) == 1  # at least one
    assert needed(3, 2, 6) == 1
    assert needed(4, 2, 6) == 2  # ceil(6 / 5)
    assert needed(40, 6, 6) == 6  # at most the workers there are


def test_up_or_down_by_the_difference():
    up = decide(observation(10, 2, taking=1, cordoned=5))  # 12 jobs: 3 workers
    assert (up["action"], up["count"], up["decider"]) == ("up", 2, "reactive")
    down = decide(observation(0, 1, taking=4, cordoned=2))  # 1 job: 1 worker
    assert (down["action"], down["count"]) == ("down", 3)
    assert decide(observation(4, 1, taking=1, cordoned=5)) is None  # 5 jobs: 1 worker, as now
    # a worker that is not Ready is not counted as available
    assert decide(observation(30, 0, taking=2, cordoned=1, not_ready=3))["count"] == 1
    assert decide({"workers": [], "cluster": None}) is None  # no cluster state yet
