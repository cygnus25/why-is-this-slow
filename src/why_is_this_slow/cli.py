"""CLI entrypoint for Why Is This Slow?."""

from __future__ import annotations

import argparse
import json
import threading
import time
import webbrowser
from pathlib import Path

import uvicorn

from why_is_this_slow.collector import SystemCollector
from why_is_this_slow.reporting import redact_spike_dict, render_markdown_report
from why_is_this_slow.server import create_app
from why_is_this_slow.storage import TelemetryStore


def _run_snapshot(redact_titles: bool) -> int:
    collector = SystemCollector(top_n=8, redact_window_titles=redact_titles)
    time.sleep(0.35)
    snap = collector.collect()
    disk_total = round(snap.disk_read_mbps + snap.disk_write_mbps, 2)
    net_total = round(snap.net_sent_mbps + snap.net_recv_mbps, 2)
    freq_part = f" · {int(snap.cpu_freq_mhz)} MHz" if snap.cpu_freq_mhz else ""
    batt_part = (
        f" · Battery {snap.battery_pct:.0f}% ({'discharging' if snap.on_battery else 'AC'})"
        if snap.battery_pct is not None
        else ""
    )
    print(f"Snapshot @ {snap.iso_time}")
    print(f"  CPU     : {snap.cpu_pct:.1f}% (Peak Core {snap.max_core_pct:.1f}%{freq_part})")
    print(f"  Memory  : {snap.ram_pct:.1f}% ({snap.ram_used_gb}/{snap.ram_total_gb} GB) · Swap {snap.swap_pct:.1f}%{batt_part}")
    print(f"  Disk/Net: Disk {disk_total:.2f} MB/s (R {snap.disk_read_mbps:.2f} / W {snap.disk_write_mbps:.2f}) · Net {net_total:.2f} MB/s")
    print(f"  Focus   : {snap.active_process} — {snap.active_window or 'n/a'}")
    print("  Top Process Families:")
    for grp in snap.process_groups[:5]:
        count_label = f" (x{grp.process_count})" if grp.process_count > 1 else ""
        print(f"    - {grp.name}{count_label}: CPU {grp.total_cpu_pct:.1f}% · RAM {grp.total_mem_mb:.0f} MB · IO {grp.total_io_mbps:.2f} MB/s")
    return 0


def _run_export(db_path: Path, output_path: Path, redact_titles: bool) -> int:
    store = TelemetryStore(db_path)
    try:
        stats = store.get_stats()
        leaderboard = store.get_culprit_leaderboard(limit=15)
        spikes = store.get_spikes(limit=100, scope="all")
    finally:
        store.close()

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.suffix.lower() == ".json":
        payload = {
            "stats": stats,
            "leaderboard": leaderboard,
            "spikes": [redact_spike_dict(s, redact_windows=redact_titles) for s in spikes],
            "redacted": redact_titles,
        }
        output_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    else:
        md = render_markdown_report(
            stats=stats,
            leaderboard=leaderboard,
            spikes=spikes,
            redact_windows=redact_titles,
        )
        output_path.write_text(md, encoding="utf-8")
    print(f"Exported diagnostic report -> {output_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="why-is-this-slow",
        description="Real-time local spike profiler correlating system load with active apps.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Port to listen on (default: 8765)")
    parser.add_argument(
        "--db",
        type=Path,
        default=Path.cwd() / "data" / "telemetry.db",
        help="Path to SQLite telemetry database",
    )
    parser.add_argument("--interval", type=float, default=1.0, help="Polling interval in seconds")
    parser.add_argument("--no-open", action="store_true", help="Do not open browser automatically")
    parser.add_argument(
        "--redact-titles",
        action="store_true",
        help="Redact foreground window titles in telemetry, snapshots, and exports",
    )
    parser.add_argument(
        "--snapshot",
        action="store_true",
        help="Print a single diagnostic snapshot to the terminal and exit",
    )
    parser.add_argument(
        "--export",
        type=Path,
        help="Export stored telemetry and spikes to a Markdown (.md) or JSON (.json) file and exit",
    )
    args = parser.parse_args(argv)

    if args.snapshot:
        return _run_snapshot(redact_titles=args.redact_titles)

    if args.export is not None:
        return _run_export(args.db, args.export, redact_titles=True)

    url = f"http://{args.host}:{args.port}"
    print(f"Why Is This Slow? -> {url}")
    print(f"Telemetry DB      -> {args.db}")

    if not args.no_open:
        def _open() -> None:
            time.sleep(1.0)
            webbrowser.open(url)

        threading.Thread(target=_open, daemon=True).start()

    app = create_app(
        db_path=args.db,
        enable_sampler=True,
        poll_interval=args.interval,
        redact_window_titles=args.redact_titles,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
