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
