"""The dashboard endpoints: the twin's status, the cluster over time, and the control panel."""

import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from api import hosts, levers, main, prefabs, twin
from conftest import write_window
from fastapi import HTTPException
from odt_common.config import DynamicConfigEvent
from odt_common.models import Topology

REPO = Path(__file__).resolve().parents[3]


def data(response):
    return response["data"] if isinstance(response, dict) else json.loads(response.body)["data"]


def test_status(api):
    # flat, so the form fills its fields by name
    assert main.get_status() == {
        "twin_time": "2022-10-06T22:10:00+00:00",
        "clock_mode": "simulated",
        "display_time": "2022-10-06T22:10:00+00:00",
        "servers": "2,770 SURF-SARA",
        "hosts": 2770,
        "calibration_factor": 4.0,
        "carbon_zone": "NL",
        "scheduler": "Mem",
        "speed_factor": -1,
        "calibration": False,  # and no settings of a calibrator: the test twin runs without one
        "workers": "–",  # a replayed workload: no in-vitro workers
        "scale_mode": "Dry run",
        "automation": "–",
        "namespace": "–",  # nor a namespace it is connected to
        "cpu_calibration": "off",
        "calibration_card": "Accuracy",
    }


def test_cluster_range(api):
    rows = data(main.get_cluster(start="2022-10-06T22:05:00Z", end="2022-10-06T22:07:30Z"))
    assert [row["tasks_active"] for row in rows] == [11, 22]


def test_cluster_points(api):
    # a week has thousands of samples, more than some plots can draw
    # counted from the latest, which stays: one point is the latest sample, for the tiles
    rows = data(main.get_cluster(points=2))
    assert [row["tasks_active"] for row in rows] == [11, 23]
    assert [row["tasks_active"] for row in data(main.get_cluster(points=1))] == [23]


def sent_topology(api):
    [(topic, message, key)] = api
    # the calibrator's key: the topic is compacted, so one latest topology
    assert (topic, key) == ("sim.topology", "topology")
    return Topology(**message).clusters[0]


def test_control_hosts_and_zone(api):
    main.control(levers.Control(hosts=138, carbon_zone="RO"))
    cluster = sent_topology(api)
    assert cluster.hosts[0].count == 138
    assert cluster.powerSource.carbonTracePath == "/app/workload/carbon_zones/RO.parquet"
    # the rest stays as the twin had it
    assert cluster.hosts[0].cpuPowerModel.calibrationFactor == 4.0


def test_row_saved(api):
    main.edit_hosts(hosts.Row(id=1, kind="SURF-SARA", count=138))
    [h01] = sent_topology(api).hosts
    assert (h01.name, h01.count) == ("H01", 138)
    assert data(main.get_hosts())[0]["count"] == 138  # before the twin's next window runs it


def test_row_added(api):
    main.edit_hosts(hosts.Row(kind="Edge", count=10, cpu="Xeon E-2288G", memory_gb=32))
    _, edge = sent_topology(api).hosts
    assert (edge.name, edge.count, edge.cpu.coreCount) == ("Edge", 10, 8)
    assert edge.cpuPowerModel.calibrationFactor == 4.0  # the twin's r


def test_no_last_row(api):
    with pytest.raises(HTTPException) as refused:
        main.edit_hosts(hosts.Row(id=1, count=0))
    assert refused.value.status_code == 422 and not api


def test_a_live_run_keeps_the_topology_of_its_cluster(api, run_dir):
    """On a live run (a vitro folder), dc-vitro sends the twin its cluster's topology: Hosts and the Topology
    table answer 409 and publish none."""
    (run_dir / "vitro").mkdir()
    for change in (
        lambda: main.control(levers.Control(hosts=277)),
        lambda: main.edit_hosts(hosts.Row(id=1, count=138)),
    ):
        with pytest.raises(HTTPException) as refused:
            change()
        assert refused.value.status_code == 409 and not api


def test_control_speed(api):
    main.control(levers.Control(speed_factor=300))
    [(topic, message, key)] = api
    event = DynamicConfigEvent(**message)
    assert (topic, key) == ("sys.config", "global.speed_factor")  # a compacted topic needs a key
    assert (event.setting_key, event.new_value) == ("global.speed_factor", 300)
    assert main.get_status()["speed_factor"] == 300


def test_control_scheduler(api):
    main.control(levers.Control(scheduler="ActiveServers"))
    [(topic, event, key)] = api
    assert (topic, key, event["new_value"]) == (
        "sys.config",
        "simulator.scheduler",
        "ActiveServers",
    )


def test_control_parallel_runs(api):
    main.control(levers.Control(parallel_simulations=2))
    [(topic, event, key)] = api
    assert (topic, key, event["new_value"]) == ("sys.config", "calibrator.max_parallel_workers", 2)
    assert main.get_status()["parallel_simulations"] == 2


@pytest.mark.parametrize(
    "field, value, key",
    [
        ("calibration", True, "calibrator.enabled"),
        ("calibration_min", 4.0, "calibrator.min_value"),
        ("calibration_max", 12.0, "calibrator.max_value"),
        ("calibration_points", 10, "calibrator.linspace_points"),
        ("mape_window", 1440, "calibrator.mape_window_minutes"),
    ],
)
def test_control_calibration(api, field, value, key):
    main.control(levers.Control(**{field: value}))
    [(topic, event, sent)] = api
    assert (topic, sent, event["new_value"]) == ("sys.config", key, value)
    assert main.get_status()[field] == value


def test_control_builds_on_last_sent(api):
    # two changes within one window of operation: the second keeps the first
    main.control(levers.Control(hosts=138))
    main.control(levers.Control(carbon_zone="RO"))
    [_, (_, message, _)] = api
    cluster = Topology(**message).clusters[0]
    assert cluster.hosts[0].count == 138
    assert cluster.powerSource.carbonTracePath == twin.CARBON_TRACES["RO"]


def test_control_keeps_one_host():
    with pytest.raises(ValueError):
        levers.Control(hosts=0)


def test_control_rejects_speed_0():
    with pytest.raises(ValueError):
        levers.Control(speed_factor=0)


@pytest.mark.parametrize(
    "endpoint",
    [
        main.get_cluster,
        main.get_scheduling,
        main.get_jobs,
        main.get_events,
        main.get_accuracy,
        main.get_arrivals,
        main.get_hosts,
        main.get_totals,
    ],
    ids=lambda endpoint: endpoint.__name__,
)
def test_tables_empty_at_start(api, tmp_path, monkeypatch, endpoint):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "no_run_yet"))
    assert data(endpoint()) == []


def test_markers_time_format(api):
    assert data(main.get_events()) == [
        {
            "time": "2022-10-06T22:05:00.000Z",
            "kind": "servers",
            "text": "Hosts: 277 SURF-SARA → 2,770 SURF-SARA (+900% hosts)",
            "by": "Manual",
        }
    ]


def test_markers_off(api):
    assert data(main.get_events(markers="off")) == []


def test_markers_by_maker(api, run_dir):
    # each maker's markers in its own colour: the self-calibrator's (r) apart from the operator's
    write_window(run_dir, 3, 15, hosts=2770, active=[30], r=9.0)
    assert [e["kind"] for e in data(main.get_events(by="Automatic"))] == ["calibration_factor"]
    assert [e["kind"] for e in data(main.get_events(by="Manual"))] == ["servers"]
    assert len(data(main.get_events())) == 2


def test_components():
    names = {
        part: [c["name"] for c in data(main.get_components(part))]
        for part in ("CPU", "GPU", "Rack")
    }
    assert names["CPU"] == list(prefabs.SHIPPED["CPU"]) and names["Rack"][0] == "SURF-SARA"
    assert names["GPU"] == ["None", *prefabs.SHIPPED["GPU"]]  # a host can also have no GPU


def test_prefab_saved_and_removed(api):
    main.edit_prefab(prefabs.Part(kind="CPU", name="Future", cores=256))
    main.edit_prefab(prefabs.Part(kind="Rack", name="Next", cpu="Future", hosts=10))
    assert "Next" in [c["name"] for c in data(main.get_components("Rack"))]
    _, future = main.edit_hosts(hosts.Row(kind="Next"))["data"]
    assert (future["kind"], future["count"], future["cpu"], future["cores"]) == (
        "Next",
        10,
        "Future",
        256,
    )
    main.edit_prefab(prefabs.Part(kind="CPU", id="Future", remove=True))
    assert "Future" not in [c["name"] for c in data(main.get_prefabs("CPU"))]


def test_prefab_refused(api):
    with pytest.raises(HTTPException):
        main.edit_prefab(prefabs.Part(kind="Rack", name="X", cpu="Nope"))


def test_no_queue_time_without_starts(api, run_dir):
    write_window(run_dir, 3, 15, hosts=2770, active=[30])  # job 4 starts only at 22:20
    assert data(main.get_scheduling())[-1]["queue_median_min"] is None


def test_swagger_example_r():
    assert main.DEFAULT_TOPOLOGY.clusters[0].hosts[0].cpuPowerModel.calibrationFactor == 4.0


def test_status_at_start(api, tmp_path, monkeypatch):
    # before the first window: what is configured, so the control panel has values; then it asks again
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "no_run_yet"))
    monkeypatch.setenv(
        "WORKLOAD_DIR", str(REPO / "workload" / "SURF")
    )  # its topology: the twin's at start
    status = {"speed_factor": -1, "calibration": False, "servers": "277 SURF-SARA", "hosts": 277}
    status |= {"workers": "–", "scale_mode": "Dry run", "automation": "–", "namespace": "–"}
    status |= {"cpu_calibration": "off", "calibration_card": "Accuracy"}
    status |= {"calibration_factor": 4, "carbon_zone": "NL"}
    status |= {"clock_mode": "simulated", "display_time": None}
    assert main.get_status() == status


def test_observed_status_clock_advances_separately_from_simulated_time(api, run_dir):
    (run_dir / "vitro").mkdir()

    before = datetime.now(UTC)
    status = main.get_status()

    assert status["clock_mode"] == "observed"
    assert status["twin_time"] == "2022-10-06T22:10:00+00:00"
    assert before <= datetime.fromisoformat(status["display_time"]) <= datetime.now(UTC)


def test_observed_status_clock_before_the_first_window(api, tmp_path, monkeypatch):
    data_dir = tmp_path / "live"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("WORKLOAD_DIR", str(REPO / "workload" / "SURF"))
    (data_dir / "run" / "vitro").mkdir(parents=True)

    before = datetime.now(UTC)
    status = main.get_status()

    assert status["clock_mode"] == "observed"
    assert "twin_time" not in status
    assert before <= datetime.fromisoformat(status["display_time"]) <= datetime.now(UTC)


def test_datacenter_as_observed(api, run_dir):
    assert data(main.get_datacenter(points=1000)) == []  # a replayed workload has no observed state

    rows = [
        {"timestamp": f"2026-11-27T21:30:0{n}+00:00", "jobs_waiting": n, "jobs_running": 2}
        | {"workers": 6, "workers_taking_jobs": 4}
        for n in range(6)
    ]
    (run_dir / "vitro").mkdir()
    (run_dir / "vitro" / "observed.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

    observed = data(main.get_datacenter(points=1000))
    assert [row["jobs_waiting"] for row in observed] == [0, 1, 2, 3, 4, 5]
    assert observed[-1] | {"timestamp": 0} == rows[-1] | {"timestamp": 0}
    # about 3 points, counted from the latest; and from a time on
    assert [row["jobs_waiting"] for row in data(main.get_datacenter(points=3))] == [1, 3, 5]
    late = data(
        main.get_datacenter(start=datetime(2026, 11, 27, 21, 30, 4, tzinfo=UTC), points=1000)
    )
    assert [row["jobs_waiting"] for row in late] == [4, 5]


def test_datacenter_while_its_last_line_is_still_being_written(api, run_dir):
    """dc-vitro appends a cluster state while the API reads: only the whole lines are records, and the next query
    has the line once it is whole."""
    rows = [
        {"timestamp": f"2026-11-27T21:30:0{n}+00:00", "jobs_waiting": n, "jobs_running": 0}
        | {"workers": 6, "workers_taking_jobs": 3}
        for n in range(3)
    ]
    whole = "".join(json.dumps(r) + "\n" for r in rows)
    cut = len(json.dumps(rows[-1])) // 2
    path = run_dir / "vitro" / "observed.jsonl"
    path.parent.mkdir()
    path.write_text(whole[: -cut - 1])  # the last line half written
    assert [row["jobs_waiting"] for row in data(main.get_datacenter(points=1000))] == [0, 1]
    path.write_text(whole)
    assert [row["jobs_waiting"] for row in data(main.get_datacenter(points=1000))] == [0, 1, 2]


def test_datacenter_from_a_time_without_a_zone(api, run_dir):
    """A start or end without a time zone is taken for UTC, as for the other endpoints."""
    rows = [
        {"timestamp": f"2026-11-27T21:30:0{n}+00:00", "jobs_waiting": n, "jobs_running": 0}
        | {"workers": 6, "workers_taking_jobs": 3}
        for n in range(6)
    ]
    (run_dir / "vitro").mkdir()
    (run_dir / "vitro" / "observed.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    between = main.get_datacenter(
        start=datetime(2026, 11, 27, 21, 30, 2), end=datetime(2026, 11, 27, 21, 30, 4), points=1000
    )
    assert [row["jobs_waiting"] for row in data(between)] == [2, 3, 4]


def test_one_reader_of_jsonl_files(tmp_path):
    """The API's JSONL files have one reader: a broken line is left out, and so is a last line without its end,
    until it has it."""
    from api import cpu, decider, usage

    assert cpu.lines is decider.lines is usage.lines is twin.lines
    path = tmp_path / "records.jsonl"
    assert twin.lines(path) == []
    path.write_text('{"n": 1}\nnot json\n[2]\n{"n": 3}')  # the last one not ended yet
    assert twin.lines(path) == [{"n": 1}]
    path.write_text('{"n": 1}\nnot json\n[2]\n{"n": 3}\n')
    assert twin.lines(path) == [{"n": 1}, {"n": 3}]


def test_datacenter_the_last_hours_by_the_clock(api, run_dir):
    now = datetime.now(UTC)
    rows = [
        {"timestamp": (now - timedelta(hours=h)).isoformat(), "jobs_waiting": n, "jobs_running": 0}
        | {"workers": 6, "workers_taking_jobs": 3}
        for n, h in enumerate((30, 2, 0.01))
    ]
    (run_dir / "vitro").mkdir()
    (run_dir / "vitro" / "observed.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    # the screen's time (the twin's, a day back) does not matter
    twin_day = {"start": now - timedelta(days=2), "end": now - timedelta(days=1)}
    recent = data(main.get_datacenter(hours=24, points=1000, **twin_day))
    # first a row without values at the window's start, so a plot shows the whole window
    assert [row["jobs_waiting"] for row in recent] == [None, 1, 2]
    start = datetime.fromisoformat(recent[0]["timestamp"].replace("Z", "+00:00"))
    assert abs(start - (now - timedelta(hours=24))) < timedelta(minutes=1)
    # thinned, the row of the window's start stays
    assert [row["jobs_waiting"] for row in data(main.get_datacenter(hours=24, points=1))] == [
        None,
        2,
    ]


def test_datacenter_by_the_screens_time(api, run_dir):
    now = datetime.now(UTC)
    rows = [
        {"timestamp": (now - timedelta(hours=h)).isoformat(), "jobs_waiting": n, "jobs_running": 0}
        | {"workers": 6, "workers_taking_jobs": 3}
        for n, h in enumerate((30, 10, 2))
    ]
    (run_dir / "vitro").mkdir()
    (run_dir / "vitro" / "observed.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    # 6 h: the last 6 hours by the clock; Day (and Week): the last 24
    for window, hours, waiting in (
        ("hours", 6, [None, 2]),
        ("day", 24, [None, 1, 2]),
        ("week", 24, [None, 1, 2]),
    ):
        recent = data(main.get_datacenter(window=window, points=1000))
        assert [row["jobs_waiting"] for row in recent] == waiting
        start = datetime.fromisoformat(recent[0]["timestamp"].replace("Z", "+00:00"))
        assert abs(start - (now - timedelta(hours=hours))) < timedelta(minutes=1)


def decided(node, action="cordon", reason="idle", dry_run=True, minute=7, **more):
    """A scale decision as dc-vitro records it."""
    return more | {
        "time": f"2022-10-06T22:0{minute}:00+00:00",
        "direction": "down" if action == "cordon" else "up",
        "action": action,
        "node": node,
        "jobs": 0,
        "reason": reason,
        "dry_run": dry_run,
        "executed": not dry_run,
        "confirmed": None if dry_run else more.get("confirmed", True),
        "error": more.get("error"),
        "workers": [],
    }


def test_scale_decisions_are_decisions(api, run_dir):
    (run_dir / "vitro").mkdir()
    (run_dir / "vitro" / "decisions.jsonl").write_text(
        "".join(
            json.dumps(d) + "\n"
            for d in [
                decided("cloud1", dry_run=False, minute=1),
                decided(None, reason="at least one worker keeps taking jobs"),  # changed nothing
                decided("cloud1", "uncordon", minute=9),
            ]
        )
    )
    # the hosts that changed at 22:05 are the observed workers, no decision: not shown
    assert [(e["time"][11:16], e["text"], e["by"]) for e in data(main.get_events(by="Manual"))] == [
        ("22:01", "Workers: cordon cloud1, idle", "Manual"),
        ("22:09", "Workers: uncordon cloud1, idle (dry run, only logged)", "Manual"),
    ]


def test_status_has_the_observed_workers(api, run_dir, monkeypatch):
    (run_dir / "vitro").mkdir()
    states = [{"workers": 4, "workers_taking_jobs": n} for n in (4, 3)]
    (run_dir / "vitro" / "observed.jsonl").write_text("".join(json.dumps(s) + "\n" for s in states))
    main.app.state.config.services.dc_vitro.dry_run = False
    assert (main.get_status()["workers"], main.get_status()["scale_mode"]) == ("3 of 4", "Live")
    # the namespace of the service it is connected to, as the configuration names it
    main.app.state.config.services.dc_vitro.namespace = "ata-demo"
    assert main.get_status()["namespace"] == "ata-demo"


class Answer:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def read(self):
        return json.dumps(self.body).encode()


def test_failed_and_unconfirmed_decisions_say_so(api, run_dir):
    (run_dir / "vitro").mkdir()
    (run_dir / "vitro" / "decisions.jsonl").write_text(
        "".join(
            json.dumps(d) + "\n"
            for d in [
                decided("cloud1", dry_run=False, minute=1, confirmed=False, error="Forbidden"),
                decided("cloud2", dry_run=False, minute=2, confirmed=False),
                # the cluster could not be read: no node, still a decision
                decided(None, reason="could not read the cluster", minute=3, error="timed out"),
            ]
        )
    )
    assert [e["text"] for e in data(main.get_events(by="Manual"))][:3] == [
        "Workers: cordon cloud1, idle; failed: Forbidden",
        "Workers: cordon cloud2, idle; not confirmed, the node is not cordoned",
        "Workers: cordon, could not read the cluster; failed: timed out",
    ]


@pytest.fixture
def dc_vitro(api, monkeypatch):
    """dc-vitro, answering `answers[path]`: what it was asked, (method, path, JSON body)."""
    asked, answers = [], {}

    def urlopen(request, timeout):
        path = request.full_url.removeprefix("http://dc-vitro:8080")
        asked.append((request.method, path, request.data and json.loads(request.data)))
        return Answer(answers[path])

    monkeypatch.setattr(main.urllib.request, "urlopen", urlopen)
    return asked, answers


def test_a_decision_goes_to_dc_vitro_with_who_made_it(dc_vitro):
    asked, answers = dc_vitro
    answers["/decisions"] = [decided("cloud1")]
    automated = main.Decision(action="down", decider="queue-policy", reason="idle", request_id="r1")
    assert data(main.scale(automated))[0]["node"] == "cloud1"
    main.scale(main.Decision(action="up", decider="operator", by="Manual", node="cloud-2.lab"))
    assert [(method, path) for method, path, _ in asked] == [("POST", "/decisions")] * 2
    assert [body for *_, body in asked] == [
        {
            "action": "down",
            "decider": "queue-policy",
            "by": "Automatic",  # unless said: decisions are automated
            "reason": "idle",
            "request_id": "r1",
        },
        {"action": "up", "decider": "operator", "by": "Manual", "node": "cloud-2.lab"},
    ]


def test_a_decision_of_several_workers_goes_to_dc_vitro(dc_vitro):
    asked, answers = dc_vitro
    answers["/decisions"] = [decided("cloud1"), decided("cloud2")]
    made = data(main.scale(main.Decision(action="up", decider="simulator", count=2)))
    assert [d["node"] for d in made] == ["cloud1", "cloud2"]
    assert asked[0][2] == {"action": "up", "decider": "simulator", "by": "Automatic", "count": 2}
    # one worker when one is named, and for a reset; 16 at most
    for wrong in (
        {"action": "up", "node": "cloud2", "count": 2},
        {"action": "reset", "count": 2},
        {"action": "up", "count": 0},
        {"action": "up", "count": 17},
    ):
        with pytest.raises(ValueError):
            main.Decision(decider="simulator", **wrong)


@pytest.mark.parametrize(
    "fields",
    [
        {"action": "down"},  # who made it
        {"action": "down", "decider": "has space"},
        {"action": "down", "decider": "x", "node": "cloud1;reboot"},
        {"action": "sideways", "decider": "x"},
    ],
)
def test_what_is_no_decision(fields):
    with pytest.raises(ValueError):
        main.Decision(**fields)


def test_observation_workers_and_automation(dc_vitro):
    asked, answers = dc_vitro
    answers["/observation"] = {"workers": [], "cluster": None, "automation": {"enabled": True}}
    answers["/workers"] = [{"name": "cloud1", "ready": True, "schedulable": False, "jobs": 0}]
    answers["/automation"] = {"enabled": False}
    assert main.get_observation()["automation"]["enabled"] is True
    assert data(main.get_workers())[0]["schedulable"] is False
    assert main.set_automation(main.Automation(enabled=False)) == {"enabled": False}
    assert main.get_automation() == {"enabled": False}
    assert [(m, p, b) for m, p, b in asked] == [
        ("GET", "/observation", None),
        ("GET", "/workers", None),
        ("PUT", "/automation", {"enabled": False}),
        ("GET", "/automation", None),
    ]


@pytest.mark.parametrize(
    "saved, shown",
    [
        ({"enabled": True}, "On"),
        ({"enabled": False}, "Paused"),
        ({"enabled": True, "held_until": "2999-01-01T20:15:00+00:00"}, "Held until 20:15:00"),
        ({"enabled": True, "cooling_until": "2999-01-01T20:01:00+00:00"}, "Cooling until 20:01:00"),
        ({"enabled": True, "held_until": "2000-01-01T20:15:00+00:00"}, "On"),  # passed since
    ],
)
def test_status_has_the_automation(api, run_dir, saved, shown):
    (run_dir / "vitro").mkdir()
    (run_dir / "vitro" / "automation.json").write_text(json.dumps(saved))
    assert main.get_status()["automation"] == shown


def test_an_automated_decision_is_marked_as_the_deciders(api, run_dir):
    (run_dir / "vitro").mkdir()
    automated = decided("cloud1", minute=1, by="Automatic", decider="queue-policy")
    automated["cause"] = "queue empty for 10 min"
    manual = decided("cloud1", "uncordon", minute=2, dry_run=False, by="Manual", decider="operator")
    (run_dir / "vitro" / "decisions.jsonl").write_text(
        json.dumps(automated) + "\n" + json.dumps(manual) + "\n"
    )
    assert [e["text"] for e in data(main.get_events(by="Automatic"))] == [
        "Workers: cordon cloud1, idle; queue empty for 10 min (queue-policy, dry run, only logged)"
    ]
    assert data(main.get_events(by="Manual"))[0]["text"] == (
        "Workers: uncordon cloud1, idle (operator)"
    )


def test_a_decision_without_the_datacenter(api, monkeypatch):
    def urlopen(request, timeout):
        raise main.urllib.error.URLError("Name or service not known")

    monkeypatch.setattr(main.urllib.request, "urlopen", urlopen)
    with pytest.raises(HTTPException) as refused:
        main.scale(main.Decision(action="up", decider="planner"))
    assert refused.value.status_code == 503


def test_a_decision_when_kubectl_fails(api, monkeypatch):
    def urlopen(request, timeout):
        body = io.BytesIO(b'{"detail": "kubectl failed: Forbidden", "decisions": []}')
        raise main.urllib.error.HTTPError(request.full_url, 502, "Bad Gateway", {}, body)

    monkeypatch.setattr(main.urllib.request, "urlopen", urlopen)
    with pytest.raises(HTTPException) as refused:
        main.scale(main.Decision(action="down", decider="planner"))
    assert (refused.value.status_code, refused.value.detail) == (502, "kubectl failed: Forbidden")
