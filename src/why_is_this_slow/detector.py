"""Spike detection and culprit attribution engine."""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass

from why_is_this_slow.collector import MetricsSnapshot, ProcessSample


@dataclass
class SpikeThresholds:
    """Configurable thresholds for flagging system spikes."""

    cpu_pct: float = 65.0
    cpu_delta_pct: float = 35.0
    ram_pct: float = 85.0
    disk_mbps: float = 40.0
    net_mbps: float = 25.0
    cooldown_seconds: float = 4.0
    max_core_pct: float = 95.0
    swap_pct: float = 80.0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class SpikeEvent:
    """A detected performance spike with culprit attribution."""

    ts: float
    iso_time: str
    severity: str
    reasons: list[str]
    cpu_pct: float
    ram_pct: float
    disk_mbps: float
    net_mbps: float
    culprit_name: str
    culprit_pid: int | None
    culprit_cpu_pct: float
    culprit_io_mbps: float
    culprit_scope: str  # "foreground" or "background"
    active_process: str
    active_window: str
    top_processes: list[dict]
    summary: str
    max_core_pct: float = 0.0
    swap_pct: float = 0.0
    culprit_process_count: int = 1
    diagnosis: str = ""


class SpikeDetector:
    """Evaluates snapshots against static thresholds and rolling CPU baselines."""

    def __init__(self, thresholds: SpikeThresholds | None = None, baseline_window: int = 20) -> None:
        self.thresholds = thresholds or SpikeThresholds()
        self._cpu_history: deque[float] = deque(maxlen=baseline_window)
        self._last_spike_ts: float = 0.0

    def update_thresholds(self, **kwargs: float) -> SpikeThresholds:
        for key, value in kwargs.items():
            if hasattr(self.thresholds, key) and value is not None:
                setattr(self.thresholds, key, float(value))
        return self.thresholds

    def evaluate(self, snap: MetricsSnapshot) -> SpikeEvent | None:
        """Inspect a snapshot and return a SpikeEvent if a spike occurred."""
        baseline_cpu = (
            sum(self._cpu_history) / len(self._cpu_history)
            if len(self._cpu_history) >= 5
            else None
        )
        self._cpu_history.append(snap.cpu_pct)

        disk_total = round(snap.disk_read_mbps + snap.disk_write_mbps, 2)
        net_total = round(snap.net_sent_mbps + snap.net_recv_mbps, 2)
        t = self.thresholds

        reasons: list[str] = []
        if snap.cpu_pct >= t.cpu_pct:
            reasons.append(f"CPU {snap.cpu_pct:.0f}%")
        elif baseline_cpu is not None and (snap.cpu_pct - baseline_cpu) >= t.cpu_delta_pct and snap.cpu_pct >= 40.0:
            reasons.append(f"CPU Surge +{snap.cpu_pct - baseline_cpu:.0f}%")

        if snap.max_core_pct >= t.max_core_pct and snap.cpu_pct < t.cpu_pct:
            reasons.append(f"Single-Core {snap.max_core_pct:.0f}%")

        if snap.ram_pct >= t.ram_pct:
            reasons.append(f"RAM {snap.ram_pct:.0f}%")
        if snap.swap_pct >= t.swap_pct:
            reasons.append(f"Swap {snap.swap_pct:.0f}%")
        if disk_total >= t.disk_mbps:
            reasons.append(f"Disk {disk_total:.1f} MB/s")
        if net_total >= t.net_mbps:
            reasons.append(f"Net {net_total:.1f} MB/s")

        if not reasons:
            return None

        if (snap.ts - self._last_spike_ts) < t.cooldown_seconds:
            return None
        self._last_spike_ts = snap.ts

        severity = self._classify_severity(snap, disk_total, net_total, len(reasons))
        culprit, proc_count = self._pick_culprit(snap, disk_total, t)

        culprit_scope = self._determine_scope(culprit, snap)
        top_dicts = [asdict(p) for p in snap.top_processes]

        window_label = snap.active_window or snap.active_process or "desktop"
        if len(window_label) > 48:
            window_label = window_label[:45] + "..."

        count_suffix = f" ×{proc_count}" if proc_count > 1 else ""
        summary = (
            f"{', '.join(reasons)} — {culprit.name}{count_suffix} "
            f"({culprit_scope}) while in {snap.active_process}"
        )
        diagnosis = self._build_diagnosis(snap, culprit, proc_count, disk_total, t)

        return SpikeEvent(
            ts=snap.ts,
            iso_time=snap.iso_time,
            severity=severity,
            reasons=reasons,
            cpu_pct=snap.cpu_pct,
            ram_pct=snap.ram_pct,
            disk_mbps=disk_total,
            net_mbps=net_total,
            culprit_name=culprit.name,
            culprit_pid=culprit.pid,
            culprit_cpu_pct=culprit.cpu_pct,
            culprit_io_mbps=culprit.io_mbps,
            culprit_scope=culprit_scope,
            active_process=snap.active_process,
            active_window=window_label,
            top_processes=top_dicts,
            summary=summary,
            max_core_pct=snap.max_core_pct,
            swap_pct=snap.swap_pct,
            culprit_process_count=proc_count,
            diagnosis=diagnosis,
        )

    def _classify_severity(
        self, snap: MetricsSnapshot, disk_total: float, net_total: float, reason_count: int
    ) -> str:
        t = self.thresholds
        if (
            snap.cpu_pct >= max(t.cpu_pct + 20, 88.0)
            or snap.ram_pct >= 93.0
            or snap.swap_pct >= 92.0
            or disk_total >= t.disk_mbps * 2.5
            or reason_count >= 3
        ):
            return "critical"
        if (
            reason_count >= 2
            or snap.cpu_pct >= t.cpu_pct + 10
            or snap.max_core_pct >= 98.0
            or disk_total >= t.disk_mbps * 1.5
        ):
            return "spike"
        return "elevated"

    @staticmethod
    def _pick_culprit(
        snap: MetricsSnapshot, disk_total: float, thresholds: SpikeThresholds
    ) -> tuple[ProcessSample, int]:
        disk_dominant = disk_total >= 30.0 and snap.cpu_pct < 55.0
        mem_dominant = (
            (snap.ram_pct >= thresholds.ram_pct or snap.swap_pct >= thresholds.swap_pct)
            and snap.cpu_pct < 55.0
            and not disk_dominant
        )

        if snap.process_groups:
            if disk_dominant:
                grp = max(snap.process_groups, key=lambda g: (g.total_io_mbps, g.total_cpu_pct))
            elif mem_dominant:
                grp = max(snap.process_groups, key=lambda g: (g.total_mem_mb, g.total_cpu_pct))
            else:
                grp = max(
                    snap.process_groups,
                    key=lambda g: (g.total_cpu_pct, g.total_io_mbps, g.total_mem_mb),
                )
            return (
                ProcessSample(
                    pid=grp.top_pid,
                    name=grp.name,
                    cpu_pct=grp.total_cpu_pct,
                    mem_mb=grp.total_mem_mb,
                    io_mbps=grp.total_io_mbps,
                ),
                grp.process_count,
            )

        if not snap.top_processes:
            return (
                ProcessSample(
                    pid=snap.active_pid or 0,
                    name=snap.active_process or "system",
                    cpu_pct=snap.cpu_pct,
                    mem_mb=0.0,
                    io_mbps=disk_total,
                ),
                1,
            )

        if disk_dominant:
            return max(snap.top_processes, key=lambda p: (p.io_mbps, p.cpu_pct)), 1
        if mem_dominant:
            return max(snap.top_processes, key=lambda p: (p.mem_mb, p.cpu_pct)), 1
        return max(snap.top_processes, key=lambda p: (p.cpu_pct, p.io_mbps, p.mem_mb)), 1

    @staticmethod
    def _build_diagnosis(
        snap: MetricsSnapshot,
        culprit: ProcessSample,
        proc_count: int,
        disk_total: float,
        thresholds: SpikeThresholds,
    ) -> str:
        notes: list[str] = []
        subject = f"{culprit.name} ({proc_count} processes)" if proc_count > 1 else culprit.name
        if snap.max_core_pct >= thresholds.max_core_pct and snap.cpu_pct < thresholds.cpu_pct:
            notes.append(
                f"Single-core saturation ({snap.max_core_pct:.0f}% peak core while total CPU is {snap.cpu_pct:.0f}%) driven by {subject}."
            )
        elif disk_total >= thresholds.disk_mbps and snap.cpu_pct < 55.0:
            notes.append(f"Disk I/O bottleneck ({disk_total:.1f} MB/s) attributed to {subject} ({culprit.io_mbps:.1f} MB/s).")
        elif snap.ram_pct >= thresholds.ram_pct or snap.swap_pct >= thresholds.swap_pct:
            notes.append(
                f"Memory/swap pressure (RAM {snap.ram_pct:.0f}%, Swap {snap.swap_pct:.0f}%) led by {subject} ({culprit.mem_mb:.0f} MB)."
            )
        else:
            notes.append(f"Resource surge driven by {subject} ({culprit.cpu_pct:.1f}% CPU, {culprit.mem_mb:.0f} MB RAM).")

        if snap.on_battery is True:
            notes.append("Running on battery power (power-throttling possible).")
        return " ".join(notes)

    @staticmethod
    def _determine_scope(culprit: ProcessSample, snap: MetricsSnapshot) -> str:
        if snap.active_pid is not None and culprit.pid == snap.active_pid:
            return "foreground"
        if culprit.name.lower() == snap.active_process.lower():
            return "foreground"
        return "background"
