"""Configuration of OpenDT's services: the YAML file read at the start, and the runtime settings the
control panel changes through Kafka (sys.config); plus the files of a workload."""

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PositiveFloat,
    field_validator,
    model_validator,
)


class Strict(BaseModel):
    """A part of the config file; an unknown key is an error, so a typo fails at the start."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class KafkaTopicConfig(Strict):
    """Configuration for a single Kafka topic."""

    name: str = Field(..., description="The actual topic name")
    partitions: int = Field(default=1, description="Number of partitions", gt=0)
    replication_factor: int = Field(default=1, description="Replication factor", gt=0)
    config: dict[str, str] = Field(
        default_factory=dict, description="Key-value pairs for topic properties"
    )


# the topics the services talk through, by their logical name; a config's kafka.topics replaces them
TOPICS = {
    "workload": {"name": "dc.workload", "config": {"retention.ms": "86400000"}},  # 24 hours
    "power": {"name": "dc.power", "config": {"retention.ms": "3600000"}},  # 1 hour
    # dc-vitro: the in-vitro datacenter's cluster state, per-job resource samples, observer events
    "status": {"name": "dc.status", "config": {"retention.ms": "86400000"}},
    "resource_usage": {"name": "dc.resource_usage", "config": {"retention.ms": "86400000"}},
    "events": {"name": "dc.events", "config": {"retention.ms": "86400000"}},
    # compacted: the latest topology, kept at least an hour
    "topology": {
        "name": "dc.topology",
        "config": {"cleanup.policy": "compact", "min.compaction.lag.ms": "3600000"},
    },
    "system": {"name": "sys.config", "config": {"cleanup.policy": "compact"}},
    "sim_topology": {
        "name": "sim.topology",
        "config": {"cleanup.policy": "compact", "min.compaction.lag.ms": "0"},
    },
}


class KafkaConfig(Strict):
    """Kafka infrastructure configuration."""

    topics: dict[str, KafkaTopicConfig] = Field(
        default_factory=lambda: {key: KafkaTopicConfig(**topic) for key, topic in TOPICS.items()},
        description="Topic configurations keyed by logical name",
    )


class GlobalConfig(Strict):
    """Global configuration parameters."""

    speed_factor: float = Field(
        default=10.0, description="Simulation speed: 1.0 = realtime, -1 = max speed, >1 = faster"
    )
    calibration_enabled: bool = Field(default=False, description="Enable power model calibration")

    @field_validator("speed_factor")
    @classmethod
    def validate_speed_factor(cls, v: float) -> float:
        """Validate speed factor is either -1 or positive."""
        if v != -1 and v <= 0:
            raise ValueError("speed_factor must be positive or -1 (max speed)")
        return v


class DcMockConfig(Strict):
    """DC-Mock service configuration."""

    workload: str = Field(..., description="Workload name (e.g., 'SURF')")
    heartbeat_frequency_minutes: int = Field(
        default=1,
        description="Frequency in simulation minutes for workload heartbeat messages",
        gt=0,
    )


class DcVitroConfig(Strict):
    """DC-Vitro service configuration: where the in-vitro datacenter's observer files are."""

    ssh: list[str] = Field(
        default_factory=list,
        description="Command reaching the host that has kubectl, e.g. ['ssh', '-i', KEY, HOST]; "
        "empty runs kubectl where dc-vitro runs",
    )
    namespace: str = Field(default="fns-demo", description="Namespace of the observer's pod")
    pod: str = Field(default="deployment/image-batch-adapter", description="Pod of the observer")
    container: str = Field(default="opendt-observer", description="Container of the observer")
    state_dir: str = Field(default="/var/lib/opendt", description="Folder of the observer's files")
    poll_seconds: float = Field(default=5, description="Seconds between two reads", gt=0)
    api_url: str = Field(
        default="http://api:8000", description="OpenDT's API, which takes the topology"
    )
    cluster: str = Field(default="datacenter", description="Name of the topology's cluster")
    core_speed: float = Field(default=2400, description="MHz of a core of a worker", gt=0)
    idle_power: float = Field(default=100, description="Watts of an idle worker", ge=0)
    max_power: float = Field(default=200, description="Watts of a fully used worker", gt=0)
    history_minutes: float = Field(
        default=0,
        description="How far back dc-vitro starts in the observer's files: 0 = when it starts, "
        "N = N minutes before (their beginning if they are younger), -1 = their beginning",
    )
    # scale decisions, made automatically by a decider (the operator can override): a worker
    # cordoned or uncordoned at a time
    automation: bool = Field(
        default=True,
        description="Automated decisions are applied; the control panel can pause and resume them",
    )
    decider: str | None = Field(
        default=None,
        description="The in-process decider, 'package.module:factory', called every "
        "decide_seconds with an observation; None = none (an external decision-maker can still "
        "decide through the API)",
    )
    decide_seconds: float = Field(
        default=30, description="Seconds between two calls of the in-process decider", gt=0
    )
    cooldown_seconds: float = Field(
        default=60,
        description="After any change, seconds before an automated decision applies",
        ge=0,
    )
    manual_hold_minutes: float = Field(
        default=10,
        description="After a manual change, minutes before an automated decision applies",
        ge=0,
    )
    dry_run: bool = Field(
        default=True,
        description="Scale decisions are only logged and recorded; "
        "false runs kubectl cordon/uncordon",
    )
    control_url: str = Field(
        default="http://dc-vitro:8080",
        description="Where dc-vitro takes scale decisions from the API; it listens on this port",
    )
    jobs_namespace: str | None = Field(
        default=None,
        description="Namespace of the jobs' pods, counted per worker; "
        "None = the observer's namespace",
    )
    jobs_selector: str = Field(
        default="",
        description="Label selector of the jobs' pods, e.g. 'app=image-batch'; empty = all",
    )
    cpu_container: str | None = Field(
        default="classifier",
        description="Container of a job's pod whose CPU time dc-vitro measures, for the simulator's"
        " CPU profiles; None = not measured",
    )

    @field_validator("history_minutes")
    @classmethod
    def validate_history_minutes(cls, v: float) -> float:
        if v != -1 and v < 0:
            raise ValueError("history_minutes must be 0 or more, or -1 (from the beginning)")
        return v


class DecisionPolicy(Strict):
    """What the simulation-based decision maker aims for, how far and how it looks ahead, and how
    boldly it scales (simulator/decision.py); the defaults are node9's."""

    goal_seconds: PositiveFloat = Field(
        default=120,
        description="A job meets the goal with its result within this time of its submission",
    )
    goal_share: float = Field(
        default=0.95,
        description="The share of the jobs that has to meet it (the adaptation goal)",
        gt=0,
        le=1,
    )
    plan_share: float = Field(
        default=0.97,
        description="The share a scenario has to reach to count as meeting the goal: a margin "
        "over goal_share for what the forecast gets wrong",
        gt=0,
        le=1,
    )
    max_workers: int = Field(default=6, description="The workers the datacenter has", gt=0)
    max_step_up: int = Field(
        default=3,
        description="Workers opened at once at most; each up scenario opens one more "
        "(up, up+2, ...)",
        gt=0,
        le=16,  # the most the scale API opens at once (its `count`)
    )
    idle_reserve: int = Field(
        default=1,
        description="Workers taking jobs kept without a job, so a new job starts at once: an up "
        "to keep them, and no down that would leave fewer",
        ge=0,
    )
    down_after_seconds: float = Field(
        default=120,
        description="How long the workers left must have kept up with the arriving jobs, at every "
        "evaluation, before a down",
        ge=0,
    )
    forecast: Literal["flat", "trend"] = Field(
        default="trend",
        description="flat: jobs keep arriving at the rate of the last 2 minutes; trend: the level "
        "and trend of the arrivals per bin over history_minutes (Holt's smoothing), flat until it "
        "has 4 bins",
    )
    horizon: Literal["fixed", "dynamic"] = Field(
        default="dynamic",
        description="fixed: jobs are forecast forecast_minutes ahead; dynamic: as far as the "
        "situation needs, from min_ to max_forecast_minutes: under a load the workers do not keep "
        "up with, until the queue's waits pass the goal (and a little after, so the scenario shows "
        "it); with a queue they keep up with, until it drains; else the least",
    )
    forecast_minutes: PositiveFloat = Field(
        default=4, description="How far ahead jobs are forecast, fixed (rounded to whole bins)"
    )
    min_forecast_minutes: PositiveFloat = Field(
        default=2, description="The least a dynamic horizon looks ahead"
    )
    max_forecast_minutes: PositiveFloat = Field(
        default=10, description="The most a dynamic horizon looks ahead"
    )
    history_minutes: PositiveFloat = Field(
        default=10, description="The arrivals the trend learns from"
    )
    bin_seconds: PositiveFloat = Field(default=30, description="The bins arrivals are counted in")
    forecast_quantile: float = Field(
        default=0.8,
        description="Jobs forecast: this quantile of a Poisson count with the expected number as "
        "its mean, so a burst is planned for; 0.5: about the expected number",
        gt=0,
        lt=1,
    )
    trend_alpha: float = Field(
        default=0.5,
        description="Holt's smoothing of the level: the weight of the latest bin",
        gt=0,
        le=1,
    )
    trend_beta: float = Field(
        default=0.3,
        description="Holt's smoothing of the trend: the weight of the latest change",
        ge=0,
        le=1,
    )
    queue_order: Literal["fifo", "deadline"] = Field(
        default="fifo",
        description="The order the datacenter starts waiting jobs in, as the scenarios simulate "
        "it: fifo, by submission (as Kubernetes does); deadline: a job that misses the goal "
        "whenever it starts waits behind every job that can still meet it, the forecast ones too",
    )

    @model_validator(mode="after")
    def check(self) -> "DecisionPolicy":
        if self.plan_share < self.goal_share:
            raise ValueError("plan_share is the goal's share or more: a margin, not a discount")
        if min(self.forecast_minutes, self.min_forecast_minutes) * 60 < self.bin_seconds:
            raise ValueError("forecast_minutes and min_forecast_minutes are a bin at least")
        if self.min_forecast_minutes > self.max_forecast_minutes:
            raise ValueError("min_forecast_minutes is max_forecast_minutes or less")
        return self


class SimulatorConfig(Strict):
    """Simulator service configuration."""

    simulation_frequency_minutes: int = Field(
        default=15, description="Simulation frequency in minutes (simulated time)", gt=0
    )
    cpu_allocation_ratio: float | None = Field(
        default=None,
        description="Share of a host's cores its tasks may take; none: all of them (OpenDC's 1)",
        gt=0,
    )
    cpu_profiles: dict[str, PositiveFloat] = Field(
        default_factory=dict,
        description="Cores a job uses for as long as it runs, by the kind of job (how its name "
        "starts, e.g. image-batch), simulated in place of the CPU samples it came with; a job of "
        "no listed kind keeps its samples",
    )
    decide_seconds: PositiveFloat | None = Field(
        default=None,
        description="Seconds between two evaluations of the simulation-based decision maker, which "
        "recommends a scale decision for the in-vitro datacenter from its cluster state; none: off",
    )
    decide_url: str | None = Field(
        default=None,
        description="The scale API (e.g. http://api:8000/api/scale) that the decision maker's up "
        "and down recommendations are sent to, as automated decisions of the decider 'simulator' "
        "that the in-vitro datacenter applies or refuses by its rules; none: it only recommends",
    )
    decision: DecisionPolicy = Field(
        default_factory=DecisionPolicy,
        description="What the decision maker aims for, how it forecasts, and how boldly it scales",
    )


class CalibratorConfig(Strict):
    """Calibrator service configuration."""

    calibrated_property: str = Field(
        default="cpuPowerModel.calibrationFactor",
        description="Dot-notation path to topology property to calibrate",
    )
    min_value: float = Field(default=3, description="Lowest value of the property to test", gt=0)
    max_value: float = Field(default=9, description="Highest value of the property to test", gt=0)
    linspace_points: int = Field(default=7, description="Number of linspace points to test", gt=1)
    max_parallel_workers: int = Field(
        default=4, description="Maximum number of parallel OpenDC simulations", gt=0
    )
    mape_window_minutes: int = Field(
        default=1440,  # 24 hours in minutes
        description="Rolling time window in minutes for MAPE calculation",
        gt=0,
    )


class ServicesConfig(Strict):
    """Configuration for all services."""

    dc_mock: DcMockConfig = Field(alias="dc-mock")
    dc_vitro: DcVitroConfig = Field(alias="dc-vitro", default_factory=lambda: DcVitroConfig())
    simulator: SimulatorConfig
    calibrator: CalibratorConfig | None = Field(
        None, description="Calibrator config (only required if calibration_enabled=true)"
    )


class WorkloadMetadata(BaseModel):
    """Workload-specific metadata and configuration."""

    name: str = Field(..., description="Workload name")
    description: str | None = Field(default=None, description="Workload description")
    consumption_offset_ms: int = Field(
        default=0, description="Offset in ms to add to consumption timestamps"
    )

    @classmethod
    def load(cls, path: Path) -> "WorkloadMetadata":
        """Load workload metadata from YAML file."""
        if not path.exists():
            # Return default if file doesn't exist
            return cls(name=path.parent.name)

        with open(path) as f:
            data = yaml.safe_load(f)

        # Extract relevant fields
        timestamps = data.get("timestamps", {})
        return cls(
            name=data.get("name", path.parent.name),
            description=data.get("description"),
            consumption_offset_ms=timestamps.get("consumption_offset_ms", 0),
        )


@dataclass
class WorkloadContext:
    """The files of a workload, in its folder (e.g., workload/SURF)."""

    workload_dir: Path

    def __post_init__(self):
        self.consumption_offset_ms = WorkloadMetadata.load(
            self.workload_dir / "workload.yaml"
        ).consumption_offset_ms

    @property
    def tasks_file(self) -> Path:
        return self.workload_dir / "tasks.parquet"

    @property
    def fragments_file(self) -> Path:
        return self.workload_dir / "fragments.parquet"

    @property
    def consumption_file(self) -> Path:
        return self.workload_dir / "consumption.parquet"

    @property
    def topology_file(self) -> Path:
        return self.workload_dir / "topology.json"

    def get_file_status(self) -> dict[str, bool]:
        """Which of the workload's files exist."""
        return {
            "tasks": self.tasks_file.exists(),
            "fragments": self.fragments_file.exists(),
            "consumption": self.consumption_file.exists(),
            "topology": self.topology_file.exists(),
        }


class AppConfig(Strict):
    """Main application configuration."""

    global_config: GlobalConfig = Field(alias="global", default_factory=lambda: GlobalConfig())
    services: ServicesConfig
    kafka: KafkaConfig = Field(default_factory=lambda: KafkaConfig())

    @model_validator(mode="after")
    def validate_calibration_config(self) -> "AppConfig":
        """Calibration needs the calibrator's settings."""
        if self.global_config.calibration_enabled and self.services.calibrator is None:
            raise ValueError(
                "Calibration is enabled (global.calibration_enabled=true) but "
                "services.calibrator configuration is missing. Either disable calibration "
                "or provide calibrator configuration."
            )
        return self

    @property
    def workload(self) -> str:
        """Get workload name from dc-mock config."""
        return self.services.dc_mock.workload

    @property
    def calibration_enabled(self) -> bool:
        """Check if calibration is enabled."""
        return self.global_config.calibration_enabled

    @classmethod
    def load(cls, path: str | Path) -> "AppConfig":
        """Load configuration from YAML file."""
        config_path = Path(path)

        if not config_path.exists():
            raise FileNotFoundError(f"Config file not found: {config_path}")

        with open(config_path) as f:
            data = yaml.safe_load(f)

        if not data:
            raise ValueError(f"Empty or invalid YAML in {config_path}")

        return cls(**data)


# the runtime settings on sys.config, by key: the API sends them, the services follow them
SPEED_FACTOR = "global.speed_factor"
SCHEDULER = "simulator.scheduler"
PARALLEL_RUNS = "calibrator.max_parallel_workers"
CALIBRATION = "calibrator.enabled"
CALIBRATION_MIN = "calibrator.min_value"
CALIBRATION_MAX = "calibrator.max_value"
CALIBRATION_POINTS = "calibrator.linspace_points"
MAPE_WINDOW = "calibrator.mape_window_minutes"


class DynamicConfigEvent(BaseModel):
    """Event model for runtime configuration updates via Kafka.

    Published to topic: sys.config

    Example:
        {
            "setting_key": "simulation.speed_factor",
            "new_value": 5.0,
            "timestamp": "2024-01-01T12:00:00Z",
            "source": "api"
        }
    """

    setting_key: str = Field(
        ..., description="Dot-notation path to setting (e.g., 'simulation.speed_factor')"
    )
    new_value: Any = Field(..., description="New value for the setting")
    timestamp: str | None = Field(None, description="ISO timestamp of when the change was made")
    source: str | None = Field(
        None, description="Source of the configuration change (e.g., 'api', 'admin')"
    )


def load_config_from_env(env_var: str = "CONFIG_FILE") -> AppConfig:
    """Load configuration from path specified in environment variable."""
    config_path = os.getenv(env_var)
    if not config_path:
        raise ValueError(f"Environment variable {env_var} not set")

    return AppConfig.load(config_path)
