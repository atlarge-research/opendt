"""The CPU self-calibration, from what the simulator writes in its folder of the run (simulator/calibration.py):
cpu_calibration.json, its latest check; cpu_profile.jsonl, its updates; cpu_jobs.jsonl, the completed jobs, each
with its CPU time as dc-vitro measured it in the job's container and as modeled for it (the profile the job was
simulated with, over the same run time). Nothing without CPU profiles in the config (a replayed workload)."""

import json
from pathlib import Path

import pandas as pd

PROFILE_DIGITS = 4  # as the simulator compares profiles


def lines(path: Path) -> list[dict]:
    """The records of a JSON-lines file; a line still being written, or broken, is left out."""
    if not path.exists():
        return []
    records = []
    for line in path.read_text().splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def calibration(run: Path, profiles: dict[str, float]) -> list[dict]:
    """Per kind with a profile: the profile now, the measurements in the window and when it was checked last,
    at the latest check; the latest update (from → to) and when. Before any check, the configured profile."""
    try:
        checked = json.loads((run / "simulator" / "cpu_calibration.json").read_text())
    except (OSError, ValueError):
        checked = {"checked": None, "profiles": {}}
    updates = lines(run / "simulator" / "cpu_profile.jsonl")
    rows = []
    for kind, configured in profiles.items():
        now = checked["profiles"].get(kind, {"profile": configured, "measurements": 0})
        last = next((u for u in reversed(updates) if u.get("kind") == kind), None)
        rows.append(
            {
                "kind": kind,
                "profile": now["profile"],
                "measurements": now["measurements"],
                "checked": checked["checked"],
                # the latest update, from → to and when (UTC): a check that changed nothing is none
                "update": f"{last['from']:.{PROFILE_DIGITS}f} → {last['to']:.{PROFILE_DIGITS}f} at "
                f"{pd.Timestamp(last['time']).tz_convert('UTC'):%H:%M:%S}"
                if last
                else "None yet",
                "updated": last and last["time"],
            }
        )
    return rows


def profile(
    run: Path, profiles: dict[str, float], start: pd.Timestamp, end: pd.Timestamp
) -> list[dict]:
    """Per kind, its profile from `start` to `end`: the one at `start` (the last update before, else the
    configured one), each update in between, the one at `end`; for a line that steps at each update."""
    updates = lines(run / "simulator" / "cpu_profile.jsonl")
    rows = []
    for kind, configured in profiles.items():
        value = configured
        between = []
        for update in updates:
            if update.get("kind") != kind:
                continue
            time = pd.Timestamp(update["time"])
            if time <= start:
                value = update["to"]
            elif time <= end:
                between.append(
                    {"timestamp": time.isoformat(), "kind": kind, "profile": update["to"]}
                )
        rows += [{"timestamp": start.isoformat(), "kind": kind, "profile": value}, *between]
        rows.append({"timestamp": end.isoformat(), "kind": kind, "profile": rows[-1]["profile"]})
    return rows


def jobs(
    run: Path, start: pd.Timestamp | None, end: pd.Timestamp | None
) -> tuple[dict, list[dict]]:
    """The completed jobs from `start` to `end` (by their completion), each once by its uid, with the
    difference modeled − measured; and their summary: the jobs with both a measured and a modeled CPU time,
    their totals and the difference, and the jobs without a measurement, which count on neither side."""
    rows = {}
    for job in lines(run / "simulator" / "cpu_jobs.jsonl"):
        completed = pd.Timestamp(job["completed"])
        if (start is None or completed >= start) and (end is None or completed <= end):
            # listed again after a restart: the first; its completion as the time of a plot
            rows.setdefault(job["uid"], job | {"timestamp": completed.isoformat()})
    matched = [
        j
        for j in rows.values()
        if j.get("measured_cpu_s") is not None and j.get("modeled_cpu_s") is not None
    ]
    for job in rows.values():
        both = job.get("measured_cpu_s") is not None and job.get("modeled_cpu_s") is not None
        job["difference_cpu_s"] = job["modeled_cpu_s"] - job["measured_cpu_s"] if both else None
    measured = sum(j["measured_cpu_s"] for j in matched)
    modeled = sum(j["modeled_cpu_s"] for j in matched)
    summary = {
        "matched": len(matched),
        "unmeasured": len(rows) - len(matched),
        "measured_cpu_s": measured,
        "modeled_cpu_s": modeled,
        "difference_cpu_s": modeled - measured,
        "difference_pct": (modeled - measured) / measured * 100 if measured else None,
    }
    return summary, sorted(rows.values(), key=lambda j: j["completed"])
