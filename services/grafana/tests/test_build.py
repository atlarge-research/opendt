"""The screens: the provisioned JSON is what dashboards/ writes (change a plot there, run build.py)."""

import re

import build
import screens
import steps
from panels import API, RANGE


def test_dashboards_are_built(tmp_path):
    build.write(tmp_path)
    for path in build.DASHBOARDS:
        assert (tmp_path / path).read_text() == (build.OUT / path).read_text(), (
            f"{path}: run build.py"
        )


def test_plots_show_until_hidden():
    spec = screens.detailed["spec"]
    [hidden] = [v["spec"] for v in spec["variables"] if v["spec"]["name"] == "hidden"]
    pickable = [key for _, plots in screens.ROW_PLOTS for key, _ in plots]
    items = [
        item["spec"]
        for row in spec["layout"]["spec"]["rows"]
        if row["spec"]["layout"]["kind"] == "AutoGridLayout" and row["spec"]["title"]
        for item in row["spec"]["layout"]["spec"]["items"]
    ]
    assert hidden["query"].split(",") == ["none", *pickable]
    assert [item["element"]["name"] for item in items] == pickable
    # the address keeps the hidden plots, so a plot added later shows, even with an old address
    shown = {k for row, plots in screens.ROWS.items() if row in screens.SHOWN for k in plots}
    assert hidden["current"]["value"] == ["none", *(k for k in pickable if k not in shown)]
    for item in items:
        rule, *rest = item["conditionalRendering"]["spec"]["items"]
        assert rule["spec"] == {
            "variable": "hidden",
            "operator": "notEquals",
            "value": item["element"]["name"],
        }
        # a CO₂ plot also hides on a live run
        assert bool(rest) == (item["element"]["name"] in screens.CO2_PLOTS)


def test_steps_are_known():
    for use_case in steps.STEPS.values():
        for step in use_case:
            assert step["question"] in steps.QUESTIONS
            assert set(step["plots"]) <= steps.PLOTS.keys()
            # what the twin's API takes
            assert {*step.get("set", {}), *step.get("start", {})} <= {*steps.BASE}


def test_one_step_at_a_time():
    spec = screens.tutorial["spec"]
    [step] = [v["spec"] for v in spec["variables"] if v["spec"]["name"] == "step"]
    rows = {
        r["spec"]["conditionalRendering"]["spec"]["items"][0]["spec"]["value"]: r["spec"]
        for r in spec["layout"]["spec"]["rows"][1:]  # after the start's
    }
    assert step["query"].split(",") == list(rows)  # a row for each value of the step
    for n, (_, s) in enumerate(steps.ORDER, 1):
        names = [i["spec"]["element"]["name"] for i in rows[str(n)]["layout"]["spec"]["items"]]
        assert {"brand", f"step-{n}", *screens.BOXES} <= set(names)
        plots = [name.removeprefix("plot-") for name in names if name.startswith("plot-")]
        assert plots == s["plots"]


def test_card():
    last = len(steps.ORDER)
    for n, (_, step) in enumerate(steps.ORDER, 1):
        card = steps.card(n)["options"]["content"]
        linked = {int(i) for i in re.findall(r'var-step=(\d+)"', card)}
        assert linked == set(range(1, last + 1)) - {n}  # every other step
        assert f"Question {n}:</strong>" in card and len(step["ask"]) <= 190  # on two lines at most
        # each step alike: four choices, the right one; a hint and a solution, folded; what to change, if any, too
        assert len(step["choices"]) == 4 and step["answer"] in "ABCD"
        assert '<p class="hint" hidden' in card and '<p class="solution" hidden' in card
        assert ("do" in step) == ('<p class="change" hidden' in card)
    assert ">Back<" not in steps.card(1)["options"]["content"]
    assert ">Next<" not in steps.card(last)["options"]["content"]
    middle = steps.card(2)["options"]["content"]
    assert middle.index(">Back<") < middle.index(">Next<")


def test_side_by_side():
    assert screens.side_by_side(["a"], 6, 9, 18, 8) == [("a", 6, 9, 18, 8)]
    assert screens.side_by_side(["a", "b"], 6, 9, 18, 8) == [("a", 6, 9, 9, 8), ("b", 15, 9, 9, 8)]
    # the last ones wider by what does not divide
    four = [("a", 6, 9, 4, 8), ("b", 10, 9, 5, 8), ("c", 15, 9, 4, 8), ("d", 19, 9, 5, 8)]
    assert screens.side_by_side(["a", "b", "c", "d"], 6, 9, 18, 8) == four


def test_screens_start_on_day():
    def window(board):
        [time] = [v["spec"] for v in board["spec"]["variables"] if v["spec"]["name"] == "window"]
        view = board["spec"]["elements"]["brand"]["spec"]["vizConfig"]["spec"]["options"]
        assert 'data-var="window"' in view["content"]  # the view shows it, from the address
        return time["current"]["value"]

    # the twin's last day: a week shows mostly the days the twin has not reached yet
    assert window(screens.tutorial) == window(screens.detailed) == window(screens.topology) == "day"


def test_starting_first():
    # while the twin starts, what it does is the first thing on every screen
    for board in (screens.detailed, screens.topology, screens.tutorial):
        [first, *_] = board["spec"]["layout"]["spec"]["rows"]
        items = first["spec"]["layout"]["spec"]["items"]
        assert [i["spec"]["element"]["name"] for i in items] == list(screens.STARTING)


def test_observed_jobs_and_goal_charts_use_the_dashboard_range():
    plots = screens.ROWS["Datacenter, observed"]
    observed = plots["observed"]
    assert observed["type"] == "timeseries"
    assert observed["targets"][0]["url"] == f"{API}/api/datacenter" + RANGE
    assert plots["goal"]["targets"][0]["url"] == f"{API}/api/goal" + RANGE + "&minutes=1&recent=10"
    assert plots["turnaround"]["targets"][0]["url"] == f"{API}/api/goal/jobs" + RANGE


def test_live_overview_can_show_before_the_first_simulation_window():
    [startup, replayed, live, *_] = screens.detailed["spec"]["layout"]["spec"]["rows"]
    start_if, replay_if, live_if = [
        r["spec"]["conditionalRendering"]["spec"] for r in (startup, replayed, live)
    ]
    assert start_if["condition"] == "and"
    assert [r["spec"] for r in replay_if["items"]] == [
        {"variable": "twin", "operator": "notEquals", "value": ""},
        {"variable": "clock_mode", "operator": "notEquals", "value": "observed"},
    ]
    # the twin's time is not needed: the live row shows before the first window
    assert [r["spec"] for r in live_if["items"]] == [
        {"variable": "clock_mode", "operator": "equals", "value": "observed"},
    ]


def test_a_run_with_another_goal_gets_dashboards_of_its_own(tmp_path):
    """make up builds the screens for a run whose goal is not tiles.yaml's (here 90% within 60 s): the tiles
    colour by it and the (i) names it; the provisioned JSON stays tiles.yaml's."""
    import json
    import os
    import subprocess
    import sys

    env = os.environ | {"OPENDT_GOAL_SHARE": "0.9", "OPENDT_GOAL_SECONDS": "60"}
    subprocess.run([sys.executable, build.__file__, str(tmp_path)], env=env, check=True)
    overview = json.loads((tmp_path / "overview.json").read_text())
    goal = overview["spec"]["elements"]["goal-now"]["spec"]["vizConfig"]
    steps = {
        o["matcher"]["options"]: [s["value"] for s in p["value"]["steps"]]
        for o in goal["spec"]["fieldConfig"]["overrides"]
        for p in o["properties"]
        if p["id"] == "thresholds"
    }
    assert steps["Within goal, so far"] == [None, 0.9] and steps["p95 turnaround [s]"] == [None, 60]
    assert "at least 90% of the jobs have their result within 60 s" in json.dumps(overview)
    assert "within 120 s" in (build.OUT / "overview.json").read_text()


LIVE_ROWS = (
    "Datacenter, observed",
    "Worker usage",
    "Decision maker",
    "Decision maker's recommendations",
)


def test_a_replay_shows_neither_the_live_rows_nor_an_empty_range():
    """A replayed workload opens on the trace's week, not on the real clock's last 24 hours; the rows of the
    in-vitro datacenter show only on a live run (clock_mode observed)."""
    from panels import WEEK

    for board in (screens.detailed, screens.topology, screens.tutorial):
        times = board["spec"]["timeSettings"]
        assert (times["from"], times["to"]) == (WEEK["from"], WEEK["to"])
    rows = {
        r["spec"]["title"]: r["spec"] for r in screens.detailed["spec"]["layout"]["spec"]["rows"]
    }
    live = {"variable": "clock_mode", "operator": "equals", "value": "observed"}
    for title in LIVE_ROWS:
        items = rows[title]["conditionalRendering"]["spec"]["items"]
        assert [i["spec"] for i in items] == [live], title
    for title in ("Performance", "Twin accuracy"):
        items = rows[title]["conditionalRendering"]["spec"]["items"]
        assert live not in [i["spec"] for i in items], title


def view(params, clock_mode, now):
    """The range view.js sets on a screen opened with the address's `params`, at the twin's (or the live
    clock's) time `now`, with Day chosen: the changes it makes to the address."""
    import json
    import shutil
    import subprocess

    import pytest
    from form import JS
    from panels import WEEK

    if not shutil.which("node"):
        pytest.skip("node is not installed")
    stubs = f"""
const week = {json.dumps(WEEK)}; const light = false; const theme = () => {{}};
const sessionStorage = {{ getItem: () => null }}; const localStorage = {{ setItem: () => {{}} }};
const _made = [];
const _time = {{ dataset: {{ clockMode: {json.dumps(clock_mode)}, displayTime: {json.dumps(now)},
  time: {json.dumps(now)} }}, textContent: '' }};
const context = {{
  element: {{ querySelector: (s) => (s === '[data-time]' ? _time : s === '.theme' ? {{}} : null),
    querySelectorAll: () => [] }},
  grafana: {{ replaceVariables: (v) => (v === '$window' ? 'day' : ''),
    locationService: {{ getSearchObject: () => ({json.dumps(params)}), partial: (c) => _made.push(c) }} }},
}};
"""
    code = (
        stubs
        + (JS / "view.js").read_text()
        + "\nconsole.log(JSON.stringify(Object.assign({}, ..._made)));"
    )
    return json.loads(
        subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True).stdout
    )


def test_a_screen_opened_on_the_default_range_moves_to_its_day():
    """Grafana writes the dashboard's default range (the trace's week) into the address on load: a replay then
    shows the twin's last day, a live run the real clock's last 24 hours. A range the user chose stays."""
    from datetime import datetime

    from panels import WEEK

    default = {"from": WEEK["from"], "to": WEEK["to"], "kiosk": ""}
    replay = view(default, "simulated", "2022-10-08T12:34:00Z")
    to = datetime.fromisoformat("2022-10-08T13:00:00+00:00").timestamp() * 1000
    assert (replay["from"], replay["to"]) == (to - 24 * 3600 * 1000, to)
    assert (view(default, "observed", "2026-12-18T12:34:00Z")["from"]) == "now-24h"
    zoomed = {"from": "1665100000000", "to": "1665110000000", "kiosk": ""}
    assert "from" not in view(zoomed, "simulated", "2022-10-08T12:34:00Z")


def test_a_live_run_offers_no_lever_that_changes_its_topology():
    """On a live run (clock_mode observed), the topology is the cluster's: no Hosts or CO₂ zone lever, no editing
    of the Topology table, and no Tutorial step, which would set 277 hosts and zone NL on opening."""
    live = {"variable": "clock_mode", "operator": "equals", "value": "observed"}
    replay = {**live, "operator": "notEquals"}

    def rules(row):
        return [i["spec"] for i in row["spec"]["conditionalRendering"]["spec"]["items"]]

    levers = screens.detailed["spec"]["elements"]
    datacenter = levers["lever-datacenter"]["spec"]["vizConfig"]["spec"]["options"]["content"]
    assert (
        '<p data-name="Hosts" class="replay">' in datacenter
        and 'data-clock="{{clock_mode}}"' in datacenter
    )
    grid = levers["lever-grid"]["spec"]["vizConfig"]["spec"]["options"]["content"]
    assert '<div class="lever replay"' in grid
    rows = screens.topology["spec"]["layout"]["spec"]["rows"]
    elements = screens.topology["spec"]["elements"]

    def names(row):
        return [i["spec"]["element"]["name"] for i in row["spec"]["layout"]["spec"]["items"]]

    [edited] = [r for r in rows if "datacenter" in names(r)]
    [seen] = [r for r in rows if "datacenter-seen" in names(r)]
    assert replay in rules(edited) and rules(seen) == [live]
    table = elements["datacenter-seen"]["spec"]["vizConfig"]["spec"]["options"]["tables"][0]
    assert not table["addRow"]["enabled"] and not table["deleteRow"]["enabled"]
    assert not any(item["edit"]["enabled"] for item in table["items"])
    steps = [
        r
        for r in screens.tutorial["spec"]["layout"]["spec"]["rows"]
        if r["spec"]["conditionalRendering"]
    ]
    slides = [
        r
        for r in steps
        if {"variable": "step", "operator": "equals"}.items() <= rules(r)[0].items()
    ]
    assert slides and all(replay in rules(r) for r in slides)


def test_a_live_run_shows_its_power_as_estimated_and_no_co2():
    """On a live run nothing measures power: the Power panel says OpenDT's values are estimates from the YAML
    config's idle_power and max_power, Ground truth and Gap show N/A, and the CO₂ panels are hidden, as a live run
    has no carbon trace. A replay keeps its power and CO₂ panels."""
    live = {"variable": "clock_mode", "operator": "equals", "value": "observed"}
    replay = {**live, "operator": "notEquals"}
    spec = screens.detailed["spec"]
    power = spec["elements"]["power-group"]["spec"]
    assert all(k in power["description"] for k in ("estimate", "idle_power", "max_power", "YAML"))
    overrides = power["vizConfig"]["spec"]["fieldConfig"]["overrides"]
    for name in ("Ground truth", "Gap"):
        [props] = [o["properties"] for o in overrides if o["matcher"]["options"] == name]
        assert {"id": "noValue", "value": "N/A"} in props, name

    def rules(rule):
        return [i["spec"] for i in rule["spec"]["items"]]

    def names(row):
        return [i["spec"]["element"]["name"] for i in row["spec"]["layout"]["spec"]["items"]]

    rows = spec["layout"]["spec"]["rows"]
    [replayed] = [r for r in rows if "sustainability-group" in names(r)]
    assert replay in rules(replayed["spec"]["conditionalRendering"])
    assert "power-group" in names(replayed)
    [seen] = [r for r in rows if "power-group" in names(r) and r is not replayed]
    assert rules(seen["spec"]["conditionalRendering"]) == [live]
    [sustainability] = [r for r in rows if r["spec"]["title"] == "Sustainability"]
    shown = {
        i["spec"]["element"]["name"]: rules(i["spec"]["conditionalRendering"])
        for i in sustainability["spec"]["layout"]["spec"]["items"]
    }
    for name in ("energy-now", "intensity"):
        assert replay in shown[name], name
    for name in ("energy", "idle-power"):
        assert replay not in shown[name], name
