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
        [rule] = item["conditionalRendering"]["spec"]["items"]
        assert rule["spec"] == {
            "variable": "hidden",
            "operator": "notEquals",
            "value": item["element"]["name"],
        }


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
    [startup, main, *_] = screens.detailed["spec"]["layout"]["spec"]["rows"]
    start_if, show_if = [r["spec"]["conditionalRendering"]["spec"] for r in (startup, main)]
    assert start_if["condition"] == "and"
    assert show_if["condition"] == "or"
    assert [r["spec"] for r in show_if["items"]] == [
        {"variable": "twin", "operator": "notEquals", "value": ""},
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
