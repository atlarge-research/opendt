#!/usr/bin/env python3
"""OpenDT CLI: starts a run (its folder, configuration, and .env for docker compose) and shows its status."""

import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import typer
import yaml
from odt_common.config import AppConfig
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

app = typer.Typer(
    name="opendt",
    help="OpenDT - Open Digital Twin CLI for datacenter simulation",
    add_completion=False,
)
console = Console()
ROOT = Path(__file__).parent.parent
GRAFANA = ROOT / "services" / "grafana"
RUN_ID_FILE = ROOT / ".run_id"


def windows(folder: Path) -> list[Path]:
    """The OpenDC runs of a service's folder, in order."""
    return sorted(folder.glob("opendc/run_*"), key=lambda run: int(run.name.split("_")[1]))


def load(config: str) -> AppConfig:
    """The configuration, checked as the services check it; a missing or invalid one stops here."""
    config_path = ROOT / config
    if not config_path.exists():
        console.print(f"[red]Error:[/red] Config file not found: {config_path}")
        raise typer.Exit(code=1)
    try:
        return AppConfig.load(config_path)
    except ValueError as error:
        console.print(f"[red]Error:[/red] {config} is not a valid configuration:\n{error}")
        raise typer.Exit(code=1) from error


@app.command()
def check(
    config: str = typer.Option(
        "./config/default.yaml", "--config", "-c", help="Path to configuration file"
    ),
) -> None:
    """Check a configuration as the services do; make up runs it before stopping the twin that runs."""
    load(config)


@app.command()
def init(
    config: str = typer.Option(
        "./config/default.yaml",
        "--config",
        "-c",
        help="Path to configuration file",
    ),
    vitro: bool = typer.Option(
        False,
        "--vitro",
        help="Read the in-vitro datacenter with dc-vitro instead of replaying the workload",
    ),
) -> None:
    """Start a new run: data/<run id>/ with the configuration, its metadata, and the .env docker compose reads;
    the previous run's folder is deleted."""
    console.print()
    console.print(Panel.fit("OpenDT Initialization", style="bold cyan"))
    console.print()

    config_path = ROOT / config
    settings = load(config)

    # the previous run goes, as each keeps gigabytes of OpenDC output; the other folders in data/ stay
    previous = RUN_ID_FILE.read_text().strip() if RUN_ID_FILE.exists() else ""
    if previous:
        shutil.rmtree(ROOT / "data" / previous, ignore_errors=True)

    now = datetime.now(UTC)
    run_id = now.strftime("%Y_%m_%d_%H_%M_%S")
    data_dir = ROOT / "data" / run_id
    data_dir.mkdir(parents=True, exist_ok=True)
    # the services write their results as their containers' users, which need not be the user who
    # starts the twin: each in its own folder, sticky as /tmp. The run's folder itself, with the
    # .env that make reads, stays writable by that user alone.
    for service in ("simulator", "calibrator"):
        (data_dir / service).mkdir(exist_ok=True)
        (data_dir / service).chmod(0o1777)
    if (
        vitro
    ):  # dc-vitro writes as root: without the sticky bit, so the next init can delete what it wrote
        (data_dir / "vitro").mkdir(exist_ok=True)
        (data_dir / "vitro").chmod(0o777)
    config_copy = data_dir / "config.yaml"
    shutil.copy2(config_path, config_copy)
    metadata = {
        "run_id": run_id,
        "config_source": config,
        "invocation_time": now.replace(microsecond=0, tzinfo=None).isoformat(),
    }
    (data_dir / "metadata.json").write_text(json.dumps(metadata, indent=2))
    RUN_ID_FILE.write_text(run_id)

    # a calibrator with settings runs, also when off at the start: the control panel can switch it on
    profiles = ["calibration"] if settings.services.calibrator else []
    profiles.append("vitro" if vitro else "mock")  # the datacenter: the in-vitro one, or replayed
    profile_flag = " ".join(f"--profile {profile}" for profile in profiles)
    workload = settings.workload
    if not (ROOT / "workload" / workload).exists():
        console.print(
            f"[red]Error:[/red] Workload directory not found: {ROOT / 'workload' / workload}"
        )
        raise typer.Exit(code=1)

    # a goal other than tiles.yaml's: the screens built for it, into the run (Grafana reads them there)
    goal = settings.services.simulator.decision
    tiles = yaml.safe_load((GRAFANA / "dashboards" / "tiles.yaml").read_text())["goal"]
    provisioning = "./services/grafana/provisioning"
    if (goal.goal_share, goal.goal_seconds) != (tiles["share"], tiles["seconds"]):
        shutil.copytree(GRAFANA / "provisioning", data_dir / "grafana")
        env = os.environ | {
            "OPENDT_GOAL_SHARE": str(goal.goal_share),
            "OPENDT_GOAL_SECONDS": str(goal.goal_seconds),
        }
        build = [sys.executable, str(GRAFANA / "dashboards" / "build.py")]
        subprocess.run([*build, str(data_dir / "grafana" / "dashboards")], env=env, check=True)
        provisioning = f"./{(data_dir / 'grafana').relative_to(ROOT)}"

    (data_dir / ".env").write_text(
        f"""# OpenDT Run Environment
# Generated by opendt_cli.py - Do not edit manually
RUN_ID={run_id}
CONFIG_PATH=./{config_copy.relative_to(ROOT)}
PROFILE_FLAG="{profile_flag}"
WORKLOAD_PATH=./workload/{workload}
GRAFANA_PROVISIONING={provisioning}
"""
    )

    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_column("Key", style="dim")
    table.add_column("Value")
    table.add_row("Run ID", f"[bold]{run_id}[/bold]")
    table.add_row("Config", str(config_path.relative_to(ROOT)))
    table.add_row("Workload", workload)
    table.add_row("Datacenter", "dc-vitro (in vitro)" if vitro else "dc-mock (replayed)")
    table.add_row("Goal", f"{goal.goal_share:.0%} of the jobs within {goal.goal_seconds:g} s")
    table.add_row("Calibration", "enabled" if settings.calibration_enabled else "disabled")
    table.add_row("Data dir", str(data_dir.relative_to(ROOT)))
    console.print(table)
    console.print()


@app.command()
def status() -> None:
    """Show current run information."""
    console.print()
    console.print(Panel.fit("OpenDT Run Status", style="bold cyan"))
    console.print()

    if not RUN_ID_FILE.exists():
        console.print("[dim]No active run found.[/dim]")
        console.print("Initialize a new run with: [cyan]python scripts/opendt_cli.py init[/cyan]")
        console.print()
        return

    run_id = RUN_ID_FILE.read_text().strip()
    data_dir = ROOT / "data" / run_id
    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_column("Key", style="dim")
    table.add_column("Value")
    table.add_row("Run ID", f"[bold]{run_id}[/bold]")
    table.add_row("Data dir", str(data_dir.relative_to(ROOT)))

    simulated = windows(data_dir / "simulator")
    table.add_row("Simulator runs", str(len(simulated)))
    if simulated and (simulated[-1] / "metadata.json").exists():
        metadata = json.loads((simulated[-1] / "metadata.json").read_text())
        table.add_row("  Latest", simulated[-1].name)
        table.add_row("  Tasks", str(metadata.get("task_count", "-")))
        table.add_row("  Cached", str(metadata.get("cached", False)))
    table.add_row("Calibrator runs", str(len(windows(data_dir / "calibrator"))))

    console.print(table)
    console.print()


@app.command()
def clean() -> None:
    """Remove run ID file (does not delete data directories)."""
    if not RUN_ID_FILE.exists():
        console.print("[dim]No run ID file found.[/dim]")
        console.print()
        return

    run_id = RUN_ID_FILE.read_text().strip()
    RUN_ID_FILE.unlink()
    console.print(f"Removed run ID file (run: {run_id})")
    console.print("[dim]Note: Data directories were not deleted.[/dim]")
    console.print()


if __name__ == "__main__":
    app()
