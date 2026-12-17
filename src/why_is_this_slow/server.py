"""FastAPI server and background telemetry loop for Why Is This Slow?."""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Query
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field

from why_is_this_slow.collector import MetricsSnapshot, SystemCollector
from why_is_this_slow.detector import SpikeDetector, SpikeThresholds
from why_is_this_slow.reporting import (
    redact_spike_dict,
    render_csv_spikes,
    render_markdown_report,
    render_prometheus_metrics,
)
from why_is_this_slow.storage import TelemetryStore

STATIC_DIR = Path(__file__).resolve().parent / "static"
DEFAULT_DB_PATH = Path.cwd() / "data" / "telemetry.db"


class ThresholdUpdate(BaseModel):
    cpu_pct: float | None = Field(default=None, ge=10, le=100)
    cpu_delta_pct: float | None = Field(default=None, ge=5, le=90)
    ram_pct: float | None = Field(default=None, ge=20, le=100)
    disk_mbps: float | None = Field(default=None, ge=1, le=5000)
    net_mbps: float | None = Field(default=None, ge=1, le=5000)
    cooldown_seconds: float | None = Field(default=None, ge=1, le=60)
    max_core_pct: float | None = Field(default=None, ge=50, le=100)
    swap_pct: float | None = Field(default=None, ge=20, le=100)


class ProfilerRuntime:
    """Holds collector, detector, and storage state for the running server."""

    def __init__(
        self,
        db_path: Path,
        poll_interval: float = 1.0,
        redact_window_titles: bool = False,
    ) -> None:
        self.poll_interval = poll_interval
        self.collector = SystemCollector(top_n=8, redact_window_titles=redact_window_titles)
        self.detector = SpikeDetector(SpikeThresholds())
        self.store = TelemetryStore(db_path)
        self.latest_snapshot: MetricsSnapshot | None = None
        self._stress_running = False

    def tick_once(self) -> MetricsSnapshot:
        snap = self.collector.collect()
        self.latest_snapshot = snap
        self.store.record_sample(snap)
        spike = self.detector.evaluate(snap)
        if spike is not None:
            self.store.record_spike(spike)
        return snap


def create_app(
    db_path: str | Path | None = None,
    enable_sampler: bool = True,
    poll_interval: float = 1.0,
    redact_window_titles: bool = False,
) -> FastAPI:
    """Create and configure the FastAPI application."""
    resolved_db = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    runtime = ProfilerRuntime(
        resolved_db,
        poll_interval=poll_interval,
        redact_window_titles=redact_window_titles,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task: asyncio.Task | None = None
        if enable_sampler:
            # Take an immediate initial sample so /api/live is populated right away.
            await asyncio.to_thread(runtime.tick_once)

            async def _sampler_loop() -> None:
                while True:
                    await asyncio.sleep(runtime.poll_interval)
                    try:
                        await asyncio.to_thread(runtime.tick_once)
                    except Exception:
                        # Never crash the telemetry loop on transient OS process errors.
                        continue

            task = asyncio.create_task(_sampler_loop())
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            runtime.store.close()

    app = FastAPI(title="Why Is This Slow?", version="0.1.0", lifespan=lifespan)
    app.state.runtime = runtime

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/live")
    def get_live(window: int = Query(default=90, ge=10, le=300)) -> dict:
        snap = runtime.latest_snapshot
        if snap is None:
            snap = runtime.tick_once()
        return {
            "current": snap.to_dict(),
            "history": runtime.store.get_recent_samples(limit=window),
            "thresholds": runtime.detector.thresholds.to_dict(),
            "stats": runtime.store.get_stats(),
        }

    @app.get("/api/spikes")
    def get_spikes(
        limit: int = Query(default=50, ge=1, le=200),
        scope: str = Query(default="all", pattern="^(all|foreground|background)$"),
    ) -> dict:
        return {
            "spikes": runtime.store.get_spikes(limit=limit, scope=scope),
            "stats": runtime.store.get_stats(),
        }

    @app.get("/api/leaderboard")
    def get_leaderboard(limit: int = Query(default=10, ge=1, le=50)) -> dict:
        return {"culprits": runtime.store.get_culprit_leaderboard(limit=limit)}

    @app.get("/api/settings")
    def get_settings() -> dict:
        return {"thresholds": runtime.detector.thresholds.to_dict()}

    @app.post("/api/settings")
    def update_settings(payload: ThresholdUpdate) -> dict:
        updated = runtime.detector.update_thresholds(**payload.model_dump())
        return {"thresholds": updated.to_dict()}

    @app.post("/api/spikes/clear")
    def clear_spikes() -> dict:
        runtime.store.clear_spikes()
        return {"ok": True}

    @app.get("/metrics", include_in_schema=False)
    def prometheus_metrics() -> PlainTextResponse:
        snap = runtime.latest_snapshot
        if snap is None:
            snap = runtime.tick_once()
        body = render_prometheus_metrics(snap.to_dict(), runtime.store.get_stats())
        return PlainTextResponse(body, media_type="text/plain; version=0.0.4; charset=utf-8")

    @app.get("/api/export/markdown")
    def export_markdown(
        limit: int = Query(default=50, ge=1, le=500),
        redact: bool = Query(default=True),
    ) -> PlainTextResponse:
        snap = runtime.latest_snapshot.to_dict() if runtime.latest_snapshot is not None else None
        md = render_markdown_report(
            stats=runtime.store.get_stats(),
            leaderboard=runtime.store.get_culprit_leaderboard(limit=15),
            spikes=runtime.store.get_spikes(limit=limit, scope="all"),
            current=snap,
            redact_windows=redact,
        )
        return PlainTextResponse(
            md,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="why-is-this-slow-report.md"'},
        )

    @app.get("/api/export/csv")
    def export_csv(
        limit: int = Query(default=100, ge=1, le=1000),
        redact: bool = Query(default=True),
    ) -> PlainTextResponse:
        csv_text = render_csv_spikes(
            runtime.store.get_spikes(limit=limit, scope="all"),
            redact_windows=redact,
        )
        return PlainTextResponse(
            csv_text,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="why-is-this-slow-spikes.csv"'},
        )

    @app.get("/api/export/json")
    def export_json(
        limit: int = Query(default=100, ge=1, le=1000),
        redact: bool = Query(default=True),
    ) -> dict:
        spikes = [
            redact_spike_dict(s, redact_windows=redact)
            for s in runtime.store.get_spikes(limit=limit, scope="all")
        ]
        return {
            "stats": runtime.store.get_stats(),
            "leaderboard": runtime.store.get_culprit_leaderboard(limit=15),
            "spikes": spikes,
            "redacted": redact,
        }

    @app.post("/api/simulate-spike")
    async def simulate_spike() -> dict:
        """Spawn a bounded 1.8s CPU burst to verify live spike detection."""
        if runtime._stress_running:
            return {"status": "already_running"}

        runtime._stress_running = True
        workers = min(os.cpu_count() or 4, 6)
        code = (
            "import time\n"
            "end = time.monotonic() + 1.8\n"
            "while time.monotonic() < end:\n"
            "    sum(x * x for x in range(12000))\n"
        )

        async def _run_burst() -> None:
            procs: list[subprocess.Popen] = []
            try:
                for _ in range(workers):
                    procs.append(subprocess.Popen([sys.executable, "-c", code]))
                await asyncio.to_thread(lambda: [p.wait(timeout=5) for p in procs])
            finally:
                for p in procs:
                    if p.poll() is None:
                        p.kill()
                runtime._stress_running = False

        asyncio.create_task(_run_burst())
        return {"status": "started", "workers": workers, "duration_seconds": 1.8}

    return app
