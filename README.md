# Why Is This Slow?

[![CI](https://github.com/cygnus25/why-is-this-slow/actions/workflows/ci.yml/badge.svg)](https://github.com/cygnus25/why-is-this-slow/actions/workflows/ci.yml)

A real-time local machine spike profiler built with **FastAPI**, **`psutil`**, and **SQLite** that correlates CPU, single-core saturation, RAM/swap pressure, disk I/O, and network surges with the active foreground app and background process families. Designed to pinpoint transient slowdowns as they happen—without uploading telemetry off your machine.

![Why Is This Slow?: default SpikeDetector thresholds and zero-egress architecture](assets/why-is-this-slow-overview.svg)

## Architecture

```mermaid
flowchart LR
  OS["OS Telemetry (psutil + Win32 Foreground Context)"] --> COL["SystemCollector<br/>CPU, Per-Core, RAM/Swap, Disk, Net, Process Groups"]
  COL --> DET["SpikeDetector<br/>Thresholds + Rolling Baseline + Root-Cause Diagnosis"]
  COL --> DB["TelemetryStore (SQLite WAL)<br/>Bounded Samples & Spike History"]
  DET --> DB
  DB --> API["FastAPI Dashboard & Exporters<br/>/api/live · /api/spikes · /metrics · /api/export/*"]
```

## Key Features

- **Per-Core & Hardware Posture:** Tracks aggregate CPU alongside **peak single-core utilization** (catching single-threaded stalls even at low total CPU), **swap/pagefile pressure**, CPU clock frequency (`MHz`), and battery vs. AC power state.
- **Process-Family Rollups:** Aggregates multi-process apps (browsers, Electron IDEs, build workers) by binary name so `msedge.exe ×6` is ranked accurately instead of being split across worker PIDs, while retaining parent-process (`ppid`) lineage.
- **Rolling Baseline & Dimensional Attribution:** Evaluates both static thresholds and sudden `+delta%` CPU jumps over a 20-sample rolling window with cooldown suppression, attributes the culprit by dominant bottleneck (CPU, disk I/O, memory/swap, or single-core saturation), and generates a plain-English diagnosis.
- **Privacy-First Support Bundles:** Exports Markdown, RFC 4180 CSV, and JSON bundles via HTTP or CLI `--export` with foreground window titles **redacted (`[redacted]`) by default**, plus `--redact-titles` for live collection.
- **Prometheus Metrics:** Serves live gauges and spike counters at `GET /metrics` (`wits_cpu_percent`, `wits_max_core_percent`, `wits_ram_percent`, `wits_swap_percent`, `wits_disk_*_mbps`, `wits_net_*_mbps`, and `wits_*_spikes_total`).
- **Local Web Dashboard & Spike Tester:** Live 1-second sparklines, process-family vs. PID view toggle, repeat-culprit leaderboard, runtime threshold tuning, and a bounded 1.8s CPU burst simulator (`POST /api/simulate-spike`).

## Quick Start

Requires **Python 3.11+** ([`uv`](https://docs.astral.sh/uv/) recommended):

```powershell
uv sync
uv run why-is-this-slow
```

Open `http://127.0.0.1:8765` in your browser (or pass `--no-open` to skip launching a tab automatically).

### Common CLI Workflows

```powershell
# Print a single live diagnostic snapshot to the terminal and exit
uv run why-is-this-slow --snapshot --redact-titles

# Start the live dashboard on a custom port with window titles redacted
uv run why-is-this-slow --port 9000 --no-open --redact-titles

# Export a redacted Markdown or JSON support bundle from stored SQLite history
uv run why-is-this-slow --export artifacts/diagnostics.md
uv run why-is-this-slow --export artifacts/diagnostics.json
```

### CLI Reference

| Flag | Default | Description |
|---|---|---|
| `--host` | `127.0.0.1` | Bind host for the FastAPI/Uvicorn server |
| `--port` | `8765` | TCP port to listen on |
| `--db` | `data/telemetry.db` | Path to the SQLite telemetry database |
| `--interval` | `1.0` | Sampling interval in seconds |
| `--no-open` | `false` | Do not open the dashboard automatically in a browser |
| `--redact-titles` | `false` | Redact foreground window titles during live collection and snapshots |
| `--snapshot` | `false` | Print one live system snapshot to stdout and exit |
| `--export PATH` | — | Export stored stats, leaderboard, and redacted spikes to `.md` or `.json` and exit |

## Spike Detection & Thresholds

`SpikeDetector` flags events when any metric crosses a configured threshold or CPU jumps sharply above its rolling baseline (`baseline_window=20`, requiring at least 5 prior samples and `cpu_pct >= 40%`), subject to cooldown suppression. Thresholds can be adjusted live at runtime via the dashboard or `POST /api/settings`.

| Threshold | Default | Bounds (`POST /api/settings`) | Trigger Condition |
|---|---|---|---|
| `cpu_pct` | `65.0` | `10` – `100` | Aggregate CPU utilization (%) |
| `cpu_delta_pct` | `35.0` | `5` – `90` | Sudden jump above rolling CPU baseline (%) |
| `max_core_pct` | `95.0` | `50` – `100` | Peak single logical core utilization (%) when aggregate CPU is below `cpu_pct` |
| `ram_pct` | `85.0` | `20` – `100` | Physical memory utilization (%) |
| `swap_pct` | `80.0` | `20` – `100` | Swap/pagefile utilization (%) |
| `disk_mbps` | `40.0` | `1` – `5000` | Combined disk read + write throughput (MB/s) |
| `net_mbps` | `25.0` | `1` – `5000` | Combined network send + receive throughput (MB/s) |
| `cooldown_seconds` | `4.0` | `1` – `60` | Minimum interval between recorded spike events (s) |

## HTTP API & Endpoints

| Endpoint | Description |
|---|---|
| `GET /` | Local web dashboard UI |
| `GET /api/live?window=90` | Latest snapshot, rolling sample history (`10`–`300`), active thresholds, and summary stats |
| `GET /api/spikes?limit=50&scope=all` | Recent spike timeline (`scope`: `all`, `foreground`, or `background`) |
| `GET /api/leaderboard?limit=10` | Repeat culprits ranked by spike count |
| `GET /api/settings` | Current `SpikeThresholds` configuration |
| `POST /api/settings` | Update detection thresholds live |
| `POST /api/spikes/clear` | Clear recorded spike events from the local store |
| `GET /metrics` | Prometheus text exposition (`0.0.4`) gauges and spike counters |
| `GET /api/export/markdown?limit=50&redact=true` | Downloadable Markdown diagnostic report |
| `GET /api/export/csv?limit=100&redact=true` | Downloadable RFC 4180 CSV spike log |
| `GET /api/export/json?limit=100&redact=true` | JSON diagnostic bundle (`stats`, `leaderboard`, `spikes`) |
| `POST /api/simulate-spike` | Run a bounded 1.8s local multi-worker CPU burst to verify live spike detection |

## Repository Layout

| Path | Purpose |
|---|---|
| `src/why_is_this_slow/cli.py` | CLI entrypoint, `--snapshot`, `--export`, and Uvicorn server launcher |
| `src/why_is_this_slow/collector.py` | `SystemCollector` and `MetricsSnapshot` / `ProcessGroupSample` aggregation |
| `src/why_is_this_slow/detector.py` | `SpikeDetector`, `SpikeThresholds`, severity classification, and culprit diagnosis |
| `src/why_is_this_slow/storage.py` | Thread-safe SQLite WAL store (`TelemetryStore`) with bounded sample retention |
| `src/why_is_this_slow/reporting.py` | Markdown, CSV, JSON redaction helpers and Prometheus `/metrics` renderer |
| `src/why_is_this_slow/server.py` | FastAPI app factory, background sampler loop, and HTTP endpoints |
| `src/why_is_this_slow/win32_context.py` | Win32 foreground window/process lookup with cross-platform fallback |
| `src/why_is_this_slow/static/index.html` | Single-file dashboard frontend |
| `tests/test_why_is_this_slow.py` | Unit and FastAPI integration test suite |
| `.github/workflows/ci.yml` | GitHub Actions CI matrix (Python `3.11` and `3.13` on `ubuntu-latest`) |

## Development & Testing

```powershell
uv sync
uv run pytest -v
```

> [!IMPORTANT]
> **Local-Only Storage & Redaction:** Telemetry samples (bounded by default to `3600` rows in `data/telemetry.db` via SQLite WAL) and spike history remain strictly local and are excluded from Git. HTTP export endpoints (`redact=true` default) and CLI `--export` replace foreground window titles with `[redacted]` before sharing.

> [!NOTE]
> **Platform Support & Sampling Granularity:** CPU, per-core, memory/swap, disk I/O, network, and process-family attribution run cross-platform on Windows, Linux, and macOS via `psutil`. Active foreground window title capture uses Win32 APIs and falls back cleanly on non-Windows hosts. Default 1-second polling captures sustained bursts cleanly; sub-second micro-stutters shorter than the sample window are not captured.
