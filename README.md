# Why Is This Slow?

A real-time local machine spike profiler built with **FastAPI** and **`psutil`** that correlates CPU, single-core saturation, RAM/swap pressure, disk I/O, and network surges with active foreground context and multi-process families.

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

- **Per-Core & Hardware Posture:** Tracks aggregate CPU alongside **peak single-core utilisation** (catching single-threaded stalls even at 20% total CPU), **swap/pagefile pressure**, CPU clock frequency (`MHz`), and battery vs AC power state.
- **Process-Family Rollups:** Aggregates multi-process apps (such as browsers, Electron IDEs, or container workers) by binary name so `msedge.exe ×6` isn't hidden behind a single worker PID, while preserving parent-process (`ppid`) lineage.
- **Rolling Baseline & Dimensional Attribution:** Detects static threshold breaches and sudden `+delta%` CPU jumps over a rolling window with cooldown suppression, ranking culprits by the dominant bottleneck (CPU, disk I/O, or memory/swap) and generating a concise plain-English diagnosis.
- **Privacy-First Support Bundles:** Exposes `/api/export/markdown`, `/api/export/csv`, `/api/export/json`, and CLI `--export` with foreground window titles **redacted (`[redacted]`) by default**, plus `--redact-titles` for live collection.
- **Prometheus Metrics:** Serves live gauges and spike counters at `GET /metrics` (`wits_cpu_percent`, `wits_max_core_percent`, `wits_ram_percent`, `wits_swap_percent`, `wits_spikes_total`, and throughput gauges).
- **Local Web Dashboard & Spike Tester:** Live 1-second sparklines, process-family/PID toggle, culprit leaderboard, runtime threshold tuning, and a bounded 1.8s CPU burst test button.

## Quickstart

Requires Python 3.11+ (`uv` recommended):

```powershell
uv sync
uv run why-is-this-slow
```

Open `http://127.0.0.1:8765` (or pass `--no-open`).

### CLI Diagnostic Modes

```powershell
# Print a single live diagnostic snapshot without starting the server
uv run why-is-this-slow --snapshot --redact-titles

# Start the live dashboard with foreground window titles redacted
uv run why-is-this-slow --redact-titles

# Export a redacted Markdown or JSON support report from stored SQLite history
uv run why-is-this-slow --export artifacts/diagnostics.md
```

## HTTP Endpoints

| Endpoint | Purpose |
|---|---|
| `GET /` | Live web dashboard |
| `GET /api/live` | Latest snapshot, rolling history, thresholds, and stats |
| `GET /api/spikes` | Recent spike timeline (`scope=all\|background\|foreground`) |
| `GET /api/leaderboard` | Repeat culprit summary ranked by spike count |
| `GET /metrics` | Prometheus text exposition metrics |
| `GET /api/export/markdown` | Redacted Markdown support report (`?redact=true`) |
| `GET /api/export/csv` | Redacted RFC 4180 CSV spike log (`?redact=true`) |
| `GET /api/export/json` | Redacted JSON diagnostic bundle (`?redact=true`) |
| `POST /api/settings` | Update detection thresholds live |
| `POST /api/simulate-spike` | Run a bounded 1.8s local CPU burst to test alerting |

## Privacy & Limitations

- **Local-only storage:** All telemetry stays in local SQLite WAL files (`data/telemetry.db`, excluded from Git). Exports redact window titles by default so reports can be shared safely.
- **Polling granularity:** Default 1-second sampling catches sustained surges and I/O bursts cleanly, but sub-second micro-stutters shorter than the sample window are not captured.
- **Non-Windows hosts:** CPU, per-core, RAM/swap, disk, network, and process-family attribution work cross-platform (Linux/macOS/Windows); active foreground window title capture is Windows-specific and falls back cleanly elsewhere.
