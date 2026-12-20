"""The decision interface of the in-vitro datacenter. Decisions are made automatically, by a decider; the operator
can override them. Every decision, whoever made it, is an `Intent` that the `Executor` applies through the same
rails (scale.py acts on the cluster), and records with who made it and why, for the Decisions log.

A decider plugs in one of two ways:

- in process: `decider: package.module:factory` in the configuration; `factory(config)` returns a `Decider`, which
  dc-vitro calls every `decide_seconds` with an `Observation` (the workers and their jobs, the latest cluster state,
  the automation's status) and which returns an `Intent`, or None to change nothing.
- from outside: a decision-making service reads GET /observation and sends POST /decisions (through OpenDT's API:
  GET /api/scale/observation, POST /api/scale), with its name, its reason, and a request id, so a retry never
  applies a decision twice.

The rails, for automated decisions only (a manual one is the operator's override, and always applies):

- automation paused (PUT /automation, the control panel): refused.
- cooldown: for `cooldown_seconds` after any change, refused, so a decider cannot flap a worker.
- manual hold: for `manual_hold_minutes` after a manual change, refused, so automation does not undo the operator.

A change in a dry run counts as one for the rails: the dry run shows what automation would do. A refused decision,
or one that found no worker to change, changed nothing: it is answered, not recorded."""

import importlib
import json
import logging
import re
import threading
from collections import OrderedDict
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Protocol, runtime_checkable
from urllib.parse import urlparse

from odt_common.config import DcVitroConfig

from dc_vitro import scale
from dc_vitro.kube import run
from dc_vitro.scale import FAILURES, Worker

logger = logging.getLogger(__name__)

AUTOMATIC, MANUAL = "Automatic", "Manual"  # who made a decision, as the Decisions log colours them
ACTIONS = ("down", "up", "reset")
DECIDER = re.compile(r"[\w.:@/-]{1,64}")  # a decider's name, e.g. queue-policy, operator
REMEMBERED = 256  # the request ids kept, to answer a retry with the decisions it already made
MOST_AT_ONCE = 16  # the workers one decision changes at most
# a decider's reason, whole: the decision maker's names every scenario and its share, with the reserve after them
REASON_MOST = 2000


@dataclass(frozen=True)
class Intent:
    """A decision, as a decider makes it: what to do (down, up, or reset), on which worker (None: picked by the
    rules), how many workers (`count`, picked one after the other; one with a named worker or a reset), who made
    it (its name, and Automatic or Manual), why (its own reason, for the log), and a request id (optional), the
    same for a retry."""

    action: str
    decider: str
    by: str = AUTOMATIC
    node: str | None = None
    reason: str | None = None
    request_id: str | None = None
    count: int = 1

    @classmethod
    def parse(cls, body: dict) -> "Intent":
        """An intent from a request's JSON; raises ValueError if it is not one."""
        if not isinstance(body, dict):
            raise ValueError("a decision is a JSON object")
        unknown = body.keys() - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"unknown fields: {sorted(unknown)}")
        intent = cls(**body)
        if intent.action not in ACTIONS:
            raise ValueError("action is down, up, or reset")
        if intent.by not in (AUTOMATIC, MANUAL):
            raise ValueError("by is Automatic or Manual")
        if not isinstance(intent.decider, str) or not DECIDER.fullmatch(intent.decider):
            raise ValueError("decider is a name of 1 to 64 letters, digits, or . : @ / -")
        if intent.node is not None and (
            not isinstance(intent.node, str) or not scale.NAME.fullmatch(intent.node)
        ):
            raise ValueError(f"{intent.node!r} is no node name")
        if intent.node is not None and intent.action == "reset":
            raise ValueError("reset takes no node: it uncordons every Ready but cordoned worker")
        count = intent.count
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= MOST_AT_ONCE:
            raise ValueError(f"count is a whole number of workers from 1 to {MOST_AT_ONCE}")
        if count > 1 and (intent.node is not None or intent.action == "reset"):
            raise ValueError("count is 1 with a named worker, and for a reset")
        for key, most in (("reason", REASON_MOST), ("request_id", 128)):
            value = getattr(intent, key)
            if value is not None and (not isinstance(value, str) or len(value) > most):
                raise ValueError(f"{key} is text of {most} characters at most")
        return intent


@dataclass(frozen=True)
class Observation:
    """What a decider decides from: the workers now (Ready or not, cordoned or not, their jobs), the latest cluster
    state dc-vitro read (jobs waiting and running, workers), and the automation's status (paused, held, cooling
    down, dry run)."""

    time: str
    workers: list[Worker]
    cluster: dict | None
    automation: dict

    def as_dict(self) -> dict:
        return asdict(self)


@runtime_checkable
class Decider(Protocol):
    """An in-process decider: its name, for the log, and a call per observation, an intent or None."""

    name: str

    def __call__(self, observation: Observation) -> Intent | None: ...


def load_decider(spec: str | None, config: DcVitroConfig) -> Decider | None:
    """The decider `package.module:factory` makes from the configuration; None without one. Raises if it cannot be
    loaded or is no decider: a configured decider that does not run would leave the datacenter undecided."""
    if not spec:
        return None
    module, _, factory = spec.partition(":")
    if not factory:
        raise ValueError(f"decider {spec!r} is not 'package.module:factory'")
    decider = getattr(importlib.import_module(module), factory)(config)
    if not isinstance(decider, Decider) or not DECIDER.fullmatch(str(decider.name)):
        raise TypeError(f"{spec} made no decider (a callable with a name): {decider!r}")
    return decider


class Executor:
    """Applies every decision, automated or manual, one at a time (so two never pick from the same state), through
    the rails; records each change with who made it and why (decisions.jsonl), and keeps the automation's status
    where the API reads it (automation.json)."""

    def __init__(
        self,
        config: DcVitroConfig,
        folder: Path,
        decider: str | None = None,
        run: scale.Run = run,
        now: scale.Now = lambda: datetime.now(UTC),
    ):
        self.config, self.folder, self.decider, self.run, self.now = (
            config,
            folder,
            decider,
            run,
            now,
        )
        self.lock = threading.Lock()
        self.enabled = config.automation
        self.held_until: datetime | None = None  # after a manual change
        self.cooling_until: datetime | None = None  # after any change
        self.cluster: dict | None = None
        self.answered: OrderedDict[str, list[dict]] = OrderedDict()
        self.load()
        self.save()

    def load(self) -> None:
        """The rails as this run's dc-vitro left them (automation.json), so a restart keeps automation paused,
        held, or cooling down; none for a new run, or a file that is not whole."""
        path = self.folder / "automation.json"
        try:
            saved = json.loads(path.read_text())
            enabled = saved["enabled"]
            held, cooling = (
                saved.get(key) and datetime.fromisoformat(saved[key])
                for key in ("held_until", "cooling_until")
            )
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return
        if isinstance(enabled, bool):
            self.enabled = enabled
        self.held_until, self.cooling_until = held or None, cooling or None

    def observed(self, cluster: dict) -> None:
        """The latest cluster state dc-vitro read, for the next observation."""
        self.cluster = cluster

    def status(self) -> dict:
        """Whether automated decisions apply now, and if not, until when not."""
        now = self.now()
        held = self.held_until if self.held_until and self.held_until > now else None
        cooling = self.cooling_until if self.cooling_until and self.cooling_until > now else None
        return {
            "enabled": self.enabled,
            "decider": self.decider,
            "held_until": held and held.isoformat(),
            "cooling_until": cooling and cooling.isoformat(),
            "dry_run": self.config.dry_run,
            "manual_hold_minutes": self.config.manual_hold_minutes,
            "cooldown_seconds": self.config.cooldown_seconds,
        }

    def waiting(self) -> str | None:
        """Why an automated decision would be refused now; None if it would apply."""
        status = self.status()
        if not status["enabled"]:
            return "automation is paused"
        if status["held_until"]:
            return f"held after a manual change until {status['held_until']}"
        if status["cooling_until"]:
            return f"cooling down after a change until {status['cooling_until']}"
        return None

    def observe(self) -> Observation:
        """The observation a decider decides from; raises if kubectl fails."""
        workers = scale.poll(self.config, self.run)
        return Observation(self.now().isoformat(), workers, self.cluster, self.status())

    def automate(self, enabled: bool) -> dict:
        """Pause or resume automated decisions; the status."""
        with self.lock:
            self.enabled = enabled
            logger.info(f"Automation {'resumed' if enabled else 'paused'}")
            self.save()
            return self.status()

    def submit(self, intent: Intent) -> list[dict]:
        """Apply a decision: the decisions it made, each with who made it and why (a reset, or a `count` of
        more than one, one per worker; the rails see them as one change, with one cooldown after them). Refused
        by a rail, it is one decision with no node and the rail in `refused`. A request id answered before gets
        the same answer, and nothing is applied again."""
        with self.lock:
            if intent.request_id in self.answered:
                return self.answered[intent.request_id]
            refused = self.waiting() if intent.by == AUTOMATIC else None
            if refused:
                logger.info(f"Refused {intent.action} by {intent.decider}: {refused}")
                action = scale.DIRECTIONS.get(intent.action, "uncordon")
                decisions = [scale.decision(self.config, intent.action, action, self.now, refused)]
            elif intent.action == "reset":
                decisions = scale.reset(self.config, self.run, self.now)
            else:
                decisions = []
                # one worker after the other, each picked from the cluster as the one before left it; no more
                # once there is none to change, or one failed
                while len(decisions) < intent.count:
                    decided = scale.decide(
                        self.config, intent.action, intent.node, self.run, self.now
                    )
                    decisions.append(decided)
                    if decided["node"] is None or decided["error"]:
                        break
                    if self.config.dry_run and intent.count > 1:
                        # nothing changed: the next poll would pick the same worker again
                        decisions += self.dry_run_rest(intent, decided, intent.count - 1)
                        break
            made = {
                "by": intent.by,
                "decider": intent.decider,
                "cause": intent.reason,  # the decider's: why to scale; `reason`, why this worker
                "request_id": intent.request_id,
                "refused": refused,
            }
            decisions = [decision | made for decision in decisions]
            # a change kubectl ran (also when reading the node after it failed), or a dry run's
            if any(d["node"] and (d["executed"] or not d["error"]) for d in decisions):
                now = self.now()
                self.cooling_until = now + timedelta(seconds=self.config.cooldown_seconds)
                if intent.by == MANUAL:
                    self.held_until = now + timedelta(minutes=self.config.manual_hold_minutes)
            for decision in decisions:
                if decision["node"] or decision["error"]:  # what changed, or failed to
                    record(self.folder / "decisions.jsonl", decision)
            if intent.request_id:
                self.answered[intent.request_id] = decisions
                while len(self.answered) > REMEMBERED:
                    self.answered.popitem(last=False)
            self.save()
            return decisions

    def dry_run_rest(self, intent: Intent, first: dict, more: int) -> list[dict]:
        """In a dry run, the other workers a decision of a `count` would change, as the rules pick them: the
        cluster the first one saw, with the workers picked so far already changed; each only logged."""
        found = [Worker(**w) for w in first["workers"]]
        made = []
        for _ in range(more):
            changed = {d["node"] for d in [first, *made]}
            schedulable = intent.action == "up"
            now_seen = [
                replace(w, schedulable=schedulable) if w.name in changed else w for w in found
            ]
            worker, reason = scale.pick(now_seen, intent.action)
            if worker is None:
                break
            action = scale.DIRECTIONS[intent.action]
            logger.info(f"Dry run, scale {intent.action}: {action} {worker.name} ({reason})")
            made.append(
                scale.decision(
                    self.config, intent.action, action, self.now, reason, worker, now_seen
                )
            )
        return made

    def save(self) -> None:
        """The automation's status, where the API reads it; written aside first, so it is always whole."""
        path = self.folder / "automation.json"
        aside = path.with_suffix(".tmp")
        aside.write_text(json.dumps(self.status()))
        aside.replace(path)


def record(path: Path, decision: dict) -> None:
    with path.open("a") as file:
        file.write(json.dumps(decision) + "\n")


def automate(executor: Executor, decider: Decider) -> list[dict]:
    """One round of the in-process decider: observe, ask it, apply its intent as its own (Automatic, by its name).
    Nothing while automated decisions would be refused; a decider that fails is logged, never stops dc-vitro."""
    if executor.waiting():
        return []
    try:
        observation = executor.observe()
    except FAILURES as error:
        logger.warning(f"No observation for {decider.name}: {scale.failure(error)}")
        return []
    try:
        intent = decider(observation)
    except Exception:
        logger.exception(f"The decider {decider.name} failed")
        return []
    if intent is None:
        return []
    return executor.submit(replace(intent, by=AUTOMATIC, decider=decider.name))


def serve(executor: Executor, port: int | None = None) -> ThreadingHTTPServer:
    """The decision interface over HTTP, for OpenDT's API, in the background:

    - GET /observation: what a decider decides from.
    - GET /workers: the workers now.
    - POST /decisions: an intent (JSON); the decisions it made. 422 if it is no intent, 502 with the decisions if
      kubectl failed.
    - GET /automation, PUT /automation {"enabled": true|false}: the automation's status; pause or resume it."""

    class Handler(BaseHTTPRequestHandler):
        def answer(self, code: int, body) -> None:
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def body(self):
            return json.loads(
                self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}"
            )

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/automation":
                return self.answer(200, executor.status())
            if path not in ("/observation", "/workers"):
                return self.answer(404, {"detail": "Not found"})
            try:
                observation = executor.observe().as_dict()
            except FAILURES as error:
                return self.answer(502, {"detail": f"kubectl failed: {scale.failure(error)}"})
            self.answer(200, observation if path == "/observation" else observation["workers"])

        def do_PUT(self) -> None:
            if urlparse(self.path).path != "/automation":
                return self.answer(404, {"detail": "Not found"})
            try:
                enabled = self.body()["enabled"]
                if not isinstance(enabled, bool):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                return self.answer(422, {"detail": 'the body is {"enabled": true} or false'})
            self.answer(200, executor.automate(enabled))

        def do_POST(self) -> None:
            if urlparse(self.path).path != "/decisions":
                return self.answer(404, {"detail": "Not found"})
            try:
                intent = Intent.parse(self.body())
            except (ValueError, TypeError) as error:
                return self.answer(422, {"detail": str(error)})
            decisions = executor.submit(intent)
            errors = [
                f"{d['action']} {d['node'] or ''}: {d['error']}" for d in decisions if d["error"]
            ]
            if errors:
                detail = "kubectl failed: " + "; ".join(errors)
                return self.answer(502, {"detail": detail, "decisions": decisions})
            self.answer(200, decisions)

        def log_message(self, *_) -> None:  # the decisions log themselves
            pass

    port = port if port is not None else urlparse(executor.config.control_url).port or 8080
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
