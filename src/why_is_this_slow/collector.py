"""System metrics and per-process resource collector."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

import psutil

from why_is_this_slow.win32_context import get_foreground_context

_MB = 1024 * 1024
_GB = 1024 * 1024 * 1024


@dataclass(frozen=True)
class ProcessSample:
    """Resource snapshot for a single process."""

    pid: int
    name: str
    cpu_pct: float
    mem_mb: float
    io_mbps: float
    ppid: int | None = None
    parent_name: str = ""


@dataclass(frozen=True)
class ProcessGroupSample:
    """Aggregated resource snapshot across processes sharing a binary name."""

    name: str
    process_count: int
    total_cpu_pct: float
    total_mem_mb: float
    total_io_mbps: float
    top_pid: int


@dataclass(frozen=True)
class MetricsSnapshot:
    """Full system and active-window snapshot for one sampling tick."""

    ts: float
    iso_time: str
    cpu_pct: float
    ram_pct: float
    ram_used_gb: float
    ram_total_gb: float
    disk_read_mbps: float
    disk_write_mbps: float
    net_sent_mbps: float
    net_recv_mbps: float
    active_pid: int | None
    active_process: str
    active_window: str
    top_processes: list[ProcessSample]
    max_core_pct: float = 0.0
    per_core_pct: list[float] = field(default_factory=list)
    swap_pct: float = 0.0
    cpu_freq_mhz: float | None = None
    battery_pct: float | None = None
    on_battery: bool | None = None
    process_groups: list[ProcessGroupSample] = field(default_factory=list)

    def to_dict(self) -> dict:
        data = asdict(self)
        return data


class SystemCollector:
    """Stateful collector that computes delta I/O rates and per-process CPU."""

    def __init__(self, top_n: int = 6, redact_window_titles: bool = False) -> None:
        self.top_n = top_n
        self.redact_window_titles = redact_window_titles
        self._cpu_count = psutil.cpu_count(logical=True) or 1
        self._last_time = time.monotonic()
        self._last_disk = psutil.disk_io_counters()
        self._last_net = psutil.net_io_counters()
        self._proc_io_cache: dict[int, tuple[int, float]] = {}

        # Prime cpu_percent counters so the first real tick is meaningful.
        psutil.cpu_percent(interval=None)
        psutil.cpu_percent(interval=None, percpu=True)
        for proc in psutil.process_iter(["pid"]):
            try:
                proc.cpu_percent(interval=None)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

    def collect(self) -> MetricsSnapshot:
        """Capture one instantaneous snapshot of system + foreground state."""
        now_mono = time.monotonic()
        dt = max(now_mono - self._last_time, 0.1)
        self._last_time = now_mono

        cpu_pct = round(psutil.cpu_percent(interval=None), 1)
        per_core = [round(v, 1) for v in psutil.cpu_percent(interval=None, percpu=True)]
        max_core_pct = max(per_core, default=cpu_pct)

        mem = psutil.virtual_memory()
        ram_pct = round(mem.percent, 1)
        ram_used_gb = round(mem.used / _GB, 2)
        ram_total_gb = round(mem.total / _GB, 2)

        try:
            swap_pct = round(psutil.swap_memory().percent, 1)
        except Exception:
            swap_pct = 0.0

        cpu_freq_mhz: float | None = None
        try:
            freq = psutil.cpu_freq()
            if freq is not None and freq.current:
                cpu_freq_mhz = round(float(freq.current), 0)
        except Exception:
            cpu_freq_mhz = None

        battery_pct: float | None = None
        on_battery: bool | None = None
        try:
            batt = psutil.sensors_battery()
            if batt is not None:
                battery_pct = round(float(batt.percent), 1)
                on_battery = not bool(batt.power_plugged)
        except Exception:
            battery_pct = None
            on_battery = None

        disk_now = psutil.disk_io_counters()
        disk_read_mbps, disk_write_mbps = self._delta_mbps(
            self._last_disk,
            disk_now,
            dt,
            "read_bytes",
            "write_bytes",
        )
        self._last_disk = disk_now

        net_now = psutil.net_io_counters()
        net_sent_mbps, net_recv_mbps = self._delta_mbps(
            self._last_net,
            net_now,
            dt,
            "bytes_sent",
            "bytes_recv",
        )
        self._last_net = net_now

        fg = get_foreground_context()
        active_window = "[redacted]" if (self.redact_window_titles and fg.window_title) else fg.window_title
        top_processes, process_groups = self._collect_top_processes(dt, now_mono)

        return MetricsSnapshot(
            ts=time.time(),
            iso_time=datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            cpu_pct=cpu_pct,
            ram_pct=ram_pct,
            ram_used_gb=ram_used_gb,
            ram_total_gb=ram_total_gb,
            disk_read_mbps=disk_read_mbps,
            disk_write_mbps=disk_write_mbps,
            net_sent_mbps=net_sent_mbps,
            net_recv_mbps=net_recv_mbps,
            active_pid=fg.pid,
            active_process=fg.process_name,
            active_window=active_window,
            top_processes=top_processes,
            max_core_pct=max_core_pct,
            per_core_pct=per_core,
            swap_pct=swap_pct,
            cpu_freq_mhz=cpu_freq_mhz,
            battery_pct=battery_pct,
            on_battery=on_battery,
            process_groups=process_groups,
        )

    @staticmethod
    def _delta_mbps(prev, curr, dt: float, attr_a: str, attr_b: str) -> tuple[float, float]:
        if prev is None or curr is None:
            return 0.0, 0.0
        da = max(getattr(curr, attr_a, 0) - getattr(prev, attr_a, 0), 0)
        db = max(getattr(curr, attr_b, 0) - getattr(prev, attr_b, 0), 0)
        return round(da / _MB / dt, 2), round(db / _MB / dt, 2)

    def _collect_top_processes(
        self, dt: float, now_mono: float
    ) -> tuple[list[ProcessSample], list[ProcessGroupSample]]:
        samples: list[ProcessSample] = []
        seen_pids: set[int] = set()
        pid_names: dict[int, str] = {}
        raw_entries: list[tuple[int, int | None, str, float, float, float]] = []

        for proc in psutil.process_iter(["pid", "ppid", "name", "memory_info"]):
            try:
                pid = proc.info["pid"]
                if pid == 0:
                    continue
                seen_pids.add(pid)
                name = proc.info.get("name") or f"pid:{pid}"
                ppid = proc.info.get("ppid")
                pid_names[pid] = name
                raw_cpu = proc.cpu_percent(interval=None)
                norm_cpu = round(min(raw_cpu / self._cpu_count, 100.0), 1)
                mem_info = proc.info.get("memory_info")
                mem_mb = round((mem_info.rss / _MB) if mem_info else 0.0, 1)

                io_mbps = 0.0
                try:
                    io = proc.io_counters()
                    total_io = io.read_bytes + io.write_bytes
                    prev = self._proc_io_cache.get(pid)
                    if prev is not None:
                        prev_bytes, prev_t = prev
                        io_dt = max(now_mono - prev_t, 0.1)
                        io_mbps = round(max(total_io - prev_bytes, 0) / _MB / io_dt, 2)
                    self._proc_io_cache[pid] = (total_io, now_mono)
                except (psutil.AccessDenied, psutil.NoSuchProcess, AttributeError):
                    pass

                raw_entries.append((pid, ppid, name, norm_cpu, mem_mb, io_mbps))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        groups_acc: dict[str, dict] = {}
        for pid, ppid, name, norm_cpu, mem_mb, io_mbps in raw_entries:
            parent_name = pid_names.get(ppid, "") if ppid else ""
            samples.append(
                ProcessSample(
                    pid=pid,
                    name=name,
                    cpu_pct=norm_cpu,
                    mem_mb=mem_mb,
                    io_mbps=io_mbps,
                    ppid=ppid,
                    parent_name=parent_name,
                )
            )
            key = name.lower()
            grp = groups_acc.get(key)
            if grp is None:
                groups_acc[key] = {
                    "name": name,
                    "count": 1,
                    "cpu": norm_cpu,
                    "mem": mem_mb,
                    "io": io_mbps,
                    "top_pid": pid,
                    "top_score": (norm_cpu, io_mbps, mem_mb),
                }
            else:
                grp["count"] += 1
                grp["cpu"] += norm_cpu
                grp["mem"] += mem_mb
                grp["io"] += io_mbps
                score = (norm_cpu, io_mbps, mem_mb)
                if score > grp["top_score"]:
                    grp["top_pid"] = pid
                    grp["top_score"] = score

        # Prune exited processes from cache to prevent unbounded growth.
        stale = [pid for pid in self._proc_io_cache if pid not in seen_pids]
        for pid in stale:
            self._proc_io_cache.pop(pid, None)

        samples.sort(key=lambda p: (p.cpu_pct, p.io_mbps, p.mem_mb), reverse=True)
        groups = [
            ProcessGroupSample(
                name=g["name"],
                process_count=g["count"],
                total_cpu_pct=round(min(g["cpu"], 100.0), 1),
                total_mem_mb=round(g["mem"], 1),
                total_io_mbps=round(g["io"], 2),
                top_pid=g["top_pid"],
            )
            for g in groups_acc.values()
        ]
        groups.sort(key=lambda g: (g.total_cpu_pct, g.total_io_mbps, g.total_mem_mb), reverse=True)
        return samples[: self.top_n], groups[: self.top_n]
