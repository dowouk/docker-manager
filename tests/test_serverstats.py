"""Live server stats: /proc readers, df parsing and the disk cache."""
import asyncio
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from app import hostexec, serverstats
from app.serverstats import CpuSample, DiskCache


def fake_proc(tmp_path, **files):
    proc = tmp_path / "proc"
    proc.mkdir(exist_ok=True)
    for name, text in files.items():
        (proc / name).write_text(text)
    return str(proc)


STAT_1 = ("cpu  100 0 100 700 100 0 0 0 0 0\n"
          "cpu0 50 0 50 350 50 0 0 0 0 0\n"
          "intr 12345\n")
# +100 user, +0 system, +250 idle, +50 iowait: 100 busy out of 400.
STAT_2 = "cpu  200 0 100 950 150 0 0 0 0 0\ncpu0 1 1 1 1 1 1 1 1 0 0\n"


def test_read_cpu_and_percent(tmp_path):
    first = serverstats.read_cpu(fake_proc(tmp_path, stat=STAT_1))
    assert first == CpuSample(busy=200, total=1000)
    second = serverstats.read_cpu(fake_proc(tmp_path, stat=STAT_2))
    assert serverstats.cpu_percent(first, second) == 25.0
    assert serverstats.cpu_percent(second, second) is None


def test_cpu_percent_rounds_to_one_place():
    assert serverstats.cpu_percent(CpuSample(0, 0), CpuSample(1, 3)) == 33.3


def test_read_memory(tmp_path):
    proc = fake_proc(tmp_path, meminfo=(
        "MemTotal:        8000000 kB\n"
        "MemFree:          500000 kB\n"
        "MemAvailable:    2000000 kB\n"
        "SwapTotal:       1000000 kB\n"
        "SwapFree:         750000 kB\n"
    ))
    mem = serverstats.read_memory(proc)
    assert mem == {
        "total": 8_000_000 * 1024, "used": 6_000_000 * 1024, "percent": 75.0,
        "swap_total": 1_000_000 * 1024, "swap_used": 250_000 * 1024,
    }


def test_read_memory_without_swap(tmp_path):
    proc = fake_proc(tmp_path, meminfo="MemTotal: 1000 kB\nMemAvailable: 1000 kB\n")
    mem = serverstats.read_memory(proc)
    assert mem["percent"] == 0.0 and mem["swap_total"] == 0 and mem["swap_used"] == 0


def test_read_load_and_uptime(tmp_path):
    proc = fake_proc(tmp_path, loadavg="0.52 0.58 0.59 1/389 12345\n",
                     uptime="273600.42 1000000.00\n")
    assert serverstats.read_load(proc) == (0.52, 0.58, 0.59)
    assert serverstats.read_uptime(proc) == 273600.42
    assert serverstats.cpu_count() >= 1


def test_readers_raise_without_proc(tmp_path):
    missing = str(tmp_path / "nowhere")
    for reader in (serverstats.read_cpu, serverstats.read_memory, serverstats.read_load,
                   serverstats.read_uptime):
        with pytest.raises(OSError):
            reader(missing)


DF = """Filesystem        1-blocks         Used    Available Capacity Mounted on
/dev/sda1      105088212992  52544106496  47160926208      53% /
/dev/sda2        1023303680    204660736    748797952      22% /boot
/dev/sdb1     2000000000000 1900000000000 100000000000     95% /mnt/My Disk
/dev/sda1      105088212992  52544106496  47160926208      53% /
none                      0            0            0       -  /proc/sys/fs/binfmt_misc
garbage line
Timed out after 30 s"""


def test_parse_df():
    disks = serverstats.parse_df(DF)
    assert disks == [
        {"mount": "/", "size": 105088212992, "used": 52544106496, "percent": 50.0},
        {"mount": "/boot", "size": 1023303680, "used": 204660736, "percent": 20.0},
        {"mount": "/mnt/My Disk", "size": 2000000000000, "used": 1900000000000, "percent": 95.0},
    ]


def test_df_script_leaves_out_pseudo_filesystems():
    for fs in ("tmpfs", "devtmpfs", "overlay", "squashfs", "efivarfs"):
        assert f"-x {fs}" in serverstats.DF_SCRIPT


async def test_disk_cache_single_flight_and_staleness(monkeypatch):
    calls = []
    release = threading.Event()

    def fake_run(client, image, script, timeout=300, env=None):
        calls.append((image, script, timeout))
        release.wait(5)
        return 0, DF

    monkeypatch.setattr(hostexec, "run_on_host", fake_run)
    monkeypatch.setattr(hostexec, "own_image", lambda client: "sha256:own")
    cache = DiskCache()
    t0 = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    assert cache.get(t0) == (None, None)
    assert cache.stale(t0)

    first = asyncio.create_task(cache.refresh(object(), now=t0))
    await asyncio.sleep(0.05)
    second = asyncio.create_task(cache.refresh(object(), now=t0))
    await asyncio.sleep(0.05)
    release.set()
    await asyncio.gather(first, second)

    assert len(calls) == 1
    assert calls[0][1] == serverstats.DF_SCRIPT and calls[0][2] <= 60
    disks, fetched = cache.get(t0)
    assert [d["mount"] for d in disks] == ["/", "/boot", "/mnt/My Disk"] and fetched == t0
    assert not cache.stale(t0 + timedelta(seconds=59))
    assert cache.stale(t0 + timedelta(seconds=61))


async def test_disk_cache_failure_is_kept_quiet_and_waits_a_minute(monkeypatch):
    calls = []

    def broken(client):
        calls.append(client)
        raise hostexec.HostExecError("The dashboard couldn't find its own container")

    monkeypatch.setattr(hostexec, "own_image", broken)
    cache = DiskCache()
    t0 = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    await cache.refresh(object(), now=t0)  # never raises
    assert cache.get(t0) == (None, t0)
    assert cache.error == "Couldn't read the disks"
    assert not cache.stale(t0 + timedelta(seconds=30))


async def test_disk_cache_keeps_rows_when_df_complains(monkeypatch):
    monkeypatch.setattr(hostexec, "own_image", lambda client: "sha256:own")
    monkeypatch.setattr(hostexec, "run_on_host",
                        lambda *a, **k: (1, "df: /run/user/1000/doc: Operation not permitted\n" + DF))
    cache = DiskCache()
    t0 = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    await cache.refresh(object(), now=t0)
    disks, _ = cache.get(t0)
    assert len(disks) == 3 and cache.error is None


def test_sampler_waits_once_then_uses_the_previous_sample(monkeypatch):
    samples = iter([CpuSample(0, 0), CpuSample(50, 100), CpuSample(80, 200)])
    monkeypatch.setattr(serverstats, "read_cpu", lambda proc="/proc": next(samples))
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(serverstats, "_sleep", fake_sleep)
    monkeypatch.setattr(serverstats, "SAMPLE_GAP", 0.5)  # conftest zeroes it
    sampler = serverstats.CpuSampler()
    clock = [100.0]
    monkeypatch.setattr(serverstats.time, "monotonic", lambda: clock[0])
    assert asyncio.run(sampler.percent()) == 50.0
    assert slept == [0.5]
    clock[0] += 5
    assert asyncio.run(sampler.percent()) == 30.0
    assert slept == [0.5]


def test_sampler_without_proc_raises_without_waiting(monkeypatch):
    def missing(proc="/proc"):
        raise FileNotFoundError(proc)

    monkeypatch.setattr(serverstats, "read_cpu", missing)
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(serverstats, "_sleep", fake_sleep)
    with pytest.raises(OSError):
        asyncio.run(serverstats.CpuSampler().percent())
    assert slept == []


def test_uptime_text():
    assert serverstats.uptime_text(3 * 86400 + 4 * 3600 + 59) == "3 days, 4 h"
    assert serverstats.uptime_text(86400 + 60) == "1 day, 0 h"
    assert serverstats.uptime_text(5 * 3600 + 7 * 60) == "5 h, 7 min"
    assert serverstats.uptime_text(42) == "0 min"
