"""Live server stats for the Server page: CPU, memory, load, uptime and disks.

CPU, memory, load and uptime come from `/proc` inside the dashboard's container – a
container sees the host's figures there. Disks come from `df` on the host through the
host helper, at most once a minute. Nothing is stored: there is no history.
"""
import asyncio
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app import hostexec

log = logging.getLogger(__name__)

SAMPLE_GAP = 0.5          # seconds between the two CPU samples of a first request
_FRESH_SAMPLE = 1.0       # a previous sample younger than this gives too short a window
_OLD_SAMPLE = 30.0        # one older than this no longer means "the last few seconds"
DISK_TTL = timedelta(seconds=60)
DF_TIMEOUT = 30
DF_SCRIPT = "df -P -B1 -x tmpfs -x devtmpfs -x overlay -x squashfs -x efivarfs"
DISKS_FAILED = "Couldn't read the disks"

_sleep = asyncio.sleep    # tests replace it


@dataclass(frozen=True)
class CpuSample:
    busy: int
    total: int


def _read(proc: str, name: str) -> str:
    with open(os.path.join(proc, name), encoding="ascii", errors="replace") as f:
        return f.read()


def read_cpu(proc: str = "/proc") -> CpuSample:
    """The first `cpu ` line of `stat`: idle is idle + iowait, total the first 8 fields."""
    for line in _read(proc, "stat").splitlines():
        if line.startswith("cpu "):
            fields = [int(v) for v in line.split()[1:9]]
            total = sum(fields)
            idle = fields[3] + (fields[4] if len(fields) > 4 else 0)
            return CpuSample(busy=total - idle, total=total)
    raise OSError("No cpu line in /proc/stat")


def cpu_percent(prev: CpuSample, now: CpuSample) -> float | None:
    """Busy share of the time between two samples; None when no time passed."""
    total = now.total - prev.total
    if total <= 0:
        return None
    return round(max(0.0, min(100.0, (now.busy - prev.busy) * 100 / total)), 1)


def read_memory(proc: str = "/proc") -> dict:
    """Memory and swap in bytes; used is MemTotal − MemAvailable."""
    values: dict[str, int] = {}
    for line in _read(proc, "meminfo").splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts:
            values[key.strip()] = int(parts[0]) * 1024
    total = values["MemTotal"]
    used = total - values.get("MemAvailable", values.get("MemFree", 0))
    swap_total = values.get("SwapTotal", 0)
    return {
        "total": total,
        "used": used,
        "percent": round(used * 100 / total, 1) if total else 0.0,
        "swap_total": swap_total,
        "swap_used": swap_total - values.get("SwapFree", swap_total),
    }


def read_load(proc: str = "/proc") -> tuple[float, float, float]:
    one, five, fifteen = _read(proc, "loadavg").split()[:3]
    return float(one), float(five), float(fifteen)


def read_uptime(proc: str = "/proc") -> float:
    return float(_read(proc, "uptime").split()[0])


def cpu_count() -> int:
    return os.cpu_count() or 1


def uptime_text(seconds: float) -> str:
    """"3 days, 4 h"; under a day "5 h, 7 min"."""
    seconds = int(seconds)
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days} day{'' if days == 1 else 's'}, {hours} h"
    if hours:
        return f"{hours} h, {minutes} min"
    return f"{minutes} min"


def parse_df(output: str) -> list[dict]:
    """Rows of `df -P -B1`: header, duplicate mounts, empty filesystems and anything that
    doesn't parse (error lines, a timeout note) are left out. The mount point is everything
    after the fifth field, so one with spaces stays whole."""
    disks, seen = [], set()
    for line in output.splitlines():
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        try:
            size, used = int(parts[1]), int(parts[2])
        except ValueError:
            continue  # the header, or a line that isn't a row
        mount = parts[5].strip()
        if size <= 0 or not mount.startswith("/") or mount in seen:
            continue
        seen.add(mount)
        disks.append({"mount": mount, "size": size, "used": used,
                      "percent": round(used * 100 / size, 1)})
    return disks


class DiskCache:
    """The last `df` from the host, read again at most once a minute, one read at a time."""

    def __init__(self) -> None:
        self.disks: list[dict] | None = None
        self.fetched: datetime | None = None
        self.error: str | None = None
        self.refreshing = False

    def get(self, now: datetime) -> tuple[list[dict] | None, datetime | None]:
        return self.disks, self.fetched

    def stale(self, now: datetime) -> bool:
        return self.fetched is None or now - self.fetched >= DISK_TTL

    async def refresh(self, client, image: str | None = None, now: datetime | None = None) -> None:
        """Read the disks again unless a read is already running. Never raises: a failure
        keeps the last disks and waits a minute before trying again."""
        if self.refreshing:
            return
        self.refreshing = True
        try:
            if image is None:
                image = await asyncio.to_thread(hostexec.own_image, client)
            rc, output = await asyncio.to_thread(
                hostexec.run_on_host, client, image, DF_SCRIPT, DF_TIMEOUT)
            disks = parse_df(output)
            if not disks:
                raise RuntimeError(f"df gave no disks (exit code {rc}): "
                                   f"{hostexec.last_lines(output, 2)}")
            self.disks, self.error = disks, None
        except Exception:  # noqa: BLE001 – the page shows the last disks or says it failed
            log.warning("Couldn't read the server's disks", exc_info=True)
            self.error = DISKS_FAILED
        finally:
            self.fetched = now or datetime.now(timezone.utc)
            self.refreshing = False


class CpuSampler:
    """CPU use since the previous request; the first request samples twice, 0.5 s apart."""

    def __init__(self) -> None:
        self.prev: CpuSample | None = None
        self.prev_at = 0.0
        self.last: float | None = None

    async def percent(self) -> float | None:
        """Raises OSError when /proc can't be read."""
        now_at = time.monotonic()
        if self.prev is not None and now_at - self.prev_at < _FRESH_SAMPLE:
            return self.last  # another viewer asked a moment ago
        if self.prev is None or now_at - self.prev_at > _OLD_SAMPLE:
            self.prev, self.prev_at = read_cpu(), now_at
            await _sleep(SAMPLE_GAP)
            now_at = time.monotonic()
        now = read_cpu()
        pct = cpu_percent(self.prev, now)
        if pct is not None:
            self.prev, self.prev_at, self.last = now, now_at, pct
        return pct if pct is not None else self.last
