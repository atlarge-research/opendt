---
sidebar_position: 4
---

# api

REST API for querying simulation data and controlling the running twin.

## Access

| URL | Description |
|-----|-------------|
| http://localhost:3001/docs | API Documentation (Swagger) |
| http://localhost:3001/redoc | API Documentation (ReDoc) |
| http://localhost:3001/health | Health check endpoint |

## Endpoints

### GET /health

Service health status.

### GET /api/power

Query aligned power data from simulation and actual consumption.

**Parameters:**

| Name | Type | Default | Description |
|------|------|---------|-------------|
| interval_seconds | int | 60 | Sampling interval, from 1 to 3,600 |
| start_time | datetime | - | Start time filter (optional) |

**Returns:** Timeseries of `timestamp`, `simulated_power`, `actual_power`

### GET /api/co2_emission

Query carbon emission data based on power draw and grid carbon intensity.

**Parameters:**

| Name | Type | Default | Description |
|------|------|---------|-------------|
| interval_seconds | int | 60 | Sampling interval, from 1 to 3,600 |
| start_time | datetime | - | Start time filter (optional) |

**Returns:** Timeseries of `timestamp`, `carbon_intensity` [gCO2/kWh], `power_draw` [W], and `carbon_emission` [gCO2/h]

### PUT /api/topology

Update the simulated datacenter topology.

Publishes the new topology to the `sim.topology` Kafka topic. The simulator runs it from its next window of operation.

### Endpoints of the Dashboard

The screens in Grafana read and change the twin through these endpoints:

| Method | Path | Description |
|--------|------|-------------|
| GET | /api/progress | While the twin starts: the step it is at and a tip |
| GET | /api/status | The last simulated window's time (`twin_time`), the dashboard clock (`display_time`, with mode `observed` or `simulated`), the topology, and the runtime settings |
| PATCH | /api/control | Change the running twin (fields below) |
| GET | /api/cluster | Hosts, jobs, CPU of the hosts, energy, and CO2, over time (`start`, `end`, `points`) |
| GET | /api/totals | Energy [kWh], CO2 [kg], and embodied CO2 [kg] per period |
| GET | /api/scheduling | Per window: the hours until all jobs submitted so far are done, and the median time in queue |
| GET | /api/jobs | The jobs not done yet, with their predicted start and finish |
| GET | /api/events | Changes of servers, r, carbon zone, and scheduler, for the markers on the graphs |
| GET | /api/arrivals | Jobs submitted per hour |
| GET | /api/accuracy | Per period: the MAPE [%] and the mean error [kW] of OpenDT's power vs. the ground truth, and r |
| GET, POST | /api/hosts | The host groups of the Topology table; POST saves a row (changed, added, or removed) |
| GET | /api/components | The names the Topology tables' lists offer (CPUs, GPUs, racks) |
| GET, POST | /api/prefabs | The prefab CPUs, GPUs, and racks; POST saves a row |
| GET | /api/datacenter | Jobs waiting and running, and workers, over the dashboard's selected `start` and `end`. The relative shortcuts `hours` and `window` use the real clock. `window=hours` selects 6 hours, and `window=day` or `window=week` selects 24 hours |
| GET | /api/goal | How the in-vitro datacenter meets the adaptation goal (below) |
| GET | /api/goal/jobs | Each job the goal counts: a finished one at its completion (wait, run time, turnaround [s]), a late one not done yet at the latest cluster state (its age so far, `late_s`); whether it met the goal (`start`, `end`, `points`) |
| GET | /api/cpu/calibration | Per kind of job with a CPU profile (`simulator.cpu_profiles`): the profile now, the valid measurements of the last 10 minutes, the last check, and the last update (`from → to at` its time); a check that leaves the profile as it was is no update. Nothing without CPU profiles |
| GET | /api/cpu/profile | Per kind, its CPU profile at `start`, at each update, and at `end` (default: the last day) |
| GET | /api/cpu/jobs | The completed jobs (`start`, `end`, by completion), each once by its Kubernetes Job uid, with OpenDC's task id and the observer's: its CPU time measured in its container (`measured_cpu_s`, over `run_s`) and modeled (`modeled_cpu_s`: the profile it was simulated with × `run_s`), and the difference. `summary`: the jobs with both (`matched`), their totals and difference; those without a measurement (`unmeasured`) count on neither side |
| GET | /api/usage | How the in-vitro datacenter's workers are used (below) |
| GET | /api/usage/workers | Each worker: its state and jobs now and since when, its minutes busy and idle so far, and its usage |
| GET | /api/decision | The decision maker's latest evaluation in full, or the one in force at `at` (below) |
| GET | /api/decision/history | A row per evaluation of the decision maker (below) |

### The adaptation goal

`GET /api/goal` tells how the in-vitro datacenter meets the adaptation goal: at least `goal_share` of the jobs have
their result within `goal_seconds` of their submission (the simulator's `decision` policy; 95% within 120 s by
default). It reads the jobs dc-vitro saw finish (`data/<run>/vitro/tasks.jsonl`): a job meets the goal when it
completed with a turnaround under `goal_seconds`; a failed job misses it. A job not done yet that is already older
than `goal_seconds` has missed it too: it is late. It counts as a miss at the latest cluster state (dc-vitro's
`unfinished.json`), with its age so far as its turnaround, until it is done and counts at its completion instead. A job
not done yet and not late is not counted: it may still meet the goal. The answer has two parts:

- `summary`: over every job so far, and over the last `recent` minutes (10 by default): the jobs, those finished, those
  late and not done yet (`late_unfinished`), those within the goal and missed, their share and whether it meets the
  goal (`met`, `met_recent`), the turnaround's median, p95, and longest, and the mean wait for a worker; and the jobs
  not done now, late or not (`unfinished`).
- `data`: per period of `minutes` (1 by default) from `start` to `end`, by the jobs' completion: the jobs and the
  share within the goal in the period, over the last `recent` minutes up to its end (`share_recent`), and since the
  start (`share_so_far`); the median and p95 turnaround, the mean wait, and the goal's share, for its line.

For a replayed workload (`make up` without `vitro=true`) there are no jobs: `data` is empty and the shares are null.

### Worker usage

`GET /api/usage` tells how the in-vitro datacenter's workers are used, from dc-vitro's `workers.jsonl` (a line
whenever a worker's usage changes). A worker is busy (it takes jobs and has one placed on it, waiting or running),
idle (it takes jobs and has none), draining (cordoned, still finishing a job), cordoned, or not ready. The usage is the
share of the workers taking jobs that are busy, weighted by time.

- `summary`: the workers in each state now (`busy`, `idle`, `draining`, `cordoned`, `not_ready`, and `taking`), the
  usage now, over the last `recent` minutes and so far, and the worker-minutes taking jobs, busy, and idle so far.
- `data`: per period of `minutes` (1 by default) from `start` to `end`, the mean workers in each state, those taking
  jobs, and the usage.

### The decision maker

`GET /api/decision` answers the decision maker's latest evaluation (or the one in force at `at`):

- `summary`: what it saw (the workers taking jobs, the jobs waiting, running, arrived in the last 2 minutes, and
  forecast; the load in workers, the horizon and why that far, the run time per kind of job), what it recommended
  (`recommended`, e.g. `up+2`; `decision`, e.g. `up+2: 3 → 5 workers`) and its `reason`, what came of it
  (`outcome`, `outcome_detail`, `nodes`), and the goal it plans for (`goal_share`, `plan_share`, `goal_seconds`).
- `data`: its scenarios (down, same, up, up+2, ...), each with its workers, its jobs, the share of them within the
  goal, whether it meets the plan's share, and the recommended one (★).

`GET /api/decision/history` gives a row per evaluation from `start` to `end`, with the same fields as the summary and
each scenario's share in a column of its own (`share_down`, `share_same`, `share_up`, `share_up_2`, `share_up_3`), and
`plan_share`; about `points` of them (1000 by default), counted from the latest. `changes=true` keeps only the
evaluations that recommended an up or a down, and `limit` only the latest so many. The decision maker evaluates every
30 s, so the same recommendation often comes again (e.g., a down refused while cooling down): with `collapse=true`, a
run of the same decision with the same outcome is one row, the first, with the last one's time (`until`) and how many
they were (`repeats`).

The outcome of an evaluation:

| Outcome | Meaning |
|---------|---------|
| Applied | The workers in `nodes` were cordoned or uncordoned (in a dry run, only logged) |
| Refused | dc-vitro refused it by a rail: automation paused, cooling down after a change, held after a manual one |
| Unchanged | There was no worker to change (e.g., the last one that takes jobs is never cordoned) |
| Failed | The scale API failed or did not answer, or kubectl failed |
| Kept | The same: no change needed |
| Recommended | Only recommended: the simulator has no `decide_url` |
| Sent | Sent, with no outcome recorded yet |
| None | No recommendation (e.g., no run time known yet for a kind of job) |

`PATCH /api/control` takes any of these fields; the fields left out stay as they are:

| Field | Description |
|-------|-------------|
| hosts | Hosts of the first host group |
| carbon_zone | Carbon zone of the power source (NL, DE, PL, RO) |
| scheduler | OpenDC's placement scheduler (e.g., Mem, CoreMem, ActiveServers) |
| speed_factor | Replay speed (above 0, or -1 for maximum) |
| parallel_simulations | Parallel runs of the calibrator |
| calibration | Calibration on or off |
| calibration_min, calibration_max | The range of r the calibrator tries |
| calibration_points | Number of values of r in that range (2 or more) |
| mape_window | Minutes of power the MAPE is computed over |

## Data Sources

The API reads from:

- `data/<RUN_ID>/simulator/agg_results.parquet` - Simulation results
- `data/<RUN_ID>/simulator/opendc/run_<N>/` - The OpenDC output of each window of operation (the screens)
- `workload/<WORKLOAD>/consumption.parquet` - Actual power data
- `workload/<WORKLOAD>/tasks.parquet` - The first submission time, which places the actual power in time
- `data/<RUN_ID>/vitro/` - The in-vitro datacenter, as dc-vitro writes it: `observed.jsonl` (cluster states),
  `workers.jsonl` (each worker's usage), `tasks.jsonl` (finished jobs), `unfinished.json` (the jobs not done yet),
  `decisions.jsonl` (scale decisions), `automation.json`
- `data/<RUN_ID>/simulator/recommendations.jsonl`, `applied.jsonl` - The decision maker's evaluations, and what came
  of each up or down it sent
- `data/prefabs.json` - The prefabs as edited (without it, the shipped `services/api/api/prefabs.yaml`)

## Logs

```bash
make logs-api
```
