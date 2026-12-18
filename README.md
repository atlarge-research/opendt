<a href="https://atlarge-research.github.io/opendt/">
    <img src="logo/logo-128.png" alt="OpenDT logo" title="OpenDT" align="right" height="100" />
</a>

# OpenDT

**Open Digital Twin for Datacenters**

OpenDT is a distributed system that creates a real-time digital twin of datacenter infrastructure. It replays historical workload data through the [OpenDC](https://opendc.org/) simulator to predict power consumption, enabling what-if analysis without touching live hardware.

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Docker](https://img.shields.io/badge/docker-required-blue.svg)](https://www.docker.com/)

## Quick Start

**Prerequisites:** Docker, Docker Compose, Make, Python 3.11+, [uv](https://astral.sh/uv)

```
git clone https://github.com/atlarge-research/opendt
cd opendt
make setup    # Install dependencies
make up       # Start services
```

**Access:**
- **Dashboard:** http://localhost:3000 (Grafana: the Dashboard, Topology, and Tutorial screens)
- **API:** http://localhost:3001 (OpenAPI docs)

![OpenDT Grafana Dashboard](site/src/components/HomepageFeatures/grafana-dashboard.png)
*Real-time dashboard comparing actual vs. simulated power consumption*

**Quick stop:**

```
make down    # Close Docker services
```

## Repository Structure

```
opendt/
├── config/                    # Configuration files
│   ├── default.yaml           # Default configuration
│   └── experiments/           # Experiment-specific configs
├── data/                      # Run outputs (timestamped directories)
├── site/                      # Documentation
├── libs/common/               # Shared library (Pydantic models, utilities)
├── opendc/                    # OpenDC simulator binary
├── reproducibility-capsule/   # Experiment reproduction scripts
├── services/                  # Microservices
│   ├── api/                   # REST API (FastAPI)
│   ├── calibrator/            # Topology calibration service
│   ├── dc-mock/               # Datacenter mock (data replay)
│   ├── grafana/               # Dashboards (built by grafana/dashboards/build.py)
│   ├── kafka-init/            # Kafka topic initialization
│   └── simulator/             # OpenDC simulation engine
├── tutorial/                  # Tutorial notebooks
└── workload/                  # Workload datasets
    └── SURF/                  # SURF datacenter workload
```

## Commands

| Command | Description |
|---------|-------------|
| `make up` | Start all services, replaying the workload (dc-mock) |
| `make up config=path/to/config.yaml` | Start with custom configuration |
| `make up config=path/to/config.yaml vitro=true` | Start reading the in-vitro datacenter (dc-vitro) instead of the replayed workload; see `config/example.yaml` |
| `make down` | Stop all services |
| `make setup` | Install development dependencies |
| `make test` | Run tests |
| `make logs-<service>` | View logs for a service |
| `make shell-<service>` | Open shell in a container |

Run `make help` for the complete list.

## Documentation

| Document | Description |
|----------|-------------|
| [Getting Started](https://atlarge-research.github.io/opendt/docs/category/getting-started) | Installation, configuration, and running experiments |
| [Concepts](https://atlarge-research.github.io/opendt/docs/category/concepts) | Core concepts, data models, and system behavior |
| [Configuration](https://atlarge-research.github.io/opendt/docs/category/configuration) | Configuration file reference |

### Service Documentation

| Service | Description |
|---------|-------------|
| [dc-mock](services/dc-mock/README.md) | Replays historical workload and power data |
| [dc-vitro](services/dc-vitro/README.md) | Reads the in-vitro datacenter, applies its automated scale decisions |
| [simulator](services/simulator/README.md) | Runs OpenDC simulations |
| [calibrator](services/calibrator/README.md) | Calibrates topology parameters |
| [api](services/api/README.md) | REST API for data queries |

### Research

| Document | Description |
|----------|-------------|
| [Reproducibility Capsule](reproducibility-capsule/README.md) | Reproduce paper experiments |
