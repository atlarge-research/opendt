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
jobs now (same), with one more (up), and with one fewer (down). It recommends the fewest workers that still meet the
adaptation goal: at least 95 % of the jobs have their result within 120 s of their submission, the time they wait for a
worker included.

- **The same jobs for every scenario:** those running (for the time they are estimated to still run), those waiting
  (in the order they were submitted), and those forecast to arrive in the next 2 minutes, at the rate of the jobs
  submitted in the last 2 minutes, evenly spaced.
- **A job's run time:** the median of the last 20 completed jobs of its kind; for a running job, of those that ran
  at least as long as it has so far, less that time.
- **Which scenarios:** up only below 6 workers and with a ready, cordoned worker to open; down only while more than
  one worker takes jobs and one of them has no job. With one worker taking jobs, or none, there is no down scenario:
  the last worker that takes jobs is never closed.
- **What it writes:** each evaluation, with every scenario's share of jobs within the goal, the recommendation and
  the reason, as a line of `data/<run>/simulator/recommendations.jsonl` and in the log; the scenarios' last OpenDC
  runs are in `data/<run>/simulator/decision/`. When no scenario meets the goal, the record says so and recommends
  none.

It only recommends: nothing is cordoned or uncordoned.

## Configuration

| Setting | Type | Default | Description |
|---------|------|---------|-------------|
| simulation_frequency_minutes | int | 15 | Window size (5 in `config/default.yaml`, 60 in the experiments) |
| cpu_allocation_ratio | float | none | Share of a host's cores its tasks may take; none: all of them. 0.8 in `config/node9.yaml`: a 2-CPU worker whose system pods request ~0.3 CPU fits one 1-CPU job |
| cpu_profiles | map | none | Cores a job uses for as long as it runs, by the kind of job (how its name starts), simulated in place of the CPU samples it came with; the workload on Kafka keeps the samples. `image-batch: 0.9822` in `config/node9.yaml`: a 1-CPU job at 2400 MHz gets one fragment of 2357.28 MHz |
| decide_seconds | float | none | Seconds between two evaluations of the decision maker; none: off. 30 in `config/node9.yaml` |

## Logs

```bash
make logs-simulator
```
