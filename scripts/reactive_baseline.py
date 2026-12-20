#!/usr/bin/env python3
"""The reactive baseline: as many workers as the jobs need at 5 jobs a worker, ceil((waiting + running) / 5), at
least 1 and at most the Ready workers, decided every 30 s (the simulator's decide_seconds) through the scale API.
dc-vitro's rails apply the same cooldown to it as to the simulator's decisions. Run it with the simulator's
decide_url off, so the two never decide at once.

    python3 scripts/reactive_baseline.py [--api http://localhost:3001] [--seconds 30] [--per-worker 5]

Standard library only, so it runs on the host of the cluster as it is."""

import argparse
import json
import math
import time
import urllib.request
import uuid
from datetime import datetime, timezone

NAME = "reactive"
UTC = timezone.utc  # noqa: UP017 - node9's system Python is 3.10.


def needed(waiting: int, running: int, available: int, per_worker: int = 5) -> int:
    """The workers the jobs need, at `per_worker` jobs each: 1 at least, the `available` ones at most."""
    return max(1, min(available, math.ceil((waiting + running) / per_worker)))


def decide(observation: dict, per_worker: int = 5) -> dict | None:
    """The decision for one observation (GET /api/scale/observation): up or down by the difference between the
    workers needed and those taking jobs; None when they are as many, or before dc-vitro read a cluster state."""
    cluster = observation.get("cluster")
    if not cluster:
        return None
    ready = [w for w in observation["workers"] if w["ready"]]
    taking = sum(w["schedulable"] for w in ready)
    waiting, running = cluster.get("jobs_waiting") or 0, cluster.get("jobs_running") or 0
    need = needed(waiting, running, len(ready), per_worker)
    if need == taking:
        return None
    return {
        "action": "up" if need > taking else "down",
        "decider": NAME,
        "count": abs(need - taking),
        "reason": f"{waiting} waiting + {running} running jobs at {per_worker} a worker: {need} workers, "
        f"{taking} taking jobs",
        "request_id": str(uuid.uuid4()),
    }


def call(url: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data, {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--api", default="http://localhost:3001")
    parser.add_argument("--seconds", type=float, default=30)
    parser.add_argument("--per-worker", type=int, default=5)
    args = parser.parse_args()
    while True:
        started = time.monotonic()
        try:
            observation = call(f"{args.api}/api/scale/observation")
            decision = decide(observation, args.per_worker)
            if decision:
                answer = call(f"{args.api}/api/scale", decision)
                print(
                    datetime.now(UTC).isoformat(),
                    json.dumps(decision),
                    json.dumps(answer),
                    flush=True,
                )
            elif observation.get("cluster"):
                print(datetime.now(UTC).isoformat(), "observation ok; keeping workers", flush=True)
        except Exception as error:  # a failed round is logged; the next one tries again
            print(datetime.now(UTC).isoformat(), "failed:", repr(error), flush=True)
        time.sleep(max(0.0, args.seconds - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
