"""Tests for spike detection, SQLite storage, and FastAPI endpoints."""

from __future__ import annotations

import sqlite3

from fastapi.testclient import TestClient

from why_is_this_slow.cli import main as cli_main
from why_is_this_slow.collector import MetricsSnapshot, ProcessGroupSample, ProcessSample, SystemCollector
from why_is_this_slow.detector import SpikeDetector, SpikeThresholds
from why_is_this_slow.server import create_app
from why_is_this_slow.storage import TelemetryStore
from why_is_this_slow.win32_context import ForegroundContext


def _make_snapshot(
    ts: float = 1000.0,
    cpu_pct: float = 12.0,
    ram_pct: float = 55.0,
    disk_read_mbps: float = 1.0,
    disk_write_mbps: float = 1.0,
    net_sent_mbps: float = 0.2,
    net_recv_mbps: float = 0.5,
    active_pid: int = 101,
    active_process: str = "Code.exe",
    active_window: str = "main.py - VS Code",
    top_processes: list[ProcessSample] | None = None,
) -> MetricsSnapshot:
    if top_processes is None:
        top_processes = [
            ProcessSample(pid=101, name="Code.exe", cpu_pct=8.0, mem_mb=420.0, io_mbps=0.5),
            ProcessSample(pid=202, name="MsMpEng.exe", cpu_pct=2.0, mem_mb=180.0, io_mbps=0.2),
        ]
    return MetricsSnapshot(
        ts=ts,
        iso_time="2026-12-01T02:05:00+13:00",
        cpu_pct=cpu_pct,
        ram_pct=ram_pct,
        ram_used_gb=8.8,
        ram_total_gb=16.0,
        disk_read_mbps=disk_read_mbps,
        disk_write_mbps=disk_write_mbps,
        net_sent_mbps=net_sent_mbps,
        net_recv_mbps=net_recv_mbps,
        active_pid=active_pid,
        active_process=active_process,
        active_window=active_window,
        top_processes=top_processes,
    )


def test_detector_identifies_background_cpu_spike() -> None:
    detector = SpikeDetector(SpikeThresholds(cpu_pct=65.0, cooldown_seconds=4.0))
    # Feed calm baseline samples first.
    for i in range(5):
        assert detector.evaluate(_make_snapshot(ts=100.0 + i, cpu_pct=12.0)) is None

    spike = detector.evaluate(
        _make_snapshot(
            ts=110.0,
            cpu_pct=84.0,
            top_processes=[
                ProcessSample(pid=999, name="MsMpEng.exe", cpu_pct=61.0, mem_mb=240.0, io_mbps=15.0),
                ProcessSample(pid=101, name="Code.exe", cpu_pct=11.0, mem_mb=420.0, io_mbps=0.5),
            ],
        )
    )
    assert spike is not None
    assert spike.culprit_name == "MsMpEng.exe"
    assert spike.culprit_scope == "background"
    assert spike.active_process == "Code.exe"
    assert "CPU 84%" in spike.reasons


def test_detector_catches_delta_surge_and_respects_cooldown() -> None:
    detector = SpikeDetector(SpikeThresholds(cpu_pct=80.0, cpu_delta_pct=30.0, cooldown_seconds=5.0))
    for i in range(6):
        assert detector.evaluate(_make_snapshot(ts=10.0 + i, cpu_pct=10.0)) is None

    # 48% is below static 80%, but +38% jump over 10% baseline triggers delta spike.
    first = detector.evaluate(_make_snapshot(ts=20.0, cpu_pct=48.0))
    assert first is not None
    assert any(r.startswith("CPU Surge +38%") for r in first.reasons)

    # Within 5s cooldown -> suppressed.
    suppressed = detector.evaluate(_make_snapshot(ts=22.0, cpu_pct=92.0))
    assert suppressed is None


def test_detector_attributes_disk_surge_to_io_consumer() -> None:
    detector = SpikeDetector(SpikeThresholds(cpu_pct=70.0, disk_mbps=40.0))
    spike = detector.evaluate(
        _make_snapshot(
            ts=50.0,
            cpu_pct=30.0,
            disk_read_mbps=55.0,
            disk_write_mbps=12.0,
            top_processes=[
                ProcessSample(pid=101, name="Code.exe", cpu_pct=12.0, mem_mb=400.0, io_mbps=0.4),
                ProcessSample(pid=303, name="OneDrive.exe", cpu_pct=5.0, mem_mb=150.0, io_mbps=48.0),
            ],
        )
    )
    assert spike is not None
    assert spike.culprit_name == "OneDrive.exe"
    assert spike.culprit_scope == "background"


def test_store_persists_samples_spikes_and_leaderboard(tmp_path) -> None:
    store = TelemetryStore(tmp_path / "telemetry.db", max_samples=5)
    detector = SpikeDetector(SpikeThresholds(cpu_pct=60.0, cooldown_seconds=1.0))

    for i in range(7):
        snap = _make_snapshot(ts=100.0 + i, cpu_pct=15.0)
        store.record_sample(snap)

    # Ring trim keeps at most 5 samples.
    assert len(store.get_recent_samples(limit=10)) == 5

    spike_snap = _make_snapshot(
        ts=120.0,
        cpu_pct=78.0,
        active_pid=101,
        active_process="chrome.exe",
        top_processes=[
            ProcessSample(pid=101, name="chrome.exe", cpu_pct=58.0, mem_mb=950.0, io_mbps=1.0),
        ],
    )
    spike = detector.evaluate(spike_snap)
    assert spike is not None
    store.record_spike(spike)

    spikes = store.get_spikes(scope="foreground")
    assert len(spikes) == 1
    assert spikes[0]["culprit_name"] == "chrome.exe"

    lb = store.get_culprit_leaderboard()
    assert lb[0]["culprit_name"] == "chrome.exe"
    assert lb[0]["spike_count"] == 1
    store.close()


def test_api_endpoints_and_settings_update(tmp_path) -> None:
    app = create_app(db_path=tmp_path / "api.db", enable_sampler=False)
    with TestClient(app) as client:
        live = client.get("/api/live")
        assert live.status_code == 200
        body = live.json()
        assert "current" in body
        assert "thresholds" in body

        upd = client.post("/api/settings", json={"cpu_pct": 55})
        assert upd.status_code == 200
        assert upd.json()["thresholds"]["cpu_pct"] == 55.0

        lb = client.get("/api/leaderboard")
        assert lb.status_code == 200
        assert "culprits" in lb.json()


def test_single_core_saturation_and_swap_attribution() -> None:
    detector = SpikeDetector(SpikeThresholds(cpu_pct=75.0, max_core_pct=95.0, swap_pct=80.0, cooldown_seconds=1.0))
    single_core_snap = MetricsSnapshot(
        ts=200.0,
        iso_time="2026-12-17T14:00:00+13:00",
        cpu_pct=22.0,
        ram_pct=50.0,
        ram_used_gb=8.0,
        ram_total_gb=16.0,
        disk_read_mbps=0.5,
        disk_write_mbps=0.5,
        net_sent_mbps=0.1,
        net_recv_mbps=0.1,
        active_pid=101,
        active_process="Code.exe",
        active_window="editor",
        top_processes=[ProcessSample(pid=444, name="python.exe", cpu_pct=14.0, mem_mb=200.0, io_mbps=0.1)],
        max_core_pct=98.5,
    )
    spike = detector.evaluate(single_core_snap)
    assert spike is not None
    assert "Single-Core 98%" in spike.reasons or "Single-Core 99%" in spike.reasons
    assert "Single-core saturation" in spike.diagnosis

    swap_snap = MetricsSnapshot(
        ts=210.0,
        iso_time="2026-12-17T14:00:10+13:00",
        cpu_pct=28.0,
        ram_pct=79.0,
        ram_used_gb=12.6,
        ram_total_gb=16.0,
        disk_read_mbps=1.0,
        disk_write_mbps=1.0,
        net_sent_mbps=0.1,
        net_recv_mbps=0.1,
        active_pid=101,
        active_process="Code.exe",
        active_window="editor",
        top_processes=[
            ProcessSample(pid=101, name="Code.exe", cpu_pct=18.0, mem_mb=600.0, io_mbps=0.1),
            ProcessSample(pid=555, name="docker.exe", cpu_pct=4.0, mem_mb=4200.0, io_mbps=0.1),
        ],
        swap_pct=86.0,
        on_battery=True,
    )
    swap_spike = detector.evaluate(swap_snap)
    assert swap_spike is not None
    assert "Swap 86%" in swap_spike.reasons
    assert swap_spike.culprit_name == "docker.exe"
    assert "Memory/swap pressure" in swap_spike.diagnosis
    assert "battery power" in swap_spike.diagnosis


def test_process_group_rollup_attribution() -> None:
    detector = SpikeDetector(SpikeThresholds(cpu_pct=60.0))
    snap = MetricsSnapshot(
        ts=300.0,
        iso_time="2026-12-17T14:05:00+13:00",
        cpu_pct=74.0,
        ram_pct=68.0,
        ram_used_gb=10.8,
        ram_total_gb=16.0,
        disk_read_mbps=1.0,
        disk_write_mbps=1.0,
        net_sent_mbps=0.2,
        net_recv_mbps=0.2,
        active_pid=101,
        active_process="Code.exe",
        active_window="project",
        top_processes=[
            ProcessSample(pid=201, name="single_worker.exe", cpu_pct=20.0, mem_mb=300.0, io_mbps=0.1),
            ProcessSample(pid=301, name="msedge.exe", cpu_pct=15.0, mem_mb=500.0, io_mbps=0.2),
        ],
        process_groups=[
            ProcessGroupSample(name="msedge.exe", process_count=4, total_cpu_pct=48.0, total_mem_mb=1900.0, total_io_mbps=0.8, top_pid=301),
            ProcessGroupSample(name="single_worker.exe", process_count=1, total_cpu_pct=20.0, total_mem_mb=300.0, total_io_mbps=0.1, top_pid=201),
        ],
    )
    spike = detector.evaluate(snap)
    assert spike is not None
    assert spike.culprit_name == "msedge.exe"
    assert spike.culprit_process_count == 4
    assert "4 processes" in spike.diagnosis


def test_legacy_sqlite_schema_migration(tmp_path) -> None:
    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(
        """
        CREATE TABLE samples (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            iso_time TEXT NOT NULL,
            cpu_pct REAL NOT NULL,
            ram_pct REAL NOT NULL,
            disk_read_mbps REAL NOT NULL,
            disk_write_mbps REAL NOT NULL,
            net_sent_mbps REAL NOT NULL,
            net_recv_mbps REAL NOT NULL,
            active_process TEXT NOT NULL,
            active_window TEXT NOT NULL
        );
        CREATE TABLE spikes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            iso_time TEXT NOT NULL,
            severity TEXT NOT NULL,
            reasons_json TEXT NOT NULL,
            cpu_pct REAL NOT NULL,
            ram_pct REAL NOT NULL,
            disk_mbps REAL NOT NULL,
            net_mbps REAL NOT NULL,
            culprit_name TEXT NOT NULL,
            culprit_pid INTEGER,
            culprit_cpu_pct REAL NOT NULL,
            culprit_io_mbps REAL NOT NULL,
            culprit_scope TEXT NOT NULL,
            active_process TEXT NOT NULL,
            active_window TEXT NOT NULL,
            top_processes_json TEXT NOT NULL,
            summary TEXT NOT NULL
        );
        """
    )
    conn.close()

    store = TelemetryStore(db_file)
    snap = _make_snapshot(ts=400.0, cpu_pct=82.0)
    store.record_sample(snap)
    spike = SpikeDetector(SpikeThresholds(cpu_pct=60.0)).evaluate(snap)
    assert spike is not None
    store.record_spike(spike)
    assert store.get_stats()["total_spikes"] == 1
    store.close()


def test_redaction_exports_and_prometheus_metrics(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "why_is_this_slow.collector.get_foreground_context",
        lambda: ForegroundContext(pid=101, process_name="Code.exe", window_title="secret-client-notes.txt"),
    )
    collector = SystemCollector(top_n=4, redact_window_titles=True)
    snap = collector.collect()
    assert snap.active_window == "[redacted]"

    app = create_app(db_path=tmp_path / "exp.db", enable_sampler=False)
    monkeypatch.setattr(
        app.state.runtime.collector,
        "collect",
        lambda: _make_snapshot(ts=501.0, cpu_pct=12.0, ram_pct=30.0, disk_read_mbps=0.5, disk_write_mbps=0.5),
    )
    spike = SpikeDetector(SpikeThresholds(cpu_pct=60.0)).evaluate(
        _make_snapshot(ts=500.0, cpu_pct=88.0, active_window="private-payroll-sheet.xlsx")
    )
    assert spike is not None
    app.state.runtime.store.record_spike(spike)

    with TestClient(app) as client:
        prom = client.get("/metrics")
        assert prom.status_code == 200
        assert "wits_cpu_percent" in prom.text
        assert "wits_spikes_total 1" in prom.text

        md = client.get("/api/export/markdown")
        assert md.status_code == 200
        assert "private-payroll-sheet.xlsx" not in md.text
        assert "[redacted]" in md.text

        csv_resp = client.get("/api/export/csv")
        assert csv_resp.status_code == 200
        assert "private-payroll-sheet.xlsx" not in csv_resp.text

        js = client.get("/api/export/json")
        assert js.status_code == 200
        assert js.json()["spikes"][0]["active_window"] == "[redacted]"


def test_cli_snapshot_and_export(tmp_path, capsys) -> None:
    db_file = tmp_path / "cli.db"
    store = TelemetryStore(db_file)
    spike = SpikeDetector(SpikeThresholds(cpu_pct=60.0)).evaluate(
        _make_snapshot(ts=600.0, cpu_pct=84.0, active_window="confidential-doc.docx")
    )
    assert spike is not None
    store.record_spike(spike)
    store.close()

    assert cli_main(["--snapshot", "--redact-titles"]) == 0
    captured = capsys.readouterr().out
    assert "Snapshot @" in captured
    assert "Top Process Families:" in captured

    out_md = tmp_path / "report.md"
    assert cli_main(["--db", str(db_file), "--export", str(out_md)]) == 0
    text = out_md.read_text(encoding="utf-8")
    assert "confidential-doc.docx" not in text
    assert "[redacted]" in text
