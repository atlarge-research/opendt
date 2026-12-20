# dc-vitro

The in-vitro datacenter's side of OpenDT: it reads what the datacenter's observer writes (jobs, cluster
state, resource samples, events) and publishes it onto Kafka, and it applies the **scale decisions** on the
datacenter: a worker cordoned (it takes no new jobs; those it runs finish) or uncordoned.

## What it writes

In the run's folder, `data/<run>/vitro/`, for the API (which reads the run's folder, not Kafka):

- `observed.jsonl`: each cluster state, as the Dashboard plots it (the jobs waiting and running, the workers).
- `workers.jsonl`: each worker's usage (busy, idle, draining, cordoned, or not ready, and its jobs), a line whenever one
  of them changes, for the worker usage (`GET /api/usage`).
- `unfinished.json`: the jobs not done yet at the latest cluster state, replaced after each poll; the API counts those
  already past the goal's time as late, missed (`GET /api/goal`).
- `tasks.jsonl`: each finished job, for the adaptation goal (`GET /api/goal`): its name, when it was submitted,
  started (in its container) and completed (as a Job: its result), its wait, run time, and turnaround [s], and how it
  ended (`Complete`, or e.g. `Failed`). A job dc-vitro resends after a restart is written again; the API counts it once.
- `decisions.jsonl`, `automation.json`: the scale decisions, each with its decider's whole reason (up to 2000
  characters), and the automation's status (below).
- `progress.json`: how far it has read, to go on from there after a restart.

## A job's CPU time

The observer's CPU samples see under half of a job's CPU time, so dc-vitro measures it itself (`cpu.py`): when a
job's pod runs, a reader in its container (`cpu_container`, `classifier`) reads the container's CPU counter
(cgroup v1) and the monotonic clock every 0.05 s until the container exits. The CPU time and the run time are of
the same interval, the first reading to the last, less the reader's own CPU time. The job's record goes onto
`dc.workload` with them in its source, `cpu_seconds` and `run_seconds`, found by its `kubernetes_job_uid`; the
simulator calibrates its CPU profiles on them (`services/simulator/simulator/calibration.py`). A job whose
container is still being read waits, with the jobs after it, for a later poll, never the cluster states; after
10 s, or with a measurement that is not valid (fewer than two readings, no run time, a counter that went back),
it goes without one.

### Requirements

The CPU measurement works only when both hold:

- **The workers use cgroup v1.** The reader reads `/sys/fs/cgroup/cpuacct/cpuacct.usage`, which cgroup v2 does
  not have.
- **The job's container (`cpu_container`) has `python3`.** The reader runs in it, through
  `kubectl exec ... -- python3`.

When either is missing, no job gets a measurement, and each job goes onto `dc.workload` without one.

## Decisions

Decisions are made **automatically, by a decider**. The operator can override them from the control panel's
Workers box. Every decision goes through the same executor (`dc_vitro/automation.py`), which applies it on the
cluster (`dc_vitro/scale.py`) and records it, with who made it and why, in `data/<run>/vitro/decisions.jsonl`.
The Decisions log and the graphs' markers show it: blue for a decider's (Automatic), orange for the operator's
(Manual).

### Plugging in a decider

**In process.** Name a factory in the configuration:

```yaml
services:
  dc-vitro:
    decider: my_package.policy:make   # make(config) returns the decider
    decide_seconds: 30
```

The decider has a `name` and is called with an `Observation` every `decide_seconds`. It returns an `Intent`, or
None to change nothing:

```python
from dc_vitro.automation import Intent, Observation


class QueuePolicy:
    name = "queue-policy"

    def __call__(self, observation: Observation) -> Intent | None:
        waiting = (observation.cluster or {}).get("jobs_waiting") or 0
        if waiting and any(not w.schedulable and w.ready for w in observation.workers):
            return Intent("up", self.name, reason=f"{waiting} jobs waiting")
        return None


def make(config):
    return QueuePolicy()
```

**From outside.** A decision-making service uses OpenDT's API (http://localhost:3001/docs):

| Request | What it does |
|---------|--------------|
| `GET /api/scale/observation` | What to decide from: the workers (Ready, cordoned, jobs), the latest cluster state, the automation's status |
| `POST /api/scale` | A decision: `{"action": "down"\|"up"\|"reset", "decider": "<name>", "node": "<optional>", "count": <optional, 1 to 16>, "reason": "<why, up to 2000 characters>", "request_id": "<optional>"}`; `by` is `Automatic` unless it says `Manual`; `count` workers are changed one after the other, under one cooldown (1 with a `node`, and for a reset) |
| `GET /api/scale/automation` | Whether automated decisions apply now, and if not, until when |
| `PUT /api/scale/automation` | `{"enabled": false}` pauses automated decisions, `true` resumes them |
| `GET /api/workers` | The workers now |

Send the same `request_id` again when you retry a decision. dc-vitro then answers with what it already did and
applies nothing a second time (it remembers the last 256 ids until it restarts).

### Rails

Every decision is checked against these rules:

- **Which worker:** only Ready workers, never the control plane. Without a `node`, down picks an idle worker,
  else the one with the fewest jobs; up picks an idle cordoned worker, else any cordoned one.
- **The last worker:** the last worker that takes jobs is never cordoned. Right before a change, dc-vitro reads
  the cluster again; if at most one worker is Ready and not cordoned then, a down is refused (the answer has no
  `node`, and the `reason`), whatever the decider saw when it decided. This holds for automated and manual
  decisions alike, with or without a `node`.
- **Confirmation:** after a change, the node is read again. The record has `confirmed: true` or `false`; it is
  `null` when nothing ran (a dry run). A kubectl failure is recorded with its `error`.
- **Automated decisions only:** they are refused (the answer has `refused` and no `node`, and nothing is
  recorded) in three cases:
  - automation is paused;
  - within `cooldown_seconds` of any change;
  - within `manual_hold_minutes` of a manual change, so automation does not undo the operator.

  A manual decision always applies.
- **Dry run:** `dry_run: true` (the default) only logs the kubectl commands. Its changes still count for the
  cooldown and the hold, so a dry run shows what automation would do.
