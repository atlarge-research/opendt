"""How a scale decision acts on the in-vitro datacenter, one worker at a time: down cordons a worker, so it takes
no new jobs (those it runs finish), up uncordons one, reset uncordons every Ready but cordoned one. Who decides is
automation.py's: a decider (automatically), or the operator (overriding). Each decision first polls the cluster as
it is now (kubectl: its nodes, and the jobs' pods on each), then, unless the decider named a worker, picks:

- down: an idle worker that takes jobs; none idle, the one with the fewest jobs. None while at most one worker
  takes jobs (Ready, not cordoned) in that poll, whoever decided and whichever worker it named: the last worker
  that takes jobs is never cordoned.
- up: an idle cordoned worker (its old jobs done); none idle, any cordoned one.

Only workers that are Ready count, never the control plane; a named worker is checked by the same rules. After a
change, the node is read again to confirm it. With `dry_run` (the default) the kubectl command is only logged. A
kubectl failure is part of the decision (its `error`), never raised."""

import json
import logging
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from subprocess import SubprocessError

from odt_common.config import DcVitroConfig

from dc_vitro.kube import kubectl, run

logger = logging.getLogger(__name__)

DIRECTIONS = {"down": "cordon", "up": "uncordon"}
CONTROL_PLANE = ("node-role.kubernetes.io/control-plane", "node-role.kubernetes.io/master")
# a pod is a job on its node from when it is placed there until it is done
UNFINISHED = "status.phase!=Succeeded,status.phase!=Failed"


@dataclass(frozen=True)
class Worker:
    name: str
    ready: bool
    schedulable: bool  # false once cordoned
    jobs: int  # the jobs' pods on it, not done yet


def workers(nodes: dict, pods: dict) -> list[Worker]:
    """The workers of `kubectl get nodes -o json`, by name, with the jobs `kubectl get pods -o json` places on
    each; the control plane is no worker, and a DaemonSet's pod, on every node, is no job."""
    jobs = Counter(
        pod.get("spec", {}).get("nodeName")
        for pod in pods.get("items", [])
        if not any(
            owner.get("kind") == "DaemonSet"
            for owner in pod.get("metadata", {}).get("ownerReferences", [])
        )
    )
    found = []
    for node in nodes.get("items", []):
        meta = node.get("metadata", {})
        if any(role in meta.get("labels", {}) for role in CONTROL_PLANE):
            continue
        conditions = node.get("status", {}).get("conditions", [])
        ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)
        schedulable = not node.get("spec", {}).get("unschedulable", False)
        found.append(Worker(meta["name"], ready, schedulable, jobs[meta["name"]]))
    return sorted(found, key=lambda worker: worker.name)


def counted(jobs: int) -> str:
    return f"{jobs} job" if jobs == 1 else f"{jobs} jobs"


def pick(found: list[Worker], direction: str) -> tuple[Worker | None, str]:
    """The worker to cordon (down) or uncordon (up), and why; None, and why not, if there is none. Of as good
    ones, the first by name, so the same cluster always gives the same pick."""
    found = sorted(found, key=lambda w: w.name)
    if direction == "down":
        taking = [w for w in found if w.ready and w.schedulable]
        if len(taking) <= 1:
            return None, "at least one worker keeps taking jobs"
        idle = [w for w in taking if w.jobs == 0]
        if idle:
            return idle[0], "idle"
        fewest = min(taking, key=lambda w: (w.jobs, w.name))
        return fewest, f"fewest jobs ({fewest.jobs}), none idle; they run to the end"
    cordoned = [w for w in found if w.ready and not w.schedulable]
    if not cordoned:
        return None, "no worker that is ready is cordoned"
    idle = [w for w in cordoned if w.jobs == 0]
    if idle:
        return idle[0], "idle"
    return cordoned[0], f"none idle, still finishing {counted(cordoned[0].jobs)}"


def poll(config: DcVitroConfig, run: Callable[[list[str]], bytes] = run) -> list[Worker]:
    """The workers as the cluster has them now, with their jobs."""
    nodes = json.loads(run(kubectl(config, "get", "nodes", "-o", "json")))
    scope = ["-l", config.jobs_selector] if config.jobs_selector else []
    namespace = config.jobs_namespace or config.namespace
    pods = json.loads(
        run(
            kubectl(
                config, "get", "pods", "-n", namespace, *scope,
                "--field-selector", UNFINISHED, "-o", "json",
            )
        )
    )  # fmt: skip
    return workers(nodes, pods)


NAME = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?")  # a Kubernetes node name
FAILURES = (SubprocessError, OSError, ValueError)  # kubectl failed, timed out, or answered no JSON
Run = Callable[[list[str]], bytes]
Now = Callable[[], datetime]


def target(found: list[Worker], direction: str, name: str) -> tuple[Worker | None, str]:
    """The worker a decider named, to cordon (down) or uncordon (up), and why; None, and why not, if it is
    no worker (unknown, or the control plane), is already so, or (down) at most one worker takes jobs, as for a
    pick. A worker that is not Ready can be named while more do: cordoned, it takes no jobs once it is back."""
    worker = next((w for w in found if w.name == name), None)
    if worker is None:
        return None, f"{name} is no worker"
    if direction == "down" and not worker.schedulable:
        return None, f"{name} is cordoned already"
    if direction == "up" and worker.schedulable:
        return None, f"{name} is not cordoned"
    taking = [w for w in found if w.ready and w.schedulable]
    if direction == "down" and len(taking) <= 1:
        return None, "at least one worker keeps taking jobs"
    if not worker.jobs:
        return worker, "named, idle"
    finish = " (they run to the end)" if direction == "down" else ""
    return worker, f"named, {counted(worker.jobs)}{finish}"


def failure(error: Exception) -> str:
    """What kubectl said when it failed, or the error itself."""
    said = (getattr(error, "stderr", b"") or b"")[-300:].decode(errors="replace").strip()
    return said or str(error) or type(error).__name__


def decision(
    config: DcVitroConfig,
    direction: str,
    action: str,
    now: Now,
    reason: str,
    worker: Worker | None = None,
    found: list[Worker] | None = None,
    node: str | None = None,
) -> dict:
    """A decision as recorded: `executed` once kubectl ran the change; `confirmed` whether the node, read again
    after it, is as decided (None when nothing ran: a dry run, or no worker to change); `error`, what kubectl said
    when it failed."""
    return {
        "time": now().isoformat(),
        "direction": direction,
        "action": action,
        "node": worker.name if worker else node,
        "jobs": worker and worker.jobs,
        "reason": reason,
        "dry_run": config.dry_run,
        "executed": False,
        "confirmed": None,
        "error": None,
        "workers": [asdict(w) for w in found or []],  # what the decision saw
    }


def confirm(config: DcVitroConfig, node: str, action: str, run: Run) -> bool:
    """Whether the node, read again, is cordoned (or not) as the action decided."""
    read = json.loads(run(kubectl(config, "get", "node", node, "-o", "json")))
    return read.get("spec", {}).get("unschedulable", False) == (action == "cordon")


def apply(config: DcVitroConfig, decided: dict, run: Run) -> dict:
    """Run the decision's change and confirm it; in a dry run, only log it. A failure is recorded, not raised."""
    node, action = decided["node"], decided["action"]
    if decided["error"] or node is None:  # nothing to change
        return decided
    command = kubectl(config, action, node)
    if config.dry_run:
        logger.info(f"Dry run, not running: {command}")
        return decided
    try:
        run(command)
        decided["executed"] = True
        decided["confirmed"] = confirm(config, node, action, run)
    except FAILURES as error:
        decided["confirmed"] = False
        decided["error"] = failure(error)
        logger.warning(f"{action} {node} failed: {decided['error']}")
    else:
        if not decided["confirmed"]:
            logger.warning(f"{action} {node} ran, but the node is not {action}ed")
    return decided


def decide(
    config: DcVitroConfig,
    direction: str,
    node: str | None = None,
    run: Run = run,
    now: Now = lambda: datetime.now(UTC),
) -> dict:
    """Poll the cluster, pick a worker (or take the one named), and cordon or uncordon it: the decision, as
    recorded, also when kubectl failed."""
    action = DIRECTIONS[direction]
    try:
        found = poll(config, run)
    except FAILURES as error:
        failed = decision(config, direction, action, now, "could not read the cluster", node=node)
        return failed | {"error": failure(error)}
    worker, reason = target(found, direction, node) if node else pick(found, direction)
    decided = decision(config, direction, action, now, reason, worker, found)
    if worker is None:  # nothing changed; a node named is in the reason
        logger.info(f"Scale {direction}: no worker to {action} ({reason})")
        return decided
    logger.info(f"Scale {direction}: {action} {worker.name} ({reason})")
    return apply(config, decided, run)


def reset(
    config: DcVitroConfig, run: Run = run, now: Now = lambda: datetime.now(UTC)
) -> list[dict]:
    """Uncordon every worker that is Ready but cordoned: a decision each, as recorded; none if there is none. A
    failure to change one does not stop the others; a failure to read the cluster is the one decision."""
    try:
        found = poll(config, run)
    except FAILURES as error:
        failed = decision(config, "reset", "uncordon", now, "could not read the cluster")
        return [failed | {"error": failure(error)}]
    cordoned = [w for w in found if w.ready and not w.schedulable]
    logger.info(f"Reset: uncordon {[w.name for w in cordoned] or 'none'}")
    return [
        apply(config, decision(config, "reset", "uncordon", now, "reset all", w, found), run)
        for w in cordoned
    ]
