"""The screens: each panel and its place, (name, panel, x, y, width, height) on a 24-column grid."""

import copy

import steps
from form import (
    CALIBRATION,
    HOSTS,
    MAPE_WINDOW,
    R_FROM,
    R_TO,
    R_VALUES,
    SCHEDULER,
    SPEED,
    ZONE,
    brand,
    group,
    scaler,
)
from layout import all_of, any_of, auto, custom, dashboard, grid, picked, query, row, when
from panels import PERIODS, status
from plots import (
    BOXES,
    GROUPS,
    ROWS,
    STARTING,
    cpus,
    datacenter,
    decisions,
    gpus,
    hosts,
    racks,
)


def screen(
    uid, title, placed, rows=(), panels=None, variables=(), plots=(), period=True, live=None
):
    """The view and the levers on top, the placed panels under them, then the `rows` of the other `panels`;
    `plots`, to show or hide; `period`, whether the screen has an interval; `live`, the placed panels of a live
    run, if not the same."""
    bar = top(uid, plots, period)
    placed = bar + [(name, panel, x, y + BAR, w, h) for name, panel, x, y, w, h in placed]
    seen = live and bar + [(name, panel, x, y + BAR, w, h) for name, panel, x, y, w, h in live]

    def first(placed, shown):
        return row("", grid([(name, x, y, w, h) for name, _, x, y, w, h in placed]), shown)

    on_live = when("clock_mode", "equals", "observed")
    firsts = (
        [
            first(
                placed,
                all_of(when("twin", "notEquals", ""), when("clock_mode", "notEquals", "observed")),
            ),
            first(seen, on_live),
        ]
        if live
        else [first(placed, any_of(when("twin", "notEquals", ""), on_live))]
    )
    panels = {name: panel for name, panel, *_ in placed + (seen or [])} | STARTING | (panels or {})
    startup = row(
        "",
        START_LAYOUT,
        shown=all_of(when("twin", "equals", ""), when("clock_mode", "notEquals", "observed")),
    )
    return dashboard(uid, title, panels, [startup, *firsts, *rows], [TWIN, CLOCK_MODE, *variables])


# while the twin starts, a row above all: gone once its first window is complete
START_LAYOUT = grid([("start", 0, 0, 24, 28)])
STARTUP = row("", START_LAYOUT, shown=when("twin", "equals", ""))
# the twin's time, empty until its first window is complete (or while the API does not answer)
TWIN = query("twin", status("twin_time"))
CLOCK_MODE = query("clock_mode", status("clock_mode"))
# the top of every screen: the view, then the levers by category
BAR = 4
LEVERS = {
    "lever-datacenter": group(
        "Datacenter",
        [("Hosts", [HOSTS]), ("Scheduler", [SCHEDULER])],
        link=("Infrastructure →", "opendt-topology"),
        replay=["Hosts"],
    ),
    # the in-vitro datacenter itself: a worker cordoned or uncordoned, one at a time
    "lever-workers": scaler(),
    "lever-grid": group("Grid", [("CO₂ zone", [ZONE])], replay=True),
    "lever-twin": group(
        "Twin", [("Speed", [SPEED]), ("Calibration", [CALIBRATION])], power=["Calibration"]
    ),
    "lever-calibrator": group(
        "Self-calibrator",
        [
            ("Range of r", [R_FROM, R_TO]),
            ("Values of r", [R_VALUES]),
            ("MAPE window", [MAPE_WINDOW]),
        ],
        # what r is: the exponent of OpenDC's power model, of the CPU utilization u (Fan et al., ISCA 2007)
        note="<small><var>P</var>(<var>u</var>) = <var>P</var><sub>idle</sub> + (<var>P</var><sub>max</sub> − "
        "<var>P</var><sub>idle</sub>)(2<var>u</var> − <var>u</var><sup><var>r</var></sup>)</small>",
        # of the calibrator, and its memory: in the config, not on screen, so a laptop does not run out
        shown=[("Parallel runs", "parallel_simulations")],
        power=True,
    ),
}


def side_by_side(names, x, y, width, height):
    """Panels in one row, as wide each; the last ones take what does not divide."""
    lefts = [x + width * i // len(names) for i in range(len(names) + 1)]
    return [(name, lefts[i], y, lefts[i + 1] - lefts[i], height) for i, name in enumerate(names)]


def top(uid, plots=(), period=True):
    """The view, then the levers, all as wide."""
    levers = [
        (name, LEVERS[name], *place) for name, *place in side_by_side(list(LEVERS), 8, 0, 16, BAR)
    ]
    return [("brand", brand(uid, plots, period), 0, 0, 8, BAR), *levers]


# the rows a fresh screen shows; ☰ Plots shows the others
SHOWN = (
    "Datacenter, observed",
    "Worker usage",
    "Decision maker",
    "Decision maker's recommendations",
    "Performance",
    "Twin accuracy",
    "CPU calibration",
)
# the calibration a twin shows: of the power draw (Twin accuracy) on a replayed workload, of the jobs' CPU profile
# on the in-vitro datacenter, which has no power draw to compare; the API tells which (cpu_calibration)
CPU_ON = query("cpu", status("cpu_calibration"))
CARD = query("calibration_card", status("calibration_card"))
CALIBRATED = {
    "Twin accuracy": when("cpu", "notEquals", "on"),
    "CPU calibration": when("cpu", "equals", "on"),
}
# the rows of the in-vitro datacenter, which a replayed workload has no data for: on a live run only
LIVE = when("clock_mode", "equals", "observed")
LIVE_ROWS = (
    "Datacenter, observed",
    "Worker usage",
    "Decision maker",
    "Decision maker's recommendations",
)
# what shows a row other than its plots: the calibration of the twin, or a live run
RULES = CALIBRATED | dict.fromkeys(LIVE_ROWS, LIVE)
# the CO₂ plots, of the carbon trace a live run does not have: on a replay only
CO2_PLOTS = ("energy-now", "intensity")


def plot_shown(key):
    """A plot shows while not hidden; a CO₂ one, not on a live run."""
    return (
        all_of(picked(key), when("clock_mode", "notEquals", "observed"))
        if key in CO2_PLOTS
        else picked(key)
    )


def listed(title):
    """A plot's title in ☰ Plots, which fills in no variable: Energy per period, Carbon intensity."""
    return title.replace(" (${zone})", "").replace("$period", "period")


# the plots of each row, by their titles, to show or hide
ROW_PLOTS = [
    (title, [(key, listed(plot["title"])) for key, plot in plots.items()])
    for title, plots in ROWS.items()
]

detailed = screen(
    "opendt-overview",
    "OpenDT, dashboard",
    [
        # the top third: what the screen shows and the decisions, the twin now; then the plots
        ("decisions", decisions, 0, 0, 8, 6),  # what the markers on the graphs stand for
        # 6 high: four numbers two by two, also on a 1920-pixel screen
        *[(name, GROUPS[name], *place) for name, *place in side_by_side(list(GROUPS), 8, 0, 16, 6)],
    ],
    # a live run has no carbon trace: no Sustainability numbers
    live=[
        ("decisions", decisions, 0, 0, 8, 6),
        *[
            (name, GROUPS[name], *place)
            for name, *place in side_by_side(
                [g for g in GROUPS if g != "sustainability-group"], 8, 0, 16, 6
            )
        ],
    ],
    rows=[
        # a row shows while one of its plots is not hidden; a calibration's or a live one's, on the twins that have it
        row(
            title,
            auto([(key, plot_shown(key)) for key in plots], len(plots)),
            shown=RULES.get(title, picked(*plots)),
        )
        for title, plots in ROWS.items()
    ],
    panels={key: plot for plots in ROWS.values() for key, plot in plots.items()},
    plots=ROW_PLOTS,
    variables=[
        CPU_ON,
        CARD,
        custom("period", "Interval", PERIODS, current="day"),
        # the hidden plots; "none", so the list is never empty
        custom(
            "hidden",
            "Hidden plots",
            ["none", *(k for p in ROWS.values() for k in p)],
            multi=True,
            current=["none", *(k for row, p in ROWS.items() if row not in SHOWN for k in p)],
        ),
    ],
)

# a live run's datacenter is its cluster's, which dc-vitro sends: shown, not edited
SEEN = copy.deepcopy(datacenter)
for table in SEEN["options"]["tables"]:
    table["addRow"]["enabled"] = table["deleteRow"]["enabled"] = False
    for item in table["items"]:
        item["edit"]["enabled"] = item["newRowEdit"]["enabled"] = False
REPLAY = all_of(when("twin", "notEquals", ""), when("clock_mode", "notEquals", "observed"))
topology = screen(
    "opendt-topology",
    "OpenDT, topology",
    [],
    rows=[
        row("", grid([("datacenter", 0, 0, 24, 6)]), shown=REPLAY),
        row("", grid([("datacenter-seen", 0, 0, 24, 6)]), shown=LIVE),
        row(
            "",
            grid(
                [
                    ("hosts-topology", 0, 0, 9, 10),  # about 3:2, by the racks it shows
                    ("racks", 9, 0, 15, 10),
                    ("cpus", 0, 10, 12, 13),  # the nine shipped CPU prefabs, and a few more
                    ("gpus", 12, 10, 12, 13),
                ]
            ),
            shown=any_of(when("twin", "notEquals", ""), LIVE),
        ),
    ],
    panels={
        "datacenter": datacenter,
        "datacenter-seen": SEEN,
        "hosts-topology": hosts,
        "racks": racks,
        "cpus": cpus,
        "gpus": gpus,
    },
    period=False,
)

# the Tutorial screen, one step at a time, each a row shown at its step: the twin's state on the left, in
# boxes; the step on the right, its question and its plots
TOP = top("opendt-tutorial")
LEFT = [
    ("time-box", 0, 0, 6, 2),
    ("truth-box", 0, 2, 3, 2),
    ("opendt-box", 3, 2, 3, 2),
    ("mape-box", 0, 4, 3, 2),
    ("co2-box", 3, 4, 3, 2),
    (
        "decisions",
        0,
        6,
        6,
        7,
    ),  # what the markers on the step's graphs stand for; down to the step's bottom
]
# the step's height, its question with room for one of its parts (a 2-line solution, under a formula; the twin's state
# beside it), then its plots side by side across the screen: all on a 1080p screen
CARD, PLOTS = 13, 10


def slide(value, step):
    """The row shown while the step variable has this value."""
    plots = side_by_side([f"plot-{key}" for key in step["plots"]], 0, BAR + CARD, 24, PLOTS)
    under = [(name, x, y + BAR, w, h) for name, x, y, w, h in LEFT]
    return row(
        "",
        grid(
            [
                *((name, x, y, w, h) for name, _, x, y, w, h in TOP),
                *under,
                (f"step-{value}", 6, BAR, 18, CARD),
                *plots,
            ]
        ),
        # not on a live run: opening a step sets the twin's hosts and zone
        shown=all_of(
            when("step", "equals", value),
            when("twin", "notEquals", ""),
            when("clock_mode", "notEquals", "observed"),
        ),
    )


tutorial = dashboard(
    "opendt-tutorial",
    "OpenDT, tutorial",
    {name: panel for name, panel, *_ in TOP}
    | BOXES
    | {"decisions": decisions}
    | {f"step-{value}": card for value, _, card in steps.SLIDES}
    | {f"plot-{key}": steps.PLOTS[key] for _, step in steps.ORDER for key in step["plots"]}
    | STARTING,
    [STARTUP, *(slide(value, step) for value, step, _ in steps.SLIDES)],
    [
        TWIN,
        CLOCK_MODE,
        custom("period", "Interval", PERIODS, current="day"),
        custom("step", "Step", [value for value, *_ in steps.SLIDES], current="1"),
    ],
)
