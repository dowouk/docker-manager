from pathlib import Path

from app.osupdates import (
    Package,
    parse_apt_simulate,
    parse_dnf_check_update,
    parse_dnf_transaction,
    parse_os_release,
)

FIXTURES = Path(__file__).parent / "fixtures" / "os"


def fx(name: str) -> str:
    return (FIXTURES / name).read_text()


def test_apt_simulate_upgrades():
    upgrades, removals = parse_apt_simulate(fx("apt_sim_upgrade.txt"))
    assert removals == []
    assert (
        Package("openssl", "3.0.11-1~deb12u2", "3.0.15-1~deb12u1", "Debian-Security:12/stable-security")
        in upgrades
    )
    kernel = [p for p in upgrades if p.name == "linux-image-6.1.0-21-arm64"]
    assert kernel == [Package("linux-image-6.1.0-21-arm64", None, "6.1.90-1", "Debian:12.6/stable")]
    tzdata = next(p for p in upgrades if p.name == "tzdata")
    assert tzdata.repo == "Debian:12.8/stable"
    assert len(upgrades) == 5


def test_apt_simulate_autoremove():
    upgrades, removals = parse_apt_simulate(fx("apt_sim_autoremove.txt"))
    assert upgrades == []
    assert Package("linux-image-6.1.0-18-amd64", "6.1.76-1", None, None) in removals
    assert len(removals) == 2


def test_dnf4_check_update_stops_at_obsoleting_and_joins_wrapped():
    pkgs = parse_dnf_check_update(fx("dnf4_check_update.txt"))
    names = [p.name for p in pkgs]
    assert names == ["kernel-core", "openssl", "openssl-libs", "NetworkManager-config-server", "tzdata"]
    assert "grub2-tools" not in names
    wrapped = [p for p in pkgs if p.name == "NetworkManager-config-server"]
    assert wrapped == [Package("NetworkManager-config-server", None, "1:1.48.10-2.el9_5", "baseos")]
    assert pkgs[0] == Package("kernel-core", None, "5.14.0-503.14.1.el9_5", "baseos")


def test_dnf5_check_update():
    pkgs = parse_dnf_check_update(fx("dnf5_check_update.txt"))
    assert [p.name for p in pkgs] == ["kernel-core", "openssl", "tzdata"]
    assert pkgs[0] == Package("kernel-core", None, "5.14.0-503.14.1.el9_5", "baseos")
    assert pkgs[2] == Package("tzdata", None, "2024b-1.el9", "appstream")


def test_dnf_transaction_autoremove_dnf4_and_dnf5():
    a = parse_dnf_transaction(fx("dnf4_autoremove.txt"))
    b = parse_dnf_transaction(fx("dnf5_autoremove.txt"))
    assert [p.name for p in a] == [
        "kernel-core", "libnsl2", "tcl", "python3-sphinxcontrib-applehelp-documentation",
    ]
    assert [p.name for p in b] == [p.name for p in a[:3]]
    assert a[3] == Package("python3-sphinxcontrib-applehelp-documentation", "1.0.2-9.el9", None, "@appstream")
    assert a[0] == Package("kernel-core", "5.14.0-427.13.1.el9_4", None, "@baseos")
    assert b[2] == Package("tcl", "1:8.6.10-7.el9", None, "@System")


def test_dnf_transaction_oldinstallonly():
    pkgs = parse_dnf_transaction(fx("dnf_oldinstallonly.txt"))
    assert pkgs == [
        Package("kernel-core", "5.14.0-427.13.1.el9_4", None, "@baseos"),
        Package("kernel-core", "5.14.0-427.20.1.el9_4", None, "@baseos"),
    ]


def test_dnf_transaction_nothing_to_remove():
    assert parse_dnf_transaction(fx("dnf_oldinstallonly_none.txt")) == []
    assert parse_dnf_transaction("No old installonly packages found for removal.") == []


def test_apt_simulate_odd_brackets():
    # Item 8: an arch with no repo, and a version on its own, in the brackets.
    out = (
        "Inst foo [0.9] (1.0 [arm64])\n"
        "Inst bar (2.0)\n"
        "Inst baz [1] (2 Debian:12/stable [amd64])\n"
    )
    upgrades, _ = parse_apt_simulate(out)
    assert upgrades == [
        Package("foo", "0.9", "1.0", None),
        Package("bar", None, "2.0", None),
        Package("baz", "1", "2", "Debian:12/stable"),
    ]


def test_dnf_any_arch_token():
    # Item 7: arches beyond a fixed list (riscv64, x86_64_v2) still parse.
    dnf4 = (
        "Last metadata expiration check: 0:01:00 ago on Sat 29 Nov 2026 09:02:11 GMT.\n\n"
        "kernel-core.riscv64                5.14.0-503.el9          baseos\n"
        "openssl.x86_64_v2                  1:3.2.2-6.el9           baseos\n"
        "very-long-package-name.x86_64_v2\n"
        "                                   2.0-1.el9               appstream\n"
    )
    assert [(p.name, p.new) for p in parse_dnf_check_update(dnf4)] == [
        ("kernel-core", "5.14.0-503.el9"), ("openssl", "1:3.2.2-6.el9"),
        ("very-long-package-name", "2.0-1.el9"),
    ]
    dnf5 = (
        "Available upgrades\n"
        " kernel-core            riscv64   5.14.0-503.el9  baseos\n"
        " openssl                x86_64_v2 1:3.2.2-6.el9   baseos\n"
    )
    assert [p.name for p in parse_dnf_check_update(dnf5)] == ["kernel-core", "openssl"]
    removing = (
        "Removing:\n"
        " kernel-core      riscv64     5.14.0-427.el9      @baseos       64 M\n"
        " a-very-long-name-that-wraps\n"
        "                  x86_64_v2   1.0-1.el9           @appstream    1 M\n"
    )
    assert parse_dnf_transaction(removing) == [
        Package("kernel-core", "5.14.0-427.el9", None, "@baseos"),
        Package("a-very-long-name-that-wraps", "1.0-1.el9", None, "@appstream"),
    ]


def test_parsers_ignore_garbage():
    junk = "random\nnoise\n"
    assert parse_apt_simulate(junk) == ([], [])
    assert parse_dnf_check_update(junk) == []
    assert parse_dnf_transaction(junk) == []
    assert parse_os_release(junk) is None


def test_parse_os_release():
    text = 'NAME="AlmaLinux"\nPRETTY_NAME="AlmaLinux 9.5 (Teal Serval)"\n'
    assert parse_os_release(text) == "AlmaLinux 9.5 (Teal Serval)"
    assert parse_os_release("PRETTY_NAME=Alpine\n") == "Alpine"


# --- refresh -----------------------------------------------------------------

from datetime import datetime, timedelta, timezone  # noqa: E402

import pytest  # noqa: E402

from app import osupdates  # noqa: E402
from app.hostexec import HostExecError  # noqa: E402
from app.osupdates import BUSY, NOT_SUPPORTED, OsStatus, load_status, refresh  # noqa: E402
from app.store import Store  # noqa: E402

NOW = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
DEBIAN = 'PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\nID=debian\n'
ROCKY = 'PRETTY_NAME="Rocky Linux 9.5 (Blue Onyx)"\nID=rocky\n'


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "t.db"))


def fake_host(monkeypatch, *results):
    """Make run_on_host return the scripted results in order (or raise them)."""
    calls = []
    queue = list(results)

    def fake(client, image, script, timeout=300, env=None):
        calls.append(script)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr("app.hostexec.run_on_host", fake)
    return calls


def apt_listing(reboot="yes"):
    return (
        fx("apt_sim_upgrade.txt") + "\n@@autoremove@@\n" + fx("apt_sim_autoremove.txt")
        + f"\n@@reboot@@\n{reboot}\n"
    )


def dnf_listing(rc=100, reboot="no", old=None):
    return (
        (fx("dnf4_check_update.txt") if rc == 100 else "") + f"\n@@rc={rc}@@\n"
        "@@autoremove@@\n" + fx("dnf4_autoremove.txt")
        + "\n@@oldkernels@@\n" + (old if old is not None else fx("dnf_oldinstallonly.txt"))
        + f"\n@@reboot@@\n{reboot}\n"
    )


async def test_refresh_apt_lists_updates_autoremove_and_reboot(monkeypatch, store):
    calls = fake_host(monkeypatch, (0, "apt\n" + DEBIAN), (0, apt_listing()))
    status = await refresh(None, "img", store, NOW)
    assert calls[0] == osupdates.DETECT_SCRIPT
    assert calls[1] == osupdates.LIST_SCRIPTS["apt"]
    assert status.manager == "apt"
    assert status.os_name == "Debian GNU/Linux 12 (bookworm)"
    assert len(status.updates) == 5
    assert len(status.autoremove) == 2
    assert status.old_kernels == []
    assert status.reboot_needed is True
    assert status.error is None
    assert status.checked_at == NOW
    assert load_status(store) == status


async def test_refresh_dnf_rc_100_means_updates(monkeypatch, store):
    fake_host(monkeypatch, (0, "dnf\n" + ROCKY), (0, dnf_listing(100)))
    status = await refresh(None, "img", store, NOW)
    assert status.manager == "dnf"
    assert [p.name for p in status.updates][:2] == ["kernel-core", "openssl"]
    assert len(status.autoremove) == 4
    assert len(status.old_kernels) > 0
    assert status.reboot_needed is False
    assert status.error is None


async def test_refresh_dnf_rc_0_means_none(monkeypatch, store):
    fake_host(monkeypatch, (0, "dnf\n" + ROCKY), (0, dnf_listing(0)))
    status = await refresh(None, "img", store, NOW)
    assert status.updates == []
    assert status.error is None


async def test_refresh_dnf_oldinstallonly_nothing_is_empty_not_error(monkeypatch, store):
    fake_host(monkeypatch, (0, "dnf\n" + ROCKY),
              (1, dnf_listing(0, old=fx("dnf_oldinstallonly_none.txt"))))
    status = await refresh(None, "img", store, NOW)
    assert status.old_kernels == []
    assert status.error is None


async def test_refresh_dnf_reboot_unknown_is_none(monkeypatch, store):
    fake_host(monkeypatch, (0, "dnf\n" + ROCKY), (0, dnf_listing(100, reboot="unknown")))
    status = await refresh(None, "img", store, NOW)
    assert status.reboot_needed is None


async def test_refresh_dnf_bad_check_update_rc_is_error(monkeypatch, store):
    out = "Error: Failed to download metadata\n\n@@rc=1@@\n@@autoremove@@\n@@oldkernels@@\n@@reboot@@\nno\n"
    fake_host(monkeypatch, (0, "dnf\n" + ROCKY), (0, out))
    status = await refresh(None, "img", store, NOW)
    assert "Failed to download metadata" in status.error
    assert status.raw == out


async def test_refresh_unsupported_host(monkeypatch, store):
    fake_host(monkeypatch, (0, "none\n" + DEBIAN))
    status = await refresh(None, "img", store, NOW)
    assert status.error == NOT_SUPPORTED
    assert status.manager is None
    assert load_status(store) == status


async def test_refresh_apt_lock_keeps_previous_list(monkeypatch, store):
    fake_host(monkeypatch, (0, "apt\n" + DEBIAN), (0, apt_listing()))
    first = await refresh(None, "img", store, NOW)
    later = NOW + timedelta(hours=1)
    fake_host(monkeypatch, (0, "apt\n" + DEBIAN),
              (100, "E: Could not get lock /var/lib/apt/lists/lock\n"))
    status = await refresh(None, "img", store, later)
    assert status.error == BUSY
    assert status.updates == first.updates
    assert status.autoremove == first.autoremove
    assert status.checked_at == later
    assert status.raw and "Could not get lock" in status.raw
    assert load_status(store) == status


async def test_refresh_apt_other_failure_reports_last_five_lines(monkeypatch, store):
    out = "\n".join(f"line {i}" for i in range(1, 9)) + "\n\n"
    fake_host(monkeypatch, (0, "apt\n" + DEBIAN), (100, out))
    status = await refresh(None, "img", store, NOW)
    assert status.error == "line 4 | line 5 | line 6 | line 7 | line 8"


async def test_refresh_helper_failure_reported(monkeypatch, store):
    fake_host(monkeypatch, HostExecError("boom"))
    status = await refresh(None, "img", store, NOW)
    assert status.error == "boom"


async def test_refresh_transport_error_reported_and_previous_kept(monkeypatch, store):
    fake_host(monkeypatch, (0, "apt\n" + DEBIAN), (0, apt_listing()))
    first = await refresh(None, "img", store, NOW)
    fake_host(monkeypatch, (0, "apt\n" + DEBIAN), ConnectionError("socket gone"))
    status = await refresh(None, "img", store, NOW + timedelta(hours=1))
    assert status.error == "socket gone"
    assert status.updates == first.updates


async def test_refresh_keeps_raw_output_when_it_parses(monkeypatch, store):
    # Item 2: the raw output is always kept, so odd lines can still be seen.
    listing = apt_listing()
    fake_host(monkeypatch, (0, "apt\n" + DEBIAN), (0, listing))
    status = await refresh(None, "img", store, NOW)
    assert status.error is None
    assert status.raw == listing


async def test_refresh_raw_output_keeps_the_tail_of_long_output(monkeypatch, store):
    listing = "x" * 100_000 + "\n" + apt_listing()
    fake_host(monkeypatch, (0, "apt\n" + DEBIAN), (0, listing))
    status = await refresh(None, "img", store, NOW)
    assert len(status.raw) <= 64 * 1024 + 100
    assert status.raw.endswith(listing[-1000:])


async def test_refresh_dnf_rc_100_with_nothing_read_is_an_error(monkeypatch, store):
    fake_host(monkeypatch, (0, "dnf\n" + ROCKY), (0, dnf_listing(100)))
    first = await refresh(None, "img", store, NOW)
    odd = "Some new dnf layout nobody has seen\n@@rc=100@@\n@@autoremove@@\n@@oldkernels@@\n@@reboot@@\nno\n"
    fake_host(monkeypatch, (0, "dnf\n" + ROCKY), (0, odd))
    status = await refresh(None, "img", store, NOW + timedelta(hours=1))
    assert status.error == osupdates.UNREADABLE
    assert status.updates == first.updates
    assert status.autoremove == first.autoremove
    assert status.raw == odd


async def test_refresh_apt_count_mismatch_is_an_error(monkeypatch, store):
    fake_host(monkeypatch, (0, "apt\n" + DEBIAN), (0, apt_listing()))
    first = await refresh(None, "img", store, NOW)
    listing = apt_listing().replace("4 upgraded, 1 newly installed", "6 upgraded, 1 newly installed")
    fake_host(monkeypatch, (0, "apt\n" + DEBIAN), (0, listing))
    status = await refresh(None, "img", store, NOW + timedelta(hours=1))
    assert status.error == osupdates.UNREADABLE
    assert status.updates == first.updates
    assert status.raw == listing


async def test_refresh_apt_without_summary_line_is_fine(monkeypatch, store):
    listing = apt_listing().replace("4 upgraded, 1 newly installed, 0 to remove and 0 not upgraded.\n", "")
    fake_host(monkeypatch, (0, "apt\n" + DEBIAN), (0, listing))
    status = await refresh(None, "img", store, NOW)
    assert status.error is None
    assert len(status.updates) == 5


@pytest.mark.parametrize("section_error", [
    "Error: Failed to download metadata for repo 'baseos'",
    "Waiting for process with pid 4242 to finish.",
    "Failed to obtain rpm transaction lock",
])
@pytest.mark.parametrize("section", ["autoremove", "oldkernels"])
async def test_refresh_dnf_section_error_keeps_that_list(monkeypatch, store, section, section_error):
    # Item 9: an error in one section must not wipe that section's previous list.
    fake_host(monkeypatch, (0, "dnf\n" + ROCKY), (0, dnf_listing(100)))
    first = await refresh(None, "img", store, NOW)
    if section == "autoremove":
        listing = dnf_listing(0).replace(fx("dnf4_autoremove.txt"), section_error + "\n")
    else:
        listing = dnf_listing(0, old=section_error + "\n")
    fake_host(monkeypatch, (0, "dnf\n" + ROCKY), (1, listing))
    status = await refresh(None, "img", store, NOW + timedelta(hours=1))
    assert status.updates == []  # the part that did work is fresh
    if section == "autoremove":
        assert status.autoremove == first.autoremove
        assert status.old_kernels == first.old_kernels
    else:
        assert status.old_kernels == first.old_kernels
        assert status.autoremove == first.autoremove
    assert section_error.split(" ")[0] in status.error
    assert status.raw == listing


async def test_refresh_dnf_sections_nothing_to_do_are_empty(monkeypatch, store):
    listing = dnf_listing(0, old=fx("dnf_oldinstallonly_none.txt")).replace(
        fx("dnf4_autoremove.txt"), "Dependencies resolved.\nNothing to do.\nComplete!\n")
    fake_host(monkeypatch, (0, "dnf\n" + ROCKY), (1, listing))
    status = await refresh(None, "img", store, NOW)
    assert status.error is None
    assert status.autoremove == [] and status.old_kernels == []


@pytest.mark.parametrize("old", [
    "Error: No old installonly packages found for removal.\n",
    "Last metadata expiration check: 0:01:00 ago.\nError: No old installonly packages found for removal.\n",
])
async def test_refresh_dnf_no_old_kernels_error_line_is_an_empty_list(monkeypatch, store, old):
    # dnf4 raises "nothing to remove" as an error; it is still an empty list (Review Focus 2).
    fake_host(monkeypatch, (0, "dnf\n" + ROCKY), (1, dnf_listing(0, old=old)))
    status = await refresh(None, "img", store, NOW)
    assert status.error is None
    assert status.old_kernels == []


async def test_refresh_detect_failure_is_an_error_not_unsupported(monkeypatch, store):
    # Item 10: the detect script failing is not proof the server has no package manager.
    fake_host(monkeypatch, (0, "apt\n" + DEBIAN), (0, apt_listing()))
    first = await refresh(None, "img", store, NOW)
    fake_host(monkeypatch, (126, "nsenter: cannot open /proc/1/ns/mnt: Permission denied\n"))
    status = await refresh(None, "img", store, NOW + timedelta(hours=1))
    assert status.error != NOT_SUPPORTED
    assert "Permission denied" in status.error
    assert status.manager == "apt"
    assert status.updates == first.updates


async def test_refresh_detect_nonzero_with_clean_answer_still_counts(monkeypatch, store):
    # No /etc/os-release makes the script exit 1, but its first line is still the answer.
    fake_host(monkeypatch, (1, "none\n"))
    status = await refresh(None, "img", store, NOW)
    assert status.error == NOT_SUPPORTED


def test_load_status_none_when_nothing_stored(store):
    assert load_status(store) is None


def test_load_status_survives_garbage(store):
    store.set_meta("os_status", "{not json")
    assert load_status(store) is None


def test_status_json_round_trip():
    s = OsStatus(NOW, "dnf", "Rocky", [Package("a", "1", "2", "r")], [], [], None, "e", "raw")
    assert OsStatus.from_json(s.to_json()) == s


import os  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize("dnf_rc, standalone_rc, expected", [
    (1, None, "yes"),
    (0, None, "no"),
    (2, 1, "yes"),
    (2, None, "unknown"),
])
def test_dnf_reboot_probe(tmp_path, dnf_rc, standalone_rc, expected):
    def stub(name, rc):
        path = tmp_path / name
        path.write_text(f"#!/bin/sh\nexit {rc}\n")
        path.chmod(0o755)

    stub("dnf", dnf_rc)
    if standalone_rc is not None:
        stub("needs-restarting", standalone_rc)
    bash = shutil.which("bash")
    # The stubs come first; the system dirs give bash its basics (no real dnf there).
    out = subprocess.run(
        [bash, "-c", osupdates.DNF_REBOOT_PROBE], capture_output=True, text=True,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
    )
    assert out.stdout.strip() == expected


# --- running a change -------------------------------------------------------------

from app.osupdates import ACTION_SCRIPTS, APT_ENV, os_job, reattach_job  # noqa: E402
from app.updaters import UpdateFailed  # noqa: E402


class LogCtx:
    def __init__(self, job_id=42):
        self.job_id = job_id
        self.text = ""

    def log(self, text):
        self.text += text


def fake_unit(monkeypatch, rc, output=""):
    calls = {}

    def start(client, image, job_id, script, env):
        calls["start"] = (job_id, script, env)

    async def follow(ctx, client, image, job_id, timeout=3600):
        calls["follow"] = (job_id, timeout)
        ctx.log(output)
        return rc

    monkeypatch.setattr("app.hostexec.start_unit", start)
    monkeypatch.setattr("app.hostexec.follow_unit", follow)
    return calls


def test_action_scripts_apt_options():
    apt = [s for (m, _), s in ACTION_SCRIPTS.items() if m == "apt"]
    assert len(apt) == 2
    for script in apt:
        assert "--force-confold" in script and "--force-confdef" in script
        assert "DPkg::Lock::Timeout=300" in script
    assert ("apt", "os_oldkernels") not in ACTION_SCRIPTS
    assert ACTION_SCRIPTS[("dnf", "os_upgrade")] == "dnf -y upgrade"
    assert ACTION_SCRIPTS[("dnf", "os_autoremove")] == "dnf -y autoremove"
    assert ACTION_SCRIPTS[("dnf", "os_oldkernels")] == "dnf -y remove --oldinstallonly"
    assert ACTION_SCRIPTS[("apt", "os_upgrade")].endswith("upgrade --with-new-pkgs")
    assert APT_ENV == {"DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_MODE": "a"}


async def test_os_job_runs_unit_and_follows_it(monkeypatch):
    calls = fake_unit(monkeypatch, 0, "Upgraded\n")
    ctx = LogCtx()
    await os_job("client", "img", "apt", "os_upgrade")(ctx)
    script = ACTION_SCRIPTS[("apt", "os_upgrade")]
    assert calls["start"] == (42, script, APT_ENV)
    assert calls["follow"] == (42, 3600)
    assert ctx.text == f"Running on the server: {script}\nUpgraded\n"


async def test_os_job_dnf_has_no_apt_env(monkeypatch):
    calls = fake_unit(monkeypatch, 0)
    await os_job("client", "img", "dnf", "os_autoremove")(LogCtx())
    assert calls["start"] == (42, "dnf -y autoremove", {})


async def test_os_job_failure_message(monkeypatch):
    fake_unit(monkeypatch, 1, "E: broken\n")
    with pytest.raises(UpdateFailed) as e:
        await os_job("client", "img", "dnf", "os_upgrade")(LogCtx())
    assert str(e.value) == "The package manager stopped with exit code 1 – see the log above"


async def test_os_job_oldkernels_nothing_to_remove_is_success(monkeypatch):
    fake_unit(monkeypatch, 1, "No old installonly packages found for removal.\n")
    ctx = LogCtx()
    await os_job("client", "img", "dnf", "os_oldkernels")(ctx)
    assert ctx.text.endswith("Nothing to remove\n")


async def test_os_job_other_action_with_that_text_still_fails(monkeypatch):
    fake_unit(monkeypatch, 1, "No old installonly packages found for removal.\n")
    with pytest.raises(UpdateFailed):
        await os_job("client", "img", "dnf", "os_autoremove")(LogCtx())


async def test_reattach_job_follows_again(monkeypatch):
    calls = fake_unit(monkeypatch, 0, "Done\n")
    ctx = LogCtx(job_id=9)
    await reattach_job("client", "img")(ctx)
    assert calls["follow"] == (9, 3600)
    assert "start" not in calls
    assert ctx.text == (
        "The dashboard restarted – following the job on the server again from the start\nDone\n"
    )


async def test_reattach_job_failure(monkeypatch):
    fake_unit(monkeypatch, 2)
    with pytest.raises(UpdateFailed, match="exit code 2"):
        await reattach_job("client", "img")(LogCtx())
