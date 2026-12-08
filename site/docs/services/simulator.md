---
sidebar_position: 2
---

# simulator

Core simulation engine that consumes workload data and produces power predictions using OpenDC.

## Purpose

The simulator runs OpenDC twice per window of operation, at once: on the tasks so far, up to an hour past the window
(power, hosts, and services), and on the whole tasks (the jobs' finish times); see [Windowing](/docs/concepts/windowing).
It reads the tasks from `dc.workload`, the topology from `dc.topology` and `sim.topology`, and the scheduler from
`sys.config`. From the next window, it runs the last topology on `sim.topology` (from the dashboard, the API, or the
calibrator), else the workload's.

## OpenDC Integration

The simulator invokes the OpenDC binary for power calculations:

```
opendc/bin/OpenDCExperimentRunner/bin/OpenDCExperimentRunner --experiment-path ...
```

It is called by `libs/common/odt_common/odc_runner/runner.py`, with a timeout of 120 s per run.

### Input Files

Created for each window, in `run_<N>/input/`:

- `topology.json` - Datacenter topology
- `experiment.json` and `now/` (`tasks.parquet`, `fragments.parquet`) - The tasks up to an hour past the window
- `future.json` and `future/` - The whole tasks

### Output Files

OpenDC exports `powerSource`, `host`, and `service` into `output/now/`, and `task` into `output/future/`, every 150 s.
The simulator parses `powerSource.parquet` (power consumption over time); the API reads the others for the screens.

## Output

Results are written to `data/<RUN_ID>/simulator/`:

```
simulator/
├── agg_results.parquet
└── opendc/
    └── run_<N>/
        ├── input/
        ├── output/
        └── metadata.json
```

`metadata.json` is written last: a run without it is still running, or failed.

### agg_results.parquet

| Column | Description |
|--------|-------------|
| timestamp | Simulation timestamp |
| run_number | The window's OpenDC run |
| power_draw | Predicted power in Watts |
| energy_usage | Predicted energy in Joules |
| carbon_intensity | Grid carbon intensity |
| carbon_emission | Predicted carbon emission |
| cached | Whether the run was copied from the previous window |

## Decision maker

With `decide_seconds`, the simulator also follows `dc.status`, the cluster states of the in-vitro datacenter, and
every `decide_seconds` it simulates, from the latest state, what the next minutes look like with the workers that take
jobs now (same), with one, two or three more (up, up+2, up+3), and with one fewer (down). It recommends the fewest
workers that still meet the adaptation goal: at least 95 % of the jobs have their result within 120 s of their
submission, the time they wait for a worker included. A scenario counts as meeting it at 97 %, a margin for what the
forecast gets wrong. What it aims for and how it looks ahead is its policy, `decision` (below).

- **The same jobs for every scenario:** those running (for the time they are estimated to still run), those waiting
  (in the queue order, below), and those forecast to arrive.
- **The horizon:** how far ahead the scenarios look, as far as the situation needs (`horizon: dynamic`, 2 to 10
  minutes). Under a load the workers taking jobs do not keep up with, the queue's waits grow: until they pass the
  goal, and a quarter of that time and a bin more, so that the scenarios show it. A short horizon would see a load
  that cannot last as one that meets the goal: on node9, at 4.1 workers' load on 3 workers, 2 minutes ahead still
  looked like 100 % within the goal. With a queue the workers keep up with: until it drains. Else 2 minutes. The
  load is that of the jobs expected over the next 2 minutes, each holding a worker for its run time and the time
  between two jobs. The record has the horizon, why, and the load (`horizon_s`, `horizon_why`, `load_workers`).
- **The forecast:** per kind of job, over the horizon in bins of 30 s. With `forecast: trend`, the level and
  trend of the arrivals per bin over the last 10 minutes (Holt's double exponential smoothing), so a load that rises
  is met before it is there; for the first 2 minutes, while there are fewer than 4 bins, it is flat: the rate of the
  jobs submitted in the last 2 minutes. Jobs come in bursts, not evenly, and a burst is what makes them wait: the
  expected number is planned for at its 80 % quantile as a Poisson count (e.g. 10 jobs where 8 are expected). The
  record has the method, the jobs expected per kind and the jobs forecast (`forecast`, `jobs_forecast`).
- **The queue order:** `fifo`, by submission, as Kubernetes starts pending pods. `deadline` simulates a datacenter
  that starts a job that misses the goal whenever it starts after every job that can still meet it, the forecast ones
  too: a what-if, until the in-vitro datacenter queues its jobs that way.
- **A job's run time:** the median of the last 20 completed jobs of its kind; for a running job, of those that ran
  at least as long as it has so far, less that time.
- **Between two jobs:** a worker starts its next job 3 s after a job's end, the time measured on node9 from one
  container's end to the next one's start with a job waiting. A job holds its worker that much longer than it
  runs; its own time, from its submission to its result, is no longer for it.
- **Which scenarios:** up, up+2, up+3, as long as there are ready, cordoned workers to open, and below 6 workers; down
  only while more than one worker takes jobs and more of them have no job than the reserve keeps idle. With one
  worker taking jobs, or none, there is no down scenario: the last worker that takes jobs is never closed.
- **When no scenario meets the goal:** the one that comes closest (the highest share; of as close ones, the fewest
  workers), never a down. An overloaded datacenter still gets the up that helps most, e.g. up+2 when one more worker
  is not enough; it is sent as one decision of that many workers (`count`), under one cooldown.
- **An idle worker in reserve:** at least the workers busy now and one more, as long as there is one to open, so a job
  that arrives starts at once (`workers_floor` in the record).
- **Down only at a load the workers left keep up with:** a worker that has no job for a moment is not closed for
  that alone. The jobs submitted in the last 2 minutes give the arrival rate; the workers left finish
  workers left / (run time + time between two jobs) jobs a second, and there is a down scenario only if that is at
  least the arrival rate. The record has the workers the arriving jobs keep busy (`workers_needed`).
- **Down only after a wait:** the workers left have kept up with the arriving jobs at every evaluation for at
  least 2 minutes (`kept_up_s` in the record). The wait starts again when they do not keep up, when the load
  rises (more jobs arrived in the last 2 minutes than by the evaluation before), when the number of workers
  taking jobs changes (after a down from 4 to 3, the one from 3 to 2 waits its own 2 minutes), and without data:
  an evaluation was missed (none for more than two intervals), or a kind of job has no run time yet. Only a down
  waits: an up is recommended by the first evaluation that asks for it.
- **What it writes:** each evaluation, with every scenario's share of jobs within the goal, the recommendation and
  the reason, as a line of `data/<run>/simulator/recommendations.jsonl` and in the log; the scenarios' last OpenDC
  runs are in `data/<run>/simulator/decision/`. When no scenario meets the goal, the reason says so, and which one
  comes closest.

Without `decide_url` it only recommends: nothing is cordoned or uncordoned. With it, the simulator sends each up
or down it recommends to the scale API (`POST /api/scale`) as an automated decision of the decider `simulator`, with
the recommendation's reason. The in-vitro datacenter picks the worker and applies the decision, or refuses it by its
rules (automation paused, cooling down after a change, held after a manual one, the last worker); what came of it is
in the simulator's log, in `data/<run>/simulator/applied.jsonl` (by the evaluation's time: `applied` to which workers,
`refused` and why, `unchanged`, or `failed`), and an applied decision in the Decisions log. A same or a none is not
sent. The API serves the evaluations with what came of each (`GET /api/decision`, `GET /api/decision/history`), and
the Dashboard shows them in its Decision maker row.

## Configuration

| Setting | Type | Default | Description |
|---------|------|---------|-------------|
| simulation_frequency_minutes | int | 15 | Window size (5 in `config/default.yaml`, 60 in the experiments) |
| cpu_allocation_ratio | float | none | Share of a host's cores its tasks may take; none: all of them. 0.8 in `config/example.yaml`: a 2-CPU worker whose system pods request ~0.3 CPU fits one 1-CPU job |
| cpu_profiles | map | none | Cores a job uses for as long as it runs, by the kind of job (how its name starts), simulated in place of the CPU samples it came with; the workload on Kafka keeps the samples. `image-batch: 0.9822` in `config/example.yaml`: a 1-CPU job at 2400 MHz gets one fragment of 2357.28 MHz. The value is where it starts: with at least 20 jobs of the kind that completed in the last 10 minutes with a CPU measurement (dc-vitro's `cpu_seconds` and `run_seconds`, a job counted once by its uid), every 5 s at most, their total CPU time over their total run time, for the next jobs |
| decide_seconds | float | none | Seconds between two evaluations of the decision maker; none: off. 30 in `config/example.yaml` |
| decide_url | string | none | The scale API the decision maker's up and down are sent to, e.g. `http://api:8000/api/scale`; none: it only recommends |
| decision.goal_seconds, goal_share | float | 120, 0.95 | The adaptation goal: this share of the jobs within this time |
| decision.plan_share | float | 0.97 | The share a scenario has to reach to count as meeting the goal: a margin; at least goal_share |
| decision.max_workers | int | 6 | The workers the datacenter has |
| decision.max_step_up | int | 3 | Workers opened at once at most (up, up+2, up+3) |
| decision.idle_reserve | int | 1 | Workers taking jobs kept idle: an up to keep them, no down that leaves fewer |
| decision.down_after_seconds | float | 120 | How long the workers left must have kept up before a down |
| decision.forecast | flat, trend | trend | How arrivals are forecast |
| decision.horizon | fixed, dynamic | dynamic | How far ahead: forecast_minutes, or as far as the situation needs |
| decision.min_forecast_minutes, max_forecast_minutes | float | 2, 10 | The least and the most a dynamic horizon looks ahead |
| decision.forecast_minutes, history_minutes, bin_seconds | float | 4, 10, 30 | How far ahead (fixed), from how far back, in what bins |
| decision.forecast_quantile | float | 0.8 | The quantile of the Poisson count planned for; 0.5: about the expected number |
| decision.trend_alpha, trend_beta | float | 0.5, 0.3 | Holt's smoothing of the level and of the trend |
| decision.queue_order | fifo, deadline | fifo | The order waiting jobs start in, as the scenarios simulate it |

## Logs

```bash
make logs-simulator
```
