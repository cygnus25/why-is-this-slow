"""SQLite persistence for telemetry samples and detected spike events."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

from why_is_this_slow.collector import MetricsSnapshot
from why_is_this_slow.detector import SpikeEvent


class TelemetryStore:
    """Thread-safe SQLite store for samples, spikes, and culprit analytics."""

    def __init__(self, db_path: str | Path, max_samples: int = 3600) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.max_samples = max_samples
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS samples (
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
                CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts DESC);

                CREATE TABLE IF NOT EXISTS spikes (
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
                CREATE INDEX IF NOT EXISTS idx_spikes_ts ON spikes(ts DESC);
                """
            )
            self._ensure_columns(
                "samples",
                {
                    "max_core_pct": "REAL NOT NULL DEFAULT 0",
                    "swap_pct": "REAL NOT NULL DEFAULT 0",
                    "cpu_freq_mhz": "REAL",
                    "battery_pct": "REAL",
                    "on_battery": "INTEGER",
                },
            )
            self._ensure_columns(
                "spikes",
                {
                    "max_core_pct": "REAL NOT NULL DEFAULT 0",
                    "swap_pct": "REAL NOT NULL DEFAULT 0",
                    "culprit_process_count": "INTEGER NOT NULL DEFAULT 1",
                    "diagnosis": "TEXT NOT NULL DEFAULT ''",
                },
            )
            self._conn.commit()

    def _ensure_columns(self, table: str, required: dict[str, str]) -> None:
        existing = {
            row["name"]
            for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        for col, col_def in required.items():
            if col not in existing:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def record_sample(self, snap: MetricsSnapshot) -> None:
        on_battery_int = None if snap.on_battery is None else int(snap.on_battery)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO samples (
                    ts, iso_time, cpu_pct, ram_pct,
                    disk_read_mbps, disk_write_mbps,
                    net_sent_mbps, net_recv_mbps,
                    active_process, active_window,
                    max_core_pct, swap_pct, cpu_freq_mhz,
                    battery_pct, on_battery
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snap.ts,
                    snap.iso_time,
                    snap.cpu_pct,
                    snap.ram_pct,
                    snap.disk_read_mbps,
                    snap.disk_write_mbps,
                    snap.net_sent_mbps,
                    snap.net_recv_mbps,
                    snap.active_process,
                    snap.active_window,
                    snap.max_core_pct,
                    snap.swap_pct,
                    snap.cpu_freq_mhz,
                    snap.battery_pct,
                    on_battery_int,
                ),
            )
            # Keep sample table bounded to max_samples rows.
            self._conn.execute(
                """
                DELETE FROM samples
                WHERE id <= (
                    SELECT COALESCE(MAX(id), 0) - ? FROM samples
                )
                """,
                (self.max_samples,),
            )
            self._conn.commit()

    def record_spike(self, spike: SpikeEvent) -> int:
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO spikes (
                    ts, iso_time, severity, reasons_json,
                    cpu_pct, ram_pct, disk_mbps, net_mbps,
                    culprit_name, culprit_pid, culprit_cpu_pct, culprit_io_mbps,
                    culprit_scope, active_process, active_window,
                    top_processes_json, summary,
                    max_core_pct, swap_pct, culprit_process_count, diagnosis
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    spike.ts,
                    spike.iso_time,
                    spike.severity,
                    json.dumps(spike.reasons),
                    spike.cpu_pct,
                    spike.ram_pct,
                    spike.disk_mbps,
                    spike.net_mbps,
                    spike.culprit_name,
                    spike.culprit_pid,
                    spike.culprit_cpu_pct,
                    spike.culprit_io_mbps,
                    spike.culprit_scope,
                    spike.active_process,
                    spike.active_window,
                    json.dumps(spike.top_processes),
                    spike.summary,
                    spike.max_core_pct,
                    spike.swap_pct,
                    spike.culprit_process_count,
                    spike.diagnosis,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_recent_samples(self, limit: int = 90) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM samples ORDER BY ts DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def get_spikes(self, limit: int = 50, scope: str = "all") -> list[dict]:
        with self._lock:
            if scope in ("foreground", "background"):
                rows = self._conn.execute(
                    "SELECT * FROM spikes WHERE culprit_scope = ? ORDER BY ts DESC LIMIT ?",
                    (scope, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM spikes ORDER BY ts DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        result: list[dict] = []
        for row in rows:
            item = dict(row)
            item["reasons"] = json.loads(item.pop("reasons_json"))
            item["top_processes"] = json.loads(item.pop("top_processes_json"))
            result.append(item)
        return result

    def get_culprit_leaderboard(self, limit: int = 10) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                    culprit_name,
                    COUNT(*) AS spike_count,
                    ROUND(MAX(cpu_pct), 1) AS peak_system_cpu,
                    ROUND(MAX(culprit_cpu_pct), 1) AS peak_proc_cpu,
                    ROUND(MAX(culprit_io_mbps), 2) AS peak_proc_io,
                    SUM(CASE WHEN culprit_scope = 'background' THEN 1 ELSE 0 END) AS background_count,
                    SUM(CASE WHEN culprit_scope = 'foreground' THEN 1 ELSE 0 END) AS foreground_count,
                    MAX(ts) AS last_seen_ts
                FROM spikes
                GROUP BY culprit_name
                ORDER BY spike_count DESC, peak_proc_cpu DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_stats(self) -> dict:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total_spikes,
                    SUM(CASE WHEN culprit_scope = 'background' THEN 1 ELSE 0 END) AS background_spikes,
                    SUM(CASE WHEN culprit_scope = 'foreground' THEN 1 ELSE 0 END) AS foreground_spikes
                FROM spikes
                """
            ).fetchone()
            sample_count = self._conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
        return {
            "total_spikes": int(row["total_spikes"] or 0),
            "background_spikes": int(row["background_spikes"] or 0),
            "foreground_spikes": int(row["foreground_spikes"] or 0),
            "sample_count": int(sample_count),
        }

    def clear_spikes(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM spikes")
            self._conn.commit()
