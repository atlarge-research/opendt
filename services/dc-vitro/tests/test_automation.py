"""The decision interface: decisions made automatically by a decider (in process or from outside), the operator's
overrides, and the rails every automated one goes through."""

import json
import sys
import types
import urllib.error
import urllib.request
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from dc_vitro import automation
from dc_vitro.automation import AUTOMATIC, MANUAL, Executor, Intent
from odt_common.config import DcVitroConfig
from test_scale import Kubectl, fake, node

T0 = datetime(2026, 11, 29, 20, tzinfo=UTC)


class Clock:
    def __init__(self):
        self.time = T0

    def __call__(self):
        return self.time

    def advance(self, **delta):
        self.time += timedelta(**delta)


@pytest.fixture
def setup(tmp_path):
    """An executor on a fake cluster (cloud0 with a job, cloud1 idle, cloud2 cordoned), live, with a 60 s cooldown
    and a 10 min hold after a manual change: the executor, the cluster, the clock, the run's folder."""
    kubectl, clock = fake(node("cloud2", cordoned=True)), Clock()
    config = DcVitroConfig(dry_run=False, cooldown_seconds=60, manual_hold_minutes=10)
    return Executor(config, tmp_path, "queue-policy", kubectl, clock), kubectl, clock, tmp_path


def recorded(folder):
    path = folder / "decisions.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def auto(action="down", **more):
    return Intent(action, "queue-policy", AUTOMATIC, **more)


def test_an_automated_decision_is_recorded_with_who_made_it_and_why(setup):
    executor, kubectl, _, folder = setup
    [decided] = executor.submit(auto(reason="queue empty for 3 min", request_id="r1"))
    assert (decided["node"], decided["confirmed"], decided["refused"]) == ("cloud1", True, None)
    [entry] = recorded(folder)
    assert entry["by"] == AUTOMATIC and entry["decider"] == "queue-policy"
    assert (entry["cause"], entry["reason"]) == ("queue empty for 3 min", "idle")
    assert entry["request_id"] == "r1"
    assert kubectl.changes() == ["cordon cloud1"]


def test_a_retry_is_answered_not_applied_again(setup):
    executor, kubectl, _, folder = setup
    first = executor.submit(auto(request_id="r1"))
    assert executor.submit(auto(request_id="r1")) == first
    assert kubectl.changes() == ["cordon cloud1"] and len(recorded(folder)) == 1


def test_automation_cools_down_after_a_change(setup):
    executor, kubectl, clock, folder = setup
    executor.submit(auto())
    [refused] = executor.submit(auto("up"))
    assert refused["node"] is None and refused["refused"].startswith("cooling down")
    assert len(recorded(folder)) == 1  # a refusal changed nothing: answered, not recorded
    clock.advance(seconds=61)
    assert executor.submit(auto("up"))[0]["node"] == "cloud1"
    assert kubectl.changes() == ["cordon cloud1", "uncordon cloud1"]


def test_a_manual_change_holds_automation_and_always_applies(setup):
    executor, kubectl, clock, _ = setup
    executor.submit(auto())  # cooling down now
    manual = Intent("up", "operator", MANUAL, node="cloud2")
    assert executor.submit(manual)[0]["node"] == "cloud2"  # the override: no rail
    clock.advance(minutes=5)  # cooled down, still held
    [refused] = executor.submit(auto())
    assert refused["refused"].startswith("held after a manual change")
    assert executor.status()["held_until"] == (T0 + timedelta(minutes=10)).isoformat()
    clock.advance(minutes=6)
    assert executor.submit(auto())[0]["node"] == "cloud2"  # idle again, as the operator left it
    assert executor.status()["held_until"] is None


def test_paused_automation_refuses_and_the_status_is_shared(setup):
    executor, kubectl, _, folder = setup
    executor.automate(False)
    assert json.loads((folder / "automation.json").read_text())["enabled"] is False  # for the API
    assert executor.submit(auto())[0]["refused"] == "automation is paused"
    assert executor.submit(Intent("down", "operator", MANUAL))[0]["node"] == "cloud1"
    executor.automate(True)
    assert executor.waiting().startswith("held")  # the manual change still holds it


def test_a_restart_keeps_the_rails(setup):
    executor, kubectl, clock, folder = setup
    executor.submit(Intent("up", "operator", MANUAL, node="cloud2"))  # held and cooling down
    executor.automate(False)
    again = Executor(executor.config, folder, "queue-policy", kubectl, clock)
    assert again.status() == executor.status()
    again.automate(True)
    assert again.waiting().startswith("held")
    clock.advance(minutes=11)
    assert Executor(executor.config, folder, None, kubectl, clock).waiting() is None


def test_a_dry_run_counts_for_the_rails(tmp_path):
    executor = Executor(DcVitroConfig(), tmp_path, None, fake(), Clock())
    assert executor.submit(auto())[0]["executed"] is False
    assert executor.waiting().startswith("cooling down")


def test_nothing_to_change_starts_no_cooldown(setup):
    executor, _, _, folder = setup
    executor.submit(auto("down", node="cloud2"))  # cordoned already
    assert executor.waiting() is None and recorded(folder) == []


@pytest.mark.parametrize("left", ["cordoned", "not ready"])
def test_a_down_is_refused_once_one_worker_is_left_taking_jobs(setup, left):
    """The last worker that takes jobs is never cordoned: a down decided while two took jobs is refused if only
    one does when it is applied, a decider's or the operator's, also one that names a worker."""
    executor, kubectl, _, folder = setup
    seen = executor.observe()  # what the down is decided from: cloud0 and cloud1 take jobs
    assert [w.name for w in seen.workers if w.ready and w.schedulable] == ["cloud0", "cloud1"]
    # by the time it is applied cloud1 does not: cordoned by someone else, or not Ready any more
    if left == "cordoned":
        kubectl.nodes["cloud1"]["spec"] = {"unschedulable": True}
    else:
        kubectl.nodes["cloud1"]["status"]["conditions"][0]["status"] = "False"
    operator = Intent("down", "operator", MANUAL)
    intents = [auto(), auto(node="cloud0"), operator, replace(operator, node="cloud0")]
    intents += [auto(node="cloud1"), replace(operator, node="cloud1")]
    decisions = [executor.submit(intent)[0] for intent in intents]
    assert [(d["node"], d["executed"]) for d in decisions] == [(None, False)] * 6
    last = "at least one worker keeps taking jobs"
    named = "cloud1 is cordoned already" if left == "cordoned" else last
    assert [d["reason"] for d in decisions] == [last] * 4 + [named] * 2
    assert kubectl.changes() == []  # no cordon was sent
    # nothing changed: no record, no cooldown, no hold
    assert recorded(folder) == [] and executor.waiting() is None


class Policy:
    """A decider: scale up while jobs wait."""

    name = "wait-policy"

    def __init__(self, config=None):
        self.seen = []

    def __call__(self, observation):
        self.seen.append(observation)
        if (observation.cluster or {}).get("jobs_waiting"):
            # whatever it says it is, its intent is applied as its own
            return Intent("up", "someone-else", MANUAL, reason="jobs wait")
        return None


def test_the_in_process_decider_decides_from_an_observation(setup):
    executor, kubectl, clock, folder = setup
    policy = Policy()
    assert automation.automate(executor, policy) == []  # nothing waits
    executor.observed({"jobs_waiting": 3, "workers": 3, "workers_taking_jobs": 2})
    [decided] = automation.automate(executor, policy)
    observation = policy.seen[-1]
    assert [w.name for w in observation.workers] == ["cloud0", "cloud1", "cloud2"]
    assert observation.cluster["jobs_waiting"] == 3 and observation.automation["enabled"]
    assert (decided["node"], decided["by"], decided["decider"]) == (
        "cloud2",
        AUTOMATIC,
        "wait-policy",
    )
    assert decided["cause"] == "jobs wait"
    # cooling down: the decider is not even asked
    assert automation.automate(executor, policy) == [] and len(policy.seen) == 2


def test_a_failing_decider_never_stops_dc_vitro(setup):
    executor, *_ = setup

    class Broken:
        name = "broken"

        def __call__(self, observation):
            raise RuntimeError("bug")

    assert automation.automate(executor, Broken()) == []


def test_a_decider_is_loaded_from_the_configuration(monkeypatch):
    module = types.ModuleType("my_decider")
    module.make = Policy
    module.nothing = lambda config: object()
    monkeypatch.setitem(sys.modules, "my_decider", module)
    assert automation.load_decider(None, DcVitroConfig()) is None
    assert automation.load_decider("my_decider:make", DcVitroConfig()).name == "wait-policy"
    with pytest.raises(TypeError):
        automation.load_decider("my_decider:nothing", DcVitroConfig())
    with pytest.raises(ValueError):
        automation.load_decider("my_decider", DcVitroConfig())


@pytest.mark.parametrize(
    "body",
    [
        {"action": "sideways", "decider": "x"},
        {"action": "down"},  # who made it
        {"action": "down", "decider": "has space"},
        {"action": "down", "decider": "x", "by": "Someone"},
        {"action": "down", "decider": "x", "node": "cloud1;reboot"},
        {"action": "reset", "decider": "x", "node": "cloud1"},
        {"action": "down", "decider": "x", "reason": "x" * 2001},
        {"action": "down", "decider": "x", "extra": 1},
        {"action": "up", "decider": "x", "count": 0},
        {"action": "up", "decider": "x", "count": 17},
        {"action": "up", "decider": "x", "count": "2"},
        {"action": "up", "decider": "x", "count": True},
        {"action": "up", "decider": "x", "count": 2, "node": "cloud2"},  # one named worker
        {"action": "reset", "decider": "x", "count": 2},
        [],
    ],
)
def test_what_is_no_intent(body):
    with pytest.raises((ValueError, TypeError)):
        Intent.parse(body)


def test_an_intent_is_automatic_unless_said():
    assert Intent.parse({"action": "up", "decider": "planner"}).by == AUTOMATIC


@pytest.fixture
def server(setup):
    executor, kubectl, clock, folder = setup
    served = automation.serve(executor, port=0)
    yield f"http://127.0.0.1:{served.server_address[1]}", folder
    served.shutdown()


def call(url, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def test_the_http_interface(server):
    url, folder = server
    status, observation = call(f"{url}/observation")
    assert status == 200 and observation["automation"]["decider"] == "queue-policy"
    assert [w["name"] for w in call(f"{url}/workers")[1]] == ["cloud0", "cloud1", "cloud2"]
    intent = {"action": "down", "decider": "planner", "reason": "idle", "request_id": "a"}
    status, [decided] = call(f"{url}/decisions", "POST", intent)
    assert (status, decided["node"], decided["by"]) == (200, "cloud1", AUTOMATIC)
    assert call(f"{url}/decisions", "POST", {"action": "down"})[0] == 422
    assert call(f"{url}/automation", "PUT", {"enabled": False})[1]["enabled"] is False
    assert call(f"{url}/automation", "PUT", {"enabled": "no"})[0] == 422
    assert call(f"{url}/automation")[1]["enabled"] is False


def test_the_http_interface_says_why_kubectl_failed(tmp_path):
    kubectl = Kubectl([node("cloud0"), node("cloud1")], {"items": []}, fail=("cordon",))
    executor = Executor(DcVitroConfig(dry_run=False), tmp_path, None, kubectl, Clock())
    served = automation.serve(executor, port=0)
    try:
        url = f"http://127.0.0.1:{served.server_address[1]}"
        status, body = call(f"{url}/decisions", "POST", {"action": "down", "decider": "planner"})
    finally:
        served.shutdown()
    assert status == 502 and "Forbidden" in body["detail"]
    [failed] = recorded(tmp_path)  # a failure is recorded too
    assert (failed["node"], failed["error"]) == ("cloud0", "Error from server (Forbidden)")


def test_one_decision_opens_several_workers_under_one_cooldown(tmp_path):
    """count: the workers picked one after the other, each from the cluster as the one before left it; one
    cooldown after all of them; as many as there are to open."""
    kubectl, clock = fake(node("cloud2", cordoned=True), node("cloud3", cordoned=True)), Clock()
    config = DcVitroConfig(dry_run=False, cooldown_seconds=60)
    executor = Executor(config, tmp_path, None, kubectl, clock)
    made = executor.submit(auto("up", count=2, reason="up+2 comes closest"))
    assert [d["node"] for d in made] == ["cloud2", "cloud3"]
    assert kubectl.changes() == ["uncordon cloud2", "uncordon cloud3"]
    assert [e["cause"] for e in recorded(tmp_path)] == ["up+2 comes closest"] * 2
    assert executor.waiting().startswith("cooling down")
    clock.advance(seconds=61)
    # two asked, none left to open: the one decision says so, and nothing changed
    [none] = executor.submit(auto("up", count=2))
    assert none["node"] is None and none["reason"] == "no worker that is ready is cordoned"


def test_a_dry_run_of_several_workers_picks_each_once(tmp_path):
    kubectl = fake(node("cloud2", cordoned=True), node("cloud3", cordoned=True))
    executor = Executor(DcVitroConfig(), tmp_path, None, kubectl, Clock())
    made = executor.submit(auto("up", count=3))  # two to open
    assert [(d["node"], d["executed"]) for d in made] == [("cloud2", False), ("cloud3", False)]
    assert kubectl.changes() == []


def test_a_long_reason_is_taken_whole():
    from dc_vitro.automation import REASON_MOST, Intent

    reason = "x" * 1500
    assert (
        Intent.parse({"action": "down", "decider": "simulator", "reason": reason}).reason == reason
    )
    with pytest.raises(ValueError):
        Intent.parse({"action": "down", "decider": "simulator", "reason": "x" * (REASON_MOST + 1)})


def test_a_change_that_ran_cools_down_even_when_the_read_after_it_fails(tmp_path, caplog):
    """The cordon ran but reading the node after it failed: the worker changed, so the cooldown starts, and the
    error is still in the log and the decision. A cordon that failed itself starts none."""
    kubectl, clock = fake(node("cloud2", cordoned=True)), Clock()

    def run(arguments):
        answer = kubectl(arguments)
        if kubectl.changes():  # the cordon ran: every read after it fails
            kubectl.fail = ("get",)
        return answer

    config = DcVitroConfig(dry_run=False, cooldown_seconds=60)
    executor = Executor(config, tmp_path, "queue-policy", run, clock)
    with caplog.at_level("WARNING"):
        [decided] = executor.submit(auto())
    assert (decided["node"], decided["executed"], decided["confirmed"]) == ("cloud1", True, False)
    assert decided["error"] == "Error from server (Forbidden)"
    assert "cordon cloud1 failed: Error from server (Forbidden)" in caplog.text
    assert recorded(tmp_path)[0]["error"] == "Error from server (Forbidden)"
    [refused] = executor.submit(auto("up"))
    assert refused["refused"].startswith("cooling down")

    failing = fake(fail=("cordon",))
    (tmp_path / "failed").mkdir()
    executor = Executor(config, tmp_path / "failed", "queue-policy", failing, Clock())
    [failed] = executor.submit(auto())
    assert (failed["executed"], failed["error"]) == (False, "Error from server (Forbidden)")
    assert executor.submit(auto())[0]["refused"] is None  # no cooldown: tried again
