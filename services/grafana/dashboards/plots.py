"""What each plot shows, one definition per plot, from the API's endpoints."""

import re
from pathlib import Path

import yaml
from form import script
from panels import (
    ACCURACY,
    API,
    BARS,
    BLUE,
    BROWSER_API,
    CLUSTER,
    CO2,
    DASHED,
    DECIDED,
    GREEN,
    GREY,
    ORANGE,
    POWER,
    RANGE,
    RED,
    STATUS,
    TIME,
    YELLOW,
    editable,
    organize,
    override,
    stat,
    table,
    target,
    text,
    thresholds,
    tile,
    timeseries,
    units,
)

SCHEDULING, TOTALS = f"{API}/api/scheduling", f"{API}/api/totals?period=$period"
EVENTS = f"{API}/api/events?markers=on"
# what tiles.yaml sets: the tiles of a share, and the (i) of each panel
CONFIG = yaml.safe_load((Path(__file__).parent / "tiles.yaml").read_text())
NOW = f"{CLUSTER}?points=1"  # the latest sample, for the tiles and boxes
# the power draw, from the API's W to kW
WATTS = [("actual_power", "actual_power"), ("simulated_power", "simulated_power")]
KW = [("actual_power/1000", "Ground truth"), ("simulated_power/1000", "OpenDT")]

# the Tutorial screen's boxes, one value each, in the colour of its line in the plots
BOXES = {
    "time-box": tile(
        "Simulated time",
        STATUS,
        "twin_time",
        "timestamp",
        root="",
        unit="time:YYYY-MM-DD HH:mm",
        color=BLUE,
    ),
    "truth-box": tile(
        "Ground truth [kW]", POWER, "actual_power", scale="/1000", decimals=1, color=GREY
    ),
    "opendt-box": tile(
        "OpenDT [kW]", POWER, "simulated_power", scale="/1000", decimals=1, color=GREEN
    ),
    # of the power draw, the last 5 minutes; 10% is the community-accepted error rate (question 1.1)
    "mape-box": tile("Real-time MAPE [%]", f"{ACCURACY}?minutes=5", "mape", decimals=1, limit=10),
    "co2-box": tile(
        "CO₂ emissions [kg/h]", CO2, "carbon_emission", scale="/1000", decimals=1, color=ORANGE
    ),
}
power = timeseries(
    "Power draw",
    POWER,
    "Power draw [kW]",
    {"Ground truth": GREY, "OpenDT": GREEN},
    WATTS,
    computed=KW,
    hide=["actual_power", "simulated_power"],
    apart=["Ground truth"],
)
# the carbon intensity of the CO₂ zone the twin runs on now (the screens' variable `zone`)
ZONED = "(${zone}) [gCO₂/kWh]"


def zoned(panel, *names):
    """The panel's carbon intensities, `names`, shown with the zone: Grafana fills a variable in a name it shows,
    not in the name of the API's column."""
    shown = [override(n, displayName=n.replace("[gCO₂/kWh]", ZONED)) for n in names]
    panel["fieldConfig"]["overrides"] += shown
    return panel


co2 = zoned(
    timeseries(
        "CO₂ emissions vs. carbon intensity (${zone})",
        CO2,
        "CO₂ emissions [kg/h]",
        {"CO₂ emissions": ORANGE, "Carbon intensity": BLUE},
        [("carbon_emission", "carbon_emission"), ("carbon_intensity", "Carbon intensity")],
        computed=[("carbon_emission/1000", "CO₂ emissions")],
        hide=["carbon_emission"],
        right=("Carbon intensity", f"Carbon intensity {ZONED}"),
        apart=["Carbon intensity"],
    ),
    "Carbon intensity [gCO₂/kWh]",
)
hosts = timeseries(
    "Hosts available vs. in use",
    CLUSTER + RANGE,
    "Hosts",
    {"Available": BLUE, "In use": GREEN},
    [("hosts_up", "Available"), ("hosts_in_use", "In use")],
    unit="locale",
    decimals=0,
    apart=["Available"],
)

# the rows of the Dashboard screen, each plot shown or hidden in ☰ Plots

# the hosts in each CPU-utilization bucket over time, the busiest bucket on top; the key gives each step
BUCKETS = [(f"cpu_{low}_{low + 20}", f"{low}-{low + 20}%") for low in range(80, -1, -20)]
# blues from few hosts to many, the fewest still apart from the dark background
SHADES = {None: "#1d4e89", 50: "#2f74b5", 100: "#5b9bd5", 150: "#9cc3e6", 200: "#deebf7"}
heatmap = {
    "type": "status-history",
    "title": "Hosts per CPU utilization",
    # about 100 samples: with more, a status history draws none
    "targets": [target(CLUSTER + RANGE + "&points=100", [TIME, *BUCKETS])],
    "transformations": [organize([name for _, name in BUCKETS])],
    "fieldConfig": {
        "defaults": {
            "unit": "locale",
            "color": {"mode": "thresholds"},
            "thresholds": {
                "mode": "absolute",
                "steps": [{"value": count, "color": shade} for count, shade in SHADES.items()],
            },
        },
        "overrides": [],
    },
    "options": {
        "showValue": "never",
        "rowHeight": 0.95,
        "colWidth": 1,
        "legend": {"showLegend": True, "displayMode": "list"},
    },
}


def colored(name, colors, **props):
    """A number in the colour of each value of `colors` on ({value: name})."""
    return override(name, **thresholds(colors), **props)


def worded(name, colors, **props):
    """A word in the colour that means it ({word: colour}), e.g. Applied in green."""
    words = {word: {"color": color, "index": i} for i, (word, color) in enumerate(colors.items())}
    return override(name, mappings=[{"type": "value", "options": words}], **props)


def dashed(panel, name, **props):
    """A line of the panel dashed, as a reference (a goal), not data; `props`, more of its own."""
    panel["fieldConfig"]["overrides"].append(
        override(name, custom__lineStyle=DASHED, custom__lineWidth=1, **props)
    )
    return panel


def observed(panel):
    """A plot of the datacenter as observed, not of the twin: the last 24 hours by the real clock, moving on at
    every refresh, whatever time the screen shows the twin at (Week, Day, 6 h). A trend over the observation
    time, as a number: a time series would be drawn over the screen's time, and Grafana keeps a panel's own
    relative time only while the screen's time is relative too, never the twin's fixed one."""
    panel["type"] = "trend"
    panel["options"]["xField"] = "timestamp"
    as_number = {"targetField": "timestamp", "destinationType": "number"}
    panel["transformations"].insert(
        0, {"id": "convertFieldType", "options": {"conversions": [as_number]}}
    )
    time = next(
        o for o in panel["fieldConfig"]["overrides"] if o["matcher"]["options"] == "timestamp"
    )
    time["properties"] = [
        {"id": "custom.axisLabel", "value": "Observed time [UTC]"},
        {"id": "unit", "value": "time:MM-DD HH:mm"},
        {"id": "min", "value": None},
        {"id": "decimals", "value": None},
    ]
    return panel


# the adaptation goal (tiles.yaml): a share of the jobs within a time; green from the share, red under it
GOAL = CONFIG["goal"]
GOAL_SHARE = {0: "red", GOAL["share"]: "green"}
GOAL_TIME = {0: "green", GOAL["seconds"]: "red"}
GOAL_URL = f"{API}/api/goal"
# the CPU self-calibration (api/cpu.py): the profile now, its measurements in the window, its latest check and update
CPU = f"{API}/api/cpu"
CPU_NOW = [
    ("profile", "Profile [cores]"),
    ("measurements", "Measurements, 10 min"),
    ("checked", "Last check", "timestamp"),
    ("update", "Last update", "string"),
]
CPU_UNITS = [
    override("Profile [cores]", decimals=4),
    override("Measurements, 10 min", decimals=0),
    override("Last check", unit="dateTimeAsIsoNoDateIfToday"),
]

DECISION, HISTORY = f"{API}/api/decision", f"{API}/api/decision/history"
USAGE = f"{API}/api/usage"
# a worker's usage, in the colour of what it means: busy is work done, idle is capacity paid for and not used
WORKER_STATES = {
    "busy": GREEN,
    "idle": ORANGE,
    "draining": BLUE,
    "cordoned": GREY,
    "not ready": RED,
}
# what came of a decision maker's evaluation, in the colour of what it means
OUTCOMES = {
    "Applied": GREEN,
    "Kept": BLUE,
    "Recommended": BLUE,
    "Refused": ORANGE,
    "Unchanged": GREY,
    "Sent": GREY,
    "Failed": RED,
    "None": GREY,
}

ROWS = {
    # the in-vitro datacenter itself, as dc-vitro observes it, and the adaptation goal its jobs meet; the rows
    # below are the twin's simulation
    "Datacenter, observed": {
        # six numbers, as each Overview: the goal now and so far, then why (turnaround, wait), then the jobs
        "goal-now": stat(
            "Overview",
            f"{GOAL_URL}?recent=10",
            [
                ("share_recent", "Within goal, 10 min"),
                ("share", "Within goal, so far"),
                ("turnaround_p95_s", "p95 turnaround [s]"),
                ("wait_mean_s", "Mean wait [s]"),
                ("missed", "Jobs missed"),
                ("late_unfinished", "Late, not done"),
            ],
            [
                *(
                    colored(name, GOAL_SHARE, unit="percentunit", decimals=1)
                    for name in ("Within goal, 10 min", "Within goal, so far")
                ),
                colored("p95 turnaround [s]", GOAL_TIME),
                *units("locale", "Jobs missed", decimals=0),
                # a job already past the goal's time that is not done yet: red while there is one
                colored("Late, not done", {0: "green", 1: "red"}, unit="locale", decimals=0),
            ],
            root="summary",
            decimals=0,
        ),
        "goal": dashed(
            timeseries(
                "Jobs within the goal",
                GOAL_URL + RANGE + "&minutes=1&recent=10",
                "Jobs within the goal [%]",
                {"Last 10 min": GREEN, "So far": BLUE, "Goal": RED},
                [
                    ("share_recent", "Last 10 min"),
                    ("share_so_far", "So far"),
                    ("goal_share", "Goal"),
                ],
                unit="percentunit",
                decimals=0,
                apart=["So far"],
            ),
            "Goal",
        ),
        "turnaround": dashed(
            timeseries(
                "Job turnaround vs. goal",
                f"{GOAL_URL}/jobs" + RANGE,
                "Time [s]",
                {"Turnaround": BLUE, "Wait": YELLOW, "Late, not done": ORANGE, "Goal": RED},
                [
                    ("turnaround_s", "Turnaround"),
                    ("wait_s", "Wait"),
                    ("late_s", "Late, not done"),
                    ("goal_seconds", "Goal"),
                ],
                decimals=0,
                drawStyle="points",
                pointSize=6,
            ),
            # the goal a line through the jobs' points
            "Goal [s]",
            custom__drawStyle="line",
        ),
        "observed": observed(
            timeseries(
                "Jobs and workers, observed",
                f"{API}/api/datacenter?hours=24",
                "Jobs, workers",
                {
                    "Jobs waiting": YELLOW,
                    "Jobs running": BLUE,
                    "Workers taking jobs": GREEN,
                    "Workers": GREY,
                },
                [
                    ("jobs_waiting", "Jobs waiting"),
                    ("jobs_running", "Jobs running"),
                    ("workers_taking_jobs", "Workers taking jobs"),
                    ("workers", "Workers"),
                ],
                unit="locale",
                decimals=0,
                apart=["Workers"],
            )
        ),
    },
    # how the in-vitro datacenter's workers are used: capacity paid for (taking jobs) against capacity used (busy)
    "Worker usage": {
        "usage-now": stat(
            "Overview",
            f"{USAGE}?recent=10",
            [
                ("usage_now", "Usage now"),
                ("usage_recent", "Usage, 10 min"),
                ("usage_so_far", "Usage, so far"),
                ("busy", "Busy now"),
                ("idle", "Idle now"),
                ("minutes_idle", "Idle so far [worker-min]"),
            ],
            units("percentunit", "Usage now", "Usage, 10 min", "Usage, so far", decimals=0),
            root="summary",
            unit="locale",
            decimals=0,
        ),
        # the workers taking jobs, stacked: busy and idle; and those cordoned still finishing a job
        "usage": timeseries(
            "Workers busy and idle",
            f"{USAGE}" + RANGE + "&minutes=1",
            "Workers",
            {"Busy": GREEN, "Idle": ORANGE, "Draining": BLUE},
            [("busy", "Busy"), ("idle", "Idle"), ("draining", "Draining")],
            decimals=1,
            fillOpacity=60,
            stacking={"mode": "normal", "group": "A"},
        ),
        "usage-share": timeseries(
            "Worker usage",
            f"{USAGE}" + RANGE + "&minutes=1",
            "Busy of the workers taking jobs [%]",
            {"Usage": GREEN},
            [("usage", "Usage")],
            unit="percentunit",
            decimals=0,
        ),
        "usage-workers": table(
            "Workers",
            f"{USAGE}/workers",
            [
                ("worker", "Worker", "string"),
                ("state", "State", "string"),
                ("jobs", "Jobs"),
                ("since", "Since", "timestamp"),
                ("minutes_busy", "Busy [min]"),
                ("minutes_idle", "Idle [min]"),
                ("usage", "Usage"),
            ],
            [
                worded("State", WORKER_STATES, custom__cellOptions={"type": "color-text"}),
                override("Jobs", decimals=0, custom__width=55),
                override("Since", unit="time:MM-DD HH:mm:ss"),
                *units("locale", "Busy [min]", "Idle [min]", decimals=0),
                override(
                    "Usage",
                    unit="percentunit",
                    decimals=0,
                    min=0,
                    max=1,
                    color={"mode": "fixed", "fixedColor": GREEN},
                    custom__cellOptions={"type": "gauge", "mode": "basic"},
                ),
            ],
        ),
    },
    # the simulation-based decision maker: what it saw, the scenarios it simulated, what it recommended and why,
    # and what came of it on the datacenter
    "Decision maker": {
        "decision-now": stat(
            "Overview",
            DECISION,
            [
                ("recommended", "Recommended", "string"),
                ("outcome", "Outcome", "string"),
                ("workers_taking_jobs", "Workers now"),
                ("recommended_workers", "Workers recommended"),
                ("load_workers", "Load [workers]"),
                ("horizon_s", "Looks ahead [s]"),
            ],
            [
                worded("Outcome", OUTCOMES),
                override("Load [workers]", decimals=1),
            ],
            root="summary",
            unit="locale",
            decimals=0,
        ),
        # the latest evaluation's scenarios: why it recommended what it did
        "scenarios": table(
            "Scenarios of the latest evaluation",
            DECISION,
            [
                ("recommended", "★", "string"),
                ("scenario", "Scenario", "string"),
                ("workers", "Workers"),
                ("jobs", "Jobs"),
                ("within_goal", "Within goal"),
                ("share", "Share within goal"),
                ("meets", "Meets plan", "string"),
            ],
            [
                override("★", custom__width=36),
                override("Scenario", custom__width=80),
                override(
                    "Share within goal",
                    unit="percentunit",
                    decimals=0,
                    min=0,
                    max=1,
                    **thresholds(GOAL_SHARE),
                    custom__cellOptions={"type": "gauge", "mode": "basic"},
                ),
                worded(
                    "Meets plan",
                    {"yes": GREEN, "no": ORANGE},
                    custom__width=90,
                    custom__cellOptions={"type": "color-text"},
                ),
            ],
        ),
        "decision-workers": timeseries(
            "Workers: taking jobs vs. recommended",
            HISTORY + RANGE,
            "Workers",
            {"Taking jobs": GREEN, "Recommended": BLUE, "Load": ORANGE},
            [
                ("workers_taking_jobs", "Taking jobs"),
                ("recommended_workers", "Recommended"),
                ("load_workers", "Load"),
            ],
            decimals=1,
            apart=["Recommended"],
            lineInterpolation="stepAfter",
        ),
        # each scenario's share within the goal at every evaluation: the recommendation follows from them
        "decision-shares": dashed(
            timeseries(
                "Scenarios within the goal",
                HISTORY + RANGE,
                "Jobs within the goal [%]",
                {"Down": YELLOW, "Same": BLUE, "Up": GREEN, "Plan": RED},
                [
                    ("share_down", "Down"),
                    ("share_same", "Same"),
                    ("share_up", "Up"),
                    ("plan_share", "Plan"),
                ],
                unit="percentunit",
                decimals=0,
                lineInterpolation="stepAfter",
            ),
            "Plan",
        ),
    },
    # every up and down the decision maker recommended, latest first, with what came of it and its whole reason:
    # a row of its own, the whole width, for the reasons are long; a run of the same one, one line
    "Decision maker's recommendations": {
        "decision-log": table(
            "Decisions recommended",
            f"{HISTORY}?changes=true&collapse=true&limit=200",
            [
                ("timestamp", "Time", "timestamp"),
                ("until", "Until", "timestamp"),
                ("repeats", "Times"),
                ("decision", "Decision", "string"),
                ("outcome", "Outcome", "string"),
                ("outcome_detail", "Detail", "string"),
                ("reason", "Reason", "string"),
            ],
            [
                *(
                    override(n, unit="time:MM-DD HH:mm:ss", custom__width=125)
                    for n in ("Time", "Until")
                ),
                override("Times", unit="locale", decimals=0, custom__width=60),
                override("Decision", custom__width=170),
                worded(
                    "Outcome",
                    OUTCOMES,
                    custom__width=100,
                    custom__cellOptions={"type": "color-text"},
                ),
                override(
                    "Detail",
                    custom__width=260,
                    custom__cellOptions={"type": "auto", "wrapText": True},
                ),
                # the rest of the width, and as many lines as it takes
                override(
                    "Reason",
                    custom__minWidth=400,
                    custom__cellOptions={"type": "auto", "wrapText": True},
                    custom__inspect=True,
                ),
            ],
            sort="Time",
        ),
    },
    "Performance": {
        "scheduling-now": stat(
            "Overview",
            SCHEDULING,
            [
                ("completion_h", "Total runtime [h]"),
                ("queue_median_min", "Queue time [min]"),
                ("started_in_10_min_pct", "Started in 10 min"),
            ],
            [
                *units("locale", "Jobs waiting", "Jobs running", "Jobs finished", decimals=0),
                override("Started in 10 min", unit="percent", decimals=0),
            ],
            decimals=1,
            more=[
                target(
                    NOW,
                    [
                        ("tasks_pending", "Jobs waiting"),
                        ("tasks_active", "Jobs running"),
                        ("tasks_completed", "Jobs finished"),
                    ],
                )
            ],
        ),
        "completion": timeseries(
            "Total runtime",
            SCHEDULING,
            "Total runtime [h]",
            {"Total runtime": BLUE},
            [("completion_h", "Total runtime")],
        ),
        "queue": timeseries(
            "Time in queue",
            SCHEDULING,
            "Time in queue [min]",
            {"Median": YELLOW},
            [("queue_median_min", "Median")],
        ),
        "jobs": timeseries(
            "Jobs",
            CLUSTER + RANGE,
            "Jobs",
            {"Waiting": YELLOW, "Running": BLUE, "Finished": GREEN},
            [
                ("tasks_pending", "Waiting"),
                ("tasks_active", "Running"),
                ("tasks_completed", "Finished"),
            ],
            unit="locale",
            decimals=0,
            apart=["Running"],
        ),
        "jobs-left": table(
            "Jobs waiting or running",
            f"{API}/api/jobs",
            [("task_id", "Job"), ("state", "State", "string"), ("time_left_h", "Time left [h]")],
            [
                override("Job", unit="none", decimals=0, custom__width=64),  # an id, not a quantity
                override("State", custom__width=80),
                override(
                    "Time left [h]",
                    min=0,
                    fieldMinMax=True,  # the bars scale to the time left only, not to the job ids
                    decimals=1,
                    color={"mode": "fixed", "fixedColor": BLUE},
                    custom__cellOptions={"type": "gauge", "mode": "basic"},
                ),
            ],
        ),
        "arrivals": timeseries(
            "Jobs arriving per hour",
            f"{API}/api/arrivals",
            "Arrivals [jobs/h]",
            {"Arrivals": GREY},
            [("jobs", "Arrivals")],
            unit="locale",
            decimals=0,
            **BARS,
        ),
    },
    "Utilization": {
        "utilization-now": stat(
            "Overview",
            NOW,
            [
                ("cpu_utilization_busy_median", "CPU, busy hosts"),
                ("cpu_utilization", "CPU, all hosts"),
                ("hosts_up", "hosts_up"),
                ("hosts_in_use", "Hosts in use"),
                ("cpu_demand_cores", "CPU demand [cores]"),
                ("cpu_capacity_cores", "CPU capacity [cores]"),
            ],
            units("percentunit", "CPU, busy hosts", "CPU, all hosts", decimals=1),
            unit="locale",
            decimals=0,
            computed=[("hosts_up - hosts_in_use", "Idle hosts")],
            hide=["hosts_up"],
        ),
        "cpu": timeseries(
            "CPU utilization of the hosts",
            CLUSTER + RANGE,
            "CPU utilization [%]",
            {"Busy hosts, median": GREEN, "All hosts, mean": BLUE},
            [
                ("cpu_utilization_busy_median", "Busy hosts, median"),
                ("cpu_utilization", "All hosts, mean"),
            ],
            unit="percentunit",
            apart=["All hosts, mean"],
        ),
        "demand": timeseries(
            "CPU demand vs. capacity",
            CLUSTER + RANGE,
            "CPU [cores]",
            {"Capacity": BLUE, "Demand": GREEN},
            [("cpu_capacity_cores", "Capacity"), ("cpu_demand_cores", "Demand")],
            unit="locale",
            decimals=0,
            apart=["Capacity"],
        ),
        "cpu-hosts": heatmap,
        "idle-hosts": timeseries(
            "Idle hosts",
            CLUSTER + RANGE,
            "Hosts",
            {"Running no job": ORANGE},
            [("hosts_up", "hosts_up"), ("hosts_in_use", "hosts_in_use")],
            unit="locale",
            decimals=0,
            computed=[("hosts_up - hosts_in_use", "Running no job")],
            hide=["hosts_up", "hosts_in_use"],
        ),
    },
    "Sustainability": {
        "energy-now": zoned(
            stat(
                "Overview",
                TOTALS,
                [(c, c) for c in ("energy_kwh", "co2_kg", "embodied_co2_kg")],
                [override("Embodied share", unit="percent")],
                unit="locale",
                decimals=0,
                computed=[
                    ("energy_kwh", "Energy [kWh]"),
                    ("co2_kg", "CO₂ [kg]"),
                    ("embodied_co2_kg", "Embodied CO₂ [kg]"),
                    ("co2_kg + embodied_co2_kg", "CO₂ in total [kg]"),
                    ("co2_kg * 1000 / energy_kwh", "Intensity [gCO₂/kWh]"),  # the period's mean
                    ("embodied_co2_kg * 100 / (co2_kg + embodied_co2_kg)", "Embodied share"),
                ],
                hide=["energy_kwh", "co2_kg", "embodied_co2_kg"],
            ),
            "Intensity [gCO₂/kWh]",
        ),
        "energy": timeseries(
            "Energy per $period",
            TOTALS,
            "Energy [kWh]",
            {"Energy": BLUE},
            [("energy_kwh", "Energy")],
            unit="locale",
            **BARS,
        ),
        "intensity": zoned(
            timeseries(
                "Carbon intensity (${zone})",
                CO2,
                f"Carbon intensity {ZONED}",
                {"Carbon intensity": BLUE},
                [("carbon_intensity", "Carbon intensity")],
            ),
            "Carbon intensity [gCO₂/kWh]",
        ),
        # what the idle hosts cost
        "idle-power": timeseries(
            "Power draw of idle hosts",
            CLUSTER + RANGE,
            "Power draw [kW]",
            {"Idle hosts": ORANGE},
            [("idle_power_kw", "Idle hosts")],
        ),
    },
    "Twin accuracy": {
        # six numbers, as each Overview: the MAPE and the error over 5 minutes, then over the hour
        "accuracy-now": stat(
            "Overview",
            f"{ACCURACY}?minutes=5",
            [("mape", "MAPE, 5 min"), ("error_kw", "Error, 5 min [kW]")],
            [
                *(
                    colored(f"MAPE, {t}", {0: "green", 10: "red"}, unit="percent")
                    for t in ("5 min", "1 h")
                ),
                override("Energy error so far", unit="percent"),
            ],
            more=[
                target(
                    ACCURACY,
                    [
                        ("mape", "MAPE, 1 h"),
                        ("error_kw", "Error, 1 h [kW]"),
                        ("energy_error_pct", "Energy error so far"),
                        ("r", "r"),
                    ],
                )
            ],
            decimals=1,
        ),
        "power": power,
        "mape": timeseries(
            "Power draw MAPE per hour",
            ACCURACY,
            "Power draw MAPE [%]",
            {"MAPE": RED},
            [("mape", "MAPE")],
            **BARS,
        ),
        "r": timeseries(
            "Calibration parameter r",
            ACCURACY,
            "r",
            {"r": BLUE},
            [("r", "r")],
            lineInterpolation="stepAfter",
        ),
        # above 0, OpenDT predicts more power than measured; calibration brings it to 0
        "error": timeseries(
            "Power draw error per hour",
            ACCURACY,
            "Power draw error [kW]",
            {"Error": RED},
            [("error_kw", "Error")],
            signed=True,
            **BARS,
        ),
        "energy-error": timeseries(
            "Energy error so far",
            ACCURACY,
            "Energy error [%]",
            {"Error": RED},
            [("energy_error_pct", "Error")],
            signed=True,
        ),
    },
    # in place of Twin accuracy on the in-vitro datacenter (screens.py): its jobs' CPU profile calibrates itself
    "CPU calibration": {
        "cpu-now": stat(
            "Overview",
            f"{CPU}/calibration",
            CPU_NOW,
            [
                *CPU_UNITS,
                override("Jobs matched", decimals=0),
                override("Modeled − measured", unit="percent", decimals=2),
            ],
            more=[
                target(
                    f"{CPU}/jobs" + RANGE,
                    [
                        ("matched", "Jobs matched"),
                        ("measured_cpu_s", "Measured CPU [s]"),
                        ("modeled_cpu_s", "Modeled CPU seconds"),
                        ("difference_pct", "Modeled − measured"),
                    ],
                )
                | {"root_selector": "summary"}
            ],
            decimals=1,
        ),
        "cpu-profile": timeseries(
            "CPU profile of image-batch",
            f"{CPU}/profile" + RANGE,
            "Profile [cores]",
            {"Profile": BLUE},
            [("profile", "Profile")],
            decimals=4,
            lineInterpolation="stepAfter",
        ),
        "cpu-jobs": timeseries(
            "CPU seconds per job, measured vs. modeled",
            f"{CPU}/jobs" + RANGE,
            "CPU time [s]",
            {"Measured": GREEN, "Modeled CPU seconds": BLUE},
            [("measured_cpu_s", "Measured"), ("modeled_cpu_s", "Modeled CPU seconds")],
            decimals=1,
            drawStyle="points",
            pointSize=6,
        ),
        "cpu-table": table(
            "Jobs, measured vs. modeled CPU",
            f"{CPU}/jobs" + RANGE,
            [
                ("completed", "Completed", "timestamp"),
                ("uid", "Job uid", "string"),
                ("task_id", "OpenDC task"),
                ("observer_task_id", "Observer task"),
                ("run_s", "Run [s]"),
                ("measured_cpu_s", "Measured CPU [s]"),
                ("modeled_cpu_s", "Modeled CPU seconds"),
                ("difference_cpu_s", "Modeled − measured [s]"),
            ],
            [
                *units("none", "OpenDC task", "Observer task", decimals=0),
                *units("none", "Run [s]", "Measured CPU [s]", "Modeled CPU seconds", decimals=2),
                *units("none", "Modeled − measured [s]", decimals=2),
            ],
            sort="Completed",
        ),
    },
}
# a profile moves by thousandths: an axis from 0 would show no step
del ROWS["CPU calibration"]["cpu-profile"]["fieldConfig"]["defaults"]["min"]

# shares, of jobs within the goal: none above all of them
for key, panel in (
    ("Datacenter, observed", "goal"),
    ("Worker usage", "usage-share"),
    ("Decision maker", "decision-shares"),
):
    ROWS[key][panel]["fieldConfig"]["defaults"]["max"] = 1

decisions = table(
    "Decisions",
    EVENTS,
    [("time", "Time", "timestamp"), ("text", "Change", "string"), ("by", "By", "string")],
    [
        override("Time", unit="time:MM-DD HH:mm", custom__width=95),
        # a long change takes two lines
        override(
            "Change", custom__cellOptions={"type": "auto", "wrapText": True}, custom__inspect=True
        ),
        # in the markers' colour: who made it, at a glance
        override(
            "By",
            custom__width=80,
            custom__cellOptions={"type": "color-text"},
            mappings=[
                {
                    "type": "value",
                    "options": {
                        by: {"color": color, "index": i}
                        for i, (by, (_, color)) in enumerate(DECIDED.items())
                    },
                }
            ],
        ),
    ],
    sort="Time",
    header=False,  # time, change, and by whom need no header
)

# the topology screen: the host groups, edited in place, with CPUs and GPUs from the lists or custom

SPECS = [
    ("cores", "Cores"),
    ("ghz", "Core speed [GHz]"),
    ("memory_gb", "Memory [GB]"),
    ("idle_w", "Idle power [W]"),
    ("max_w", "Max power [W]"),
]
# the Topology screen: the datacenter, racks of hosts, and the prefabs of CPUs, GPUs, and racks they come from
LISTS = {part: f"{API}/api/components?part={part}" for part in ("CPU", "GPU", "Rack")}
PREFABS = f"{API}/api/prefabs"
datacenter = editable(
    "Datacenter",
    f"{API}/api/hosts",
    [
        ("kind", "Rack", LISTS["Rack"]),
        ("count", "Hosts", "number"),
        ("cpu", "CPU", LISTS["CPU"]),
        *((field, name, "number") for field, name in SPECS),
        ("gpu", "GPU", LISTS["GPU"]),
        ("gpus", "GPUs per host", "number"),
    ],
    save=f"{API}/api/hosts",
    delete=f"{API}/api/hosts?id=${{payload.id}}&count=0",
)
datacenter["description"] = (
    "The racks the twin runs, with their hosts. Add one with +, picking a rack prefab; edit one "
    "with its pencil: a rack, CPU, or GPU picked from its list brings its numbers. The twin runs a change from its "
    "next window."
)


def prefabs(part, title, columns, info):
    """A table of prefabs, edited in place: a new one is a copy of the first, with the numbers given."""
    panel = editable(
        title,
        f"{PREFABS}?kind={part}",
        [("name", "Name", "string"), *columns],
        save=f"{PREFABS}?kind={part}",
        delete=f"{PREFABS}?kind={part}&id=${{payload.id:percentencode}}&remove=true",
    )
    panel["description"] = (
        f"{info} Edit, add (+), or delete them; your changes are kept across runs."
    )
    return panel


cpus = prefabs(
    "CPU",
    "CPU prefabs",
    [(field, name, "number") for field, name in SPECS if field != "memory_gb"],
    "CPUs to build racks from, with the idle and maximum power of their server.",
)
gpus = prefabs(
    "GPU",
    "GPU prefabs",
    [(field, name, "number") for field, name in SPECS],
    "GPUs to build racks from, with their idle and maximum power.",
)
racks = prefabs(
    "Rack",
    "Rack prefabs",
    [
        ("cpu", "CPU", LISTS["CPU"]),
        ("memory_gb", "Memory [GB]", "number"),
        ("gpu", "GPU", LISTS["GPU"]),
        ("gpus", "GPUs per host", "number"),
        ("hosts", "Hosts", "number"),
    ],
    "Kinds of hosts: a CPU, memory, and GPUs per host, and how many hosts a rack brings to the datacenter (277, "
    "as SURF-SARA, to compare like with like).",
)

# while the twin starts, the whole screen: what it does, Grafana's loading bar (start.js), and a tip
PROGRESS = f"{API}/api/progress"
CARD = """<div class="opendt-start" data-step="{{step}}">
  <div class="doing">{{doing}}</div>
  <div class="tip">{{tip}}</div>
</div>"""
WAITING = """<div class="opendt-start" data-step="1">
  <div class="doing">The services start</div>
</div>"""  # before the API answers
# over the whole screen, in its colour, so the rows under it stay out of sight (start.js)
STYLE = """#opendt-start { position: fixed; inset: 0; z-index: 1000; background: var(--canvas); color: var(--ink);
  display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 18px; }
#opendt-start > div { width: 56%; }
#opendt-start .bar [role="status"] { height: 4px; }
.opendt-start .doing { font-size: 17px; text-transform: uppercase; letter-spacing: 0.04em; text-align: center; }
.opendt-start .tip { position: fixed; bottom: 12%; left: 0; right: 0; text-align: center; opacity: 0.65;
  font-size: 17px; white-space: nowrap; }"""
STARTING = {
    "start": text(
        CARD,
        script(
            "css.js", "grafana.js", "start.js", progress=f"{BROWSER_API}/api/progress", style=STYLE
        ),
        [
            target(
                PROGRESS,
                [("step", "step"), *((k, k, "string") for k in ("doing", "tip"))],
            )
        ],
        WAITING,
    )
    | {"transparent": True},
}


# the top of the Dashboard screen: the twin's numbers now, by category, as the rows under it
SHARES = CONFIG["ratios"].values()
COUNTS = sorted({c for r in SHARES for c in re.findall(r"[a-z_]+", f"{r['part']} {r['whole']}")})
GROUPS = {
    "power-group": stat(
        "Power [kW]",
        POWER,
        WATTS,
        [  # in the colours of their lines
            override("Ground truth", color={"mode": "fixed", "fixedColor": GREY}),
            override("OpenDT", color={"mode": "fixed", "fixedColor": GREEN}),
        ],
        [*KW, ("(simulated_power - actual_power)/1000", "Gap")],
        hide=["actual_power", "simulated_power"],
        decimals=1,
    ),
    "jobs-group": stat(
        "Jobs and hosts",
        NOW,
        [(c, c) for c in COUNTS],
        [colored(r["title"], r["colors"]) for r in SHARES] + units("locale", "Jobs finished"),
        [(f"({r['part']}) / ({r['whole']})", r["title"]) for r in SHARES],
        hide=COUNTS,
        more=[
            target(
                NOW, [("tasks_completed", "Jobs finished"), ("cpu_utilization", "CPU utilization")]
            )
        ],
        unit="percentunit",
        decimals=0,
    ),
    # the energy and the CO₂ of the interval shown, named by it
    "sustainability-group": zoned(
        stat(
            "Sustainability",
            CO2,
            [("carbon_emission", "carbon_emission"), ("carbon_intensity", "carbon_intensity")],
            [
                *units("locale", "Intensity [gCO₂/kWh]", "Energy [kWh]", "CO₂ [kg]", decimals=0),
                override("Energy [kWh]", displayName="Energy this ${period} [kWh]"),
                override("CO₂ [kg]", displayName="CO₂ this ${period} [kg]"),
            ],
            [("carbon_emission/1000", "CO₂ [kg/h]"), ("carbon_intensity", "Intensity [gCO₂/kWh]")],
            hide=["carbon_emission", "carbon_intensity"],
            more=[target(TOTALS, [("energy_kwh", "Energy [kWh]"), ("co2_kg", "CO₂ [kg]")])],
            decimals=1,
        ),
        "Intensity [gCO₂/kWh]",
    ),
    # 10% is the community-accepted error rate (question 1.1). On the in-vitro datacenter, which has no power
    # draw to compare, the CPU self-calibration instead: the API names the card, and gives only its numbers
    "accuracy-group": stat(
        "${calibration_card}",
        f"{ACCURACY}?minutes=5",
        [("mape", "MAPE, 5 min")],
        [
            *(
                colored(f"MAPE, {t}", {0: "green", 10: "red"}, unit="percent")
                for t in ("5 min", "1 h")
            ),
            override("Energy error so far", unit="percent"),
        ],
        more=[
            target(
                ACCURACY,
                [("mape", "MAPE, 1 h"), ("energy_error_pct", "Energy error so far"), ("r", "r")],
            ),
            target(f"{CPU}/calibration", CPU_NOW),
        ],
        decimals=1,
    ),
}
GROUPS["accuracy-group"]["fieldConfig"]["overrides"] += CPU_UNITS
# the (i) of each panel, by its name
PANELS = {
    **{key: plot for plots in ROWS.values() for key, plot in plots.items()},
    "power": power,
    "co2": co2,
    "hosts": hosts,
    "decisions": decisions,
    **BOXES,
    **GROUPS,
}
for name, info in CONFIG["info"].items():
    PANELS[name]["description"] = info
