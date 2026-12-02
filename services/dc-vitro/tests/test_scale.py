"""Scale decisions: poll the cluster, pick a worker, cordon or uncordon it (or only log it, in a dry run)."""

import json
from datetime import UTC, datetime
from subprocess import CalledProcessError

import pytest
from dc_vitro import scale
from dc_vitro.scale import Worker
from odt_common.config import DcVitroConfig


def node(name, ready=True, cordoned=False, control_plane=False):
    labels = {"node-role.kubernetes.io/control-plane": ""} if control_plane else {}
    return {
        "metadata": {"name": name, "labels": labels},
        "spec": {"unschedulable": True} if cordoned else {},
        "status": {"conditions": [{"type": "Ready", "status": "True" if ready else "False"}]},
    }


def pod(on, owner="Job"):
    return {"metadata": {"ownerReferences": [{"kind": owner}]}, "spec": {"nodeName": on}}


def cluster(nodes, pods):
    return {"items": nodes}, {"items": pods}


def test_workers_count_jobs_not_the_control_plane_nor_daemonsets():
    nodes, pods = cluster(
        [node("cloud1", cordoned=True), node("cloud0"), node("ctl", control_plane=True)],
        [pod("cloud0"), pod("cloud0"), pod("cloud1", owner="DaemonSet"), pod("ctl")],
    )
    assert scale.workers(nodes, pods) == [
        Worker("cloud0", ready=True, schedulable=True, jobs=2),
        Worker("cloud1", ready=True, schedulable=False, jobs=0),
    ]


def w(name, jobs=0, schedulable=True, ready=True):
    return Worker(name, ready, schedulable, jobs)


@pytest.mark.parametrize(
    "found, picked, reason",
    [
        # an idle worker first, by name
        ([w("a", 3), w("c", 0), w("b", 0)], "b", "idle"),
        # none idle: the fewest jobs
        ([w("a", 3), w("b", 1), w("c", 2)], "b", "fewest jobs (1), none idle; they run to the end"),
        # a cordoned or not ready worker is not counted
        ([w("a", 0, schedulable=False), w("b", 0, ready=False), w("c", 2), w("d", 4)], "c", None),
        # never the last one taking jobs
        ([w("a", 0), w("b", 0, schedulable=False)], None, "at least one worker keeps taking jobs"),
    ],
)
def test_scale_down(found, picked, reason):
    worker, why = scale.pick(found, "down")
    assert (worker and worker.name) == picked
    assert reason is None or why == reason


@pytest.mark.parametrize(
    "found, picked, reason",
    [
        # a cordoned worker done with its jobs first
        ([w("a", 0), w("b", 2, False), w("c", 0, False)], "c", "idle"),
        # none done: any cordoned one
        ([w("a", 0), w("b", 2, False)], "b", "none idle, still finishing 2 jobs"),
        # one that is not ready adds nothing
        ([w("a", 0), w("b", 0, False, ready=False)], None, "no worker that is ready is cordoned"),
        ([w("a", 0)], None, "no worker that is ready is cordoned"),
    ],
)
def test_scale_up(found, picked, reason):
    worker, why = scale.pick(found, "up")
    assert (worker and worker.name, why) == (picked, reason)


class Kubectl:
    """kubectl on a fake cluster that cordons and uncordons: what it was asked, and its nodes and pods. `fail`:
    the commands that fail (e.g. "cordon", "get"); `ignore`: a change that runs but does not hold."""

    def __init__(self, nodes, pods, fail=(), ignore=False):
        self.nodes = {n["metadata"]["name"]: n for n in nodes}
        self.pods, self.fail, self.ignore, self.calls = pods, fail, ignore, []

    def __call__(self, arguments):
        self.calls.append(arguments)
        command = arguments[-1].split() if arguments[0] == "ssh" else arguments
        verb = command[1]
        if verb in self.fail:
            raise CalledProcessError(1, arguments, stderr=b"Error from server (Forbidden)")
        if command[1:3] == ["get", "nodes"]:
            return json.dumps({"items": list(self.nodes.values())}).encode()
        if command[1:3] == ["get", "node"]:
            return json.dumps(self.nodes[command[3]]).encode()
        if command[1:3] == ["get", "pods"]:
            return json.dumps(self.pods).encode()
        name = command[2]
        if not self.ignore:
            self.nodes[name]["spec"] = {"unschedulable": True} if verb == "cordon" else {}
        return f"node/{name} {verb}ed\n".encode()

    def changes(self):
        """The cordons and uncordons it ran."""
        return [" ".join(c[1:3]) for c in self.calls if c[1] in scale.DIRECTIONS.values()]


NOW = datetime(2026, 11, 29, 20, tzinfo=UTC)
LIVE = DcVitroConfig(dry_run=False)


def fake(*nodes, **more):
    """cloud0 with a job, cloud1 idle, and `nodes`."""
    return Kubectl([node("cloud0"), node("cloud1"), *nodes], {"items": [pod("cloud0")]}, **more)


def test_a_dry_run_only_logs():
    kubectl = fake()
    decided = scale.decide(DcVitroConfig(), "down", None, kubectl, lambda: NOW)
    assert (decided["action"], decided["node"], decided["reason"]) == ("cordon", "cloud1", "idle")
    assert (decided["dry_run"], decided["executed"], decided["confirmed"]) == (True, False, None)
    assert decided["time"] == NOW.isoformat() and decided["error"] is None
    assert kubectl.changes() == []  # it polled, it did not cordon


def test_live_cordons_through_ssh_and_confirms():
    kubectl = fake()
    config = DcVitroConfig(ssh=["ssh", "host"], dry_run=False, jobs_selector="app=batch")
    decided = scale.decide(config, "down", None, kubectl)
    _, pods, cordon, read = kubectl.calls
    assert pods[-1] == (
        "kubectl get pods -n fns-demo -l app=batch "
        "--field-selector 'status.phase!=Succeeded,status.phase!=Failed' -o json"
    )
    assert cordon == ["ssh", "host", "kubectl cordon cloud1"]
    assert read == ["ssh", "host", "kubectl get node cloud1 -o json"]  # read again
    assert (decided["executed"], decided["confirmed"]) == (True, True)


def test_a_change_that_does_not_hold_is_not_confirmed():
    decided = scale.decide(LIVE, "down", None, fake(ignore=True))
    assert (decided["executed"], decided["confirmed"], decided["error"]) == (True, False, None)


def test_a_failed_change_is_a_decision_with_its_error():
    decided = scale.decide(LIVE, "down", None, fake(fail=("cordon",)))
    assert (decided["node"], decided["executed"], decided["confirmed"]) == ("cloud1", False, False)
    assert decided["error"] == "Error from server (Forbidden)"


def test_a_cluster_that_cannot_be_read_is_a_decision_with_its_error():
    decided = scale.decide(LIVE, "down", "cloud1", fake(fail=("get",)))
    assert (decided["node"], decided["reason"]) == ("cloud1", "could not read the cluster")
    assert decided["error"] == "Error from server (Forbidden)" and decided["workers"] == []


def test_no_worker_to_pick_runs_nothing():
    kubectl = Kubectl([node("cloud0")], {"items": []})
    decided = scale.decide(LIVE, "up", None, kubectl)
    assert (decided["node"], decided["executed"], decided["confirmed"]) == (None, False, None)
    assert kubectl.changes() == []


@pytest.mark.parametrize(
    "direction, name, picked, reason",
    [
        # the operator's pick, also when another one is idle
        ("down", "cloud0", "cloud0", "named, 1 job (they run to the end)"),
        ("down", "cloud1", "cloud1", "named, idle"),
        ("up", "cloud2", "cloud2", "named, idle"),
        # a worker that is not Ready can be cordoned, so it takes no jobs once back
        ("down", "cloud3", "cloud3", "named, idle"),
        # what it is already, or no worker
        ("down", "cloud2", None, "cloud2 is cordoned already"),
        ("up", "cloud0", None, "cloud0 is not cordoned"),
        ("down", "ctl", None, "ctl is no worker"),
        ("down", "cloud9", None, "cloud9 is no worker"),
    ],
)
def test_target(direction, name, picked, reason):
    found = scale.workers(
        {
            "items": [
                node("cloud0"),
                node("cloud1"),
                node("cloud2", cordoned=True),
                node("cloud3", ready=False),
                node("ctl", control_plane=True),
            ]
        },
        {"items": [pod("cloud0")]},
    )
    worker, why = scale.target(found, direction, name)
    assert (worker and worker.name, why) == (picked, reason)


def test_target_never_the_last_one_taking_jobs():
    found = [w("a", 2), w("b", 0, schedulable=False)]
    assert scale.target(found, "down", "a") == (None, "at least one worker keeps taking jobs")
    # nor any other worker while at most one takes jobs: one that is not Ready would be back cordoned
    found = [w("a", 2), w("b", 0, ready=False)]
    assert scale.target(found, "down", "b") == (None, "at least one worker keeps taking jobs")
    none = [w("a", 0, ready=False), w("b", 0, ready=False)]
    assert scale.target(none, "down", "a") == (None, "at least one worker keeps taking jobs")


def test_reset_uncordons_every_ready_cordoned_worker_one_decision_each():
    kubectl = fake(node("cloud2", cordoned=True), node("cloud3", cordoned=True, ready=False))
    kubectl.nodes["cloud1"]["spec"] = {"unschedulable": True}
    decisions = scale.reset(LIVE, kubectl, lambda: NOW)
    assert [(d["node"], d["direction"], d["action"], d["reason"]) for d in decisions] == [
        ("cloud1", "reset", "uncordon", "reset all"),
        ("cloud2", "reset", "uncordon", "reset all"),
    ]  # not cloud3, which is not Ready
    assert all(d["confirmed"] for d in decisions)
    assert kubectl.changes() == ["uncordon cloud1", "uncordon cloud2"]


def test_reset_goes_on_after_a_failure():
    kubectl = fake(node("cloud2", cordoned=True))
    kubectl.nodes["cloud1"]["spec"] = {"unschedulable": True}
    real = kubectl.__call__

    def flaky(arguments):  # cloud1's uncordon fails, cloud2's not
        if arguments[1:] == ["uncordon", "cloud1"]:
            raise CalledProcessError(1, arguments, stderr=b"connection refused")
        return real(arguments)

    decisions = scale.reset(LIVE, flaky, lambda: NOW)
    assert [(d["node"], d["error"], d["confirmed"]) for d in decisions] == [
        ("cloud1", "connection refused", False),
        ("cloud2", None, True),
    ]


def test_nothing_to_reset():
    assert scale.reset(LIVE, fake()) == []
