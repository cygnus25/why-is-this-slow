"""Diagnostic export formatters and Prometheus metrics rendering."""

from __future__ import annotations

import csv
import io
from datetime import datetime, timezone


def redact_spike_dict(spike: dict, *, redact_windows: bool = True) -> dict:
    """Return a copy of a spike dict with active_window redacted by default."""
    out = dict(spike)
    if redact_windows and out.get("active_window"):
        out["active_window"] = "[redacted]"
    return out


def render_markdown_report(
    stats: dict,
    leaderboard: list[dict],
    spikes: list[dict],
    current: dict | None = None,
    *,
    redact_windows: bool = True,
) -> str:
    """Render a clean Markdown diagnostic support bundle."""
    generated = datetime.now(timezone.utc).isoformat(timespec="seconds")
    lines = [
        "# Why Is This Slow? — Diagnostic Support Report",
        "",
        f"- **Generated (UTC):** `{generated}`",
        f"- **Window Titles Redacted:** `{redact_windows}`",
        f"- **Samples Stored:** `{stats.get('sample_count', 0)}`",
        (
            f"- **Total Spikes:** `{stats.get('total_spikes', 0)}` "
            f"(Background: `{stats.get('background_spikes', 0)}`, "
            f"Foreground: `{stats.get('foreground_spikes', 0)}`)"
        ),
        "",
    ]

    if current is not None:
        freq = current.get("cpu_freq_mhz")
        batt = current.get("battery_pct")
        on_batt = current.get("on_battery")
        power_str = (
            f"{batt:.0f}% ({'on battery' if on_batt else 'plugged in'})"
            if batt is not None
            else "n/a"
        )
        lines.extend(
            [
                "## Current Hardware Posture",
                "",
                f"- **CPU / Peak Core:** `{current.get('cpu_pct', 0):.1f}%` / `{current.get('max_core_pct', 0):.1f}%`",
                (
                    f"- **Memory / Swap:** `{current.get('ram_pct', 0):.1f}%` "
                    f"(`{current.get('ram_used_gb', 0)} / {current.get('ram_total_gb', 0)} GB`) "
                    f"· Swap `{current.get('swap_pct', 0):.1f}%`"
                ),
                (
                    f"- **Disk I/O:** R `{current.get('disk_read_mbps', 0):.2f} MB/s` · "
                    f"W `{current.get('disk_write_mbps', 0):.2f} MB/s`"
                ),
                (
                    f"- **Network:** Up `{current.get('net_sent_mbps', 0):.2f} MB/s` · "
                    f"Down `{current.get('net_recv_mbps', 0):.2f} MB/s`"
                ),
                f"- **CPU Clock / Power:** `{int(freq)} MHz` · `{power_str}`" if freq else f"- **Power:** `{power_str}`",
                "",
            ]
        )

    lines.extend(["## Culprit Leaderboard", ""])
    if leaderboard:
        lines.extend(
            [
                "| Process | Spikes | Peak Proc CPU % | Peak Proc IO MB/s | Background | Foreground |",
                "|---|---:|---:|---:|---:|---:|",
            ]
        )
        for row in leaderboard:
            lines.append(
                f"| `{row['culprit_name']}` | {row['spike_count']} | {row['peak_proc_cpu']:.1f}% | "
                f"{row['peak_proc_io']:.2f} | {row.get('background_count', 0)} | {row.get('foreground_count', 0)} |"
            )
    else:
        lines.append("No repeat culprit spikes recorded yet.")

    lines.extend(["", "## Recent Spike Events", ""])
    if spikes:
        for raw_spike in spikes:
            s = redact_spike_dict(raw_spike, redact_windows=redact_windows)
            reasons = ", ".join(s.get("reasons", []))
            count = int(s.get("culprit_process_count") or 1)
            count_note = f" ×{count}" if count > 1 else ""
            lines.extend(
                [
                    f"### `{s['iso_time']}` · `{s['severity'].upper()}` · `{s['culprit_name']}{count_note}` (`{s['culprit_scope']}`)",
                    f"- **Triggers:** {reasons}",
                    (
                        f"- **Metrics:** CPU `{s['cpu_pct']:.1f}%` (Peak Core `{s.get('max_core_pct', 0.0):.1f}%`), "
                        f"RAM `{s['ram_pct']:.1f}%` (Swap `{s.get('swap_pct', 0.0):.1f}%`), "
                        f"Disk `{s['disk_mbps']:.2f} MB/s`, Net `{s['net_mbps']:.2f} MB/s`"
                    ),
                    f"- **Focus Context:** `{s.get('active_process', '')}` — `{s.get('active_window', '')}`",
                    f"- **Diagnosis:** {s.get('diagnosis') or s.get('summary', '')}",
                    "",
                ]
            )
    else:
        lines.append("No spike events recorded.")

    return "\n".join(lines).rstrip() + "\n"


def render_csv_spikes(spikes: list[dict], *, redact_windows: bool = True) -> str:
    """Render spike events as RFC 4180 CSV."""
    fieldnames = [
        "iso_time",
        "severity",
        "reasons",
        "cpu_pct",
        "max_core_pct",
        "ram_pct",
        "swap_pct",
        "disk_mbps",
        "net_mbps",
        "culprit_name",
        "culprit_process_count",
        "culprit_scope",
        "active_process",
        "active_window",
        "diagnosis",
    ]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for raw_spike in spikes:
        s = redact_spike_dict(raw_spike, redact_windows=redact_windows)
        writer.writerow(
            {
                "iso_time": s.get("iso_time", ""),
                "severity": s.get("severity", ""),
                "reasons": "; ".join(s.get("reasons", [])),
                "cpu_pct": s.get("cpu_pct", 0.0),
                "max_core_pct": s.get("max_core_pct", 0.0),
                "ram_pct": s.get("ram_pct", 0.0),
                "swap_pct": s.get("swap_pct", 0.0),
                "disk_mbps": s.get("disk_mbps", 0.0),
                "net_mbps": s.get("net_mbps", 0.0),
                "culprit_name": s.get("culprit_name", ""),
                "culprit_process_count": s.get("culprit_process_count", 1),
                "culprit_scope": s.get("culprit_scope", ""),
                "active_process": s.get("active_process", ""),
                "active_window": s.get("active_window", ""),
                "diagnosis": s.get("diagnosis") or s.get("summary", ""),
            }
        )
    return buf.getvalue()


def render_prometheus_metrics(current: dict, stats: dict) -> str:
    """Render current machine posture and spike counters in Prometheus text format."""
    lines = [
        "# HELP wits_cpu_percent Current aggregate system CPU utilisation percentage",
        "# TYPE wits_cpu_percent gauge",
        f"wits_cpu_percent {float(current.get('cpu_pct', 0.0))}",
        "# HELP wits_max_core_percent Highest single logical CPU core utilisation percentage",
        "# TYPE wits_max_core_percent gauge",
        f"wits_max_core_percent {float(current.get('max_core_pct', 0.0))}",
        "# HELP wits_ram_percent Current physical RAM utilisation percentage",
        "# TYPE wits_ram_percent gauge",
        f"wits_ram_percent {float(current.get('ram_pct', 0.0))}",
        "# HELP wits_swap_percent Current swap/pagefile utilisation percentage",
        "# TYPE wits_swap_percent gauge",
        f"wits_swap_percent {float(current.get('swap_pct', 0.0))}",
        "# HELP wits_disk_read_mbps Disk read throughput in MB/s",
        "# TYPE wits_disk_read_mbps gauge",
        f"wits_disk_read_mbps {float(current.get('disk_read_mbps', 0.0))}",
        "# HELP wits_disk_write_mbps Disk write throughput in MB/s",
        "# TYPE wits_disk_write_mbps gauge",
        f"wits_disk_write_mbps {float(current.get('disk_write_mbps', 0.0))}",
        "# HELP wits_net_sent_mbps Network transmit throughput in MB/s",
        "# TYPE wits_net_sent_mbps gauge",
        f"wits_net_sent_mbps {float(current.get('net_sent_mbps', 0.0))}",
        "# HELP wits_net_recv_mbps Network receive throughput in MB/s",
        "# TYPE wits_net_recv_mbps gauge",
        f"wits_net_recv_mbps {float(current.get('net_recv_mbps', 0.0))}",
    ]

    if current.get("cpu_freq_mhz") is not None:
        lines.extend(
            [
                "# HELP wits_cpu_freq_mhz Current CPU clock frequency in MHz",
                "# TYPE wits_cpu_freq_mhz gauge",
                f"wits_cpu_freq_mhz {float(current['cpu_freq_mhz'])}",
            ]
        )

    if current.get("battery_pct") is not None:
        lines.extend(
            [
                "# HELP wits_battery_percent Current battery charge percentage",
                "# TYPE wits_battery_percent gauge",
                f"wits_battery_percent {float(current['battery_pct'])}",
            ]
        )

    lines.extend(
        [
            "# HELP wits_spikes_total Total recorded performance spikes",
            "# TYPE wits_spikes_total counter",
            f"wits_spikes_total {int(stats.get('total_spikes', 0))}",
            "# HELP wits_background_spikes_total Total background-attributed spikes",
            "# TYPE wits_background_spikes_total counter",
            f"wits_background_spikes_total {int(stats.get('background_spikes', 0))}",
            "# HELP wits_foreground_spikes_total Total foreground-attributed spikes",
            "# TYPE wits_foreground_spikes_total counter",
            f"wits_foreground_spikes_total {int(stats.get('foreground_spikes', 0))}",
        ]
    )
    return "\n".join(lines) + "\n"
