from datetime import datetime

from app.checker import CheckResult
from app.images import UnusedSummary
from app.osupdates import NOT_SUPPORTED, OsStatus, Package
from app.view import nav_counts, package_tags, server_attention, server_verdict


def pkg(name, repo=None):
    return Package(name, "1", "2", repo)


def status(manager="apt", updates=(), autoremove=(), kernels=(), reboot=False, error=None):
    return OsStatus(datetime(2026, 1, 1), manager, "Ubuntu", list(updates), list(autoremove),
                    list(kernels), reboot, error=error)


def result(unused=None):
    r = CheckResult.__new__(CheckResult)
    r.unused_images = unused
    return r


# server_verdict

def test_verdict_unchecked():
    v = server_verdict(None)
    assert (v.state, v.headline) == ("unchecked", "Not checked yet")


def test_verdict_unsupported():
    v = server_verdict(status(manager=None, error=NOT_SUPPORTED))
    assert (v.state, v.headline) == ("unsupported", "Not supported on this server")


def test_verdict_error_with_no_manager_is_an_error():
    v = server_verdict(status(manager=None, error="Couldn't detect"))
    assert (v.state, v.headline) == ("error", "Couldn't check the server")


def test_verdict_error():
    v = server_verdict(status(error="boom"))
    assert (v.state, v.headline) == ("error", "Couldn't check the server")


def test_verdict_updates_singular_and_plural():
    assert server_verdict(status(updates=[pkg("a")])).headline == "1 update waiting"
    v = server_verdict(status(updates=[pkg("a"), pkg("b")]))
    assert (v.state, v.headline) == ("updates", "2 updates waiting")


def test_verdict_updates_win_over_reboot():
    v = server_verdict(status(updates=[pkg("a")], reboot=True))
    assert v.state == "updates"


def test_verdict_reboot():
    v = server_verdict(status(reboot=True))
    assert (v.state, v.headline) == ("reboot", "Reboot needed")


def test_verdict_current():
    v = server_verdict(status())
    assert (v.state, v.headline) == ("current", "Server is up to date")


# server_attention

def test_attention_none_and_unsupported_are_empty():
    assert server_attention(None) == []
    assert server_attention(status(manager=None, error=NOT_SUPPORTED)) == []


def test_attention_error_returns_single_row_only():
    rows = server_attention(status(updates=[pkg("a")], reboot=True, error="apt failed"))
    assert len(rows) == 1
    assert rows[0].state == "os-error"
    assert "apt failed" in rows[0].text


def test_attention_apt_rows():
    rows = server_attention(status(
        updates=[pkg("openssl"), pkg("libssl3t64"), pkg("docker-ce"), pkg("a"), pkg("b")],
        autoremove=[pkg("x"), pkg("y")], reboot=True, kernels=[pkg("k")]))
    assert {r.state for r in rows} == {"os"}
    by_badge = {r.badge: r for r in rows}
    ups = by_badge["OS updates"]
    assert ups.name == "5 OS updates waiting"
    assert ups.text == "openssl, libssl3t64, docker-ce and 2 more"
    assert by_badge["Reboot"].name == "Reboot needed"
    assert by_badge["Autoremove"].name == "2 packages to autoremove"
    assert "Old kernels" not in by_badge  # apt: dnf only


def test_attention_three_or_fewer_names_have_no_more_suffix():
    rows = server_attention(status(updates=[pkg("a"), pkg("b"), pkg("c")]))
    assert rows[0].text == "a, b, c"
    assert rows[0].name == "3 OS updates waiting"


def test_attention_single_update_and_autoremove_wording():
    rows = server_attention(status(updates=[pkg("a")], autoremove=[pkg("x")]))
    assert rows[0].name == "1 OS update waiting"
    assert rows[1].name == "1 package to autoremove"


def test_attention_dnf_old_kernels():
    rows = server_attention(status(manager="dnf", kernels=[pkg("k1"), pkg("k2")]))
    assert len(rows) == 1
    assert rows[0].badge == "Old kernels"
    assert rows[0].state == "os"
    assert rows[0].name == "2 old kernels to remove"


def test_attention_nothing_to_do_is_empty():
    assert server_attention(status()) == []


# nav_counts

def test_nav_counts_none():
    assert nav_counts(None, None) == {"server": 0, "images": 0}


def test_nav_counts_unsupported_and_unused_none():
    assert nav_counts(status(manager=None, error=NOT_SUPPORTED), result(None)) == {"server": 0, "images": 0}


def test_nav_counts_values():
    s = status(updates=[pkg("a"), pkg("b")], reboot=True)
    assert nav_counts(s, result(UnusedSummary(3, 100))) == {"server": 2, "images": 3}


def test_nav_counts_error_status_hides_server():
    assert nav_counts(status(error="boom", updates=[pkg("a")]), None)["server"] == 0


# package_tags

def test_package_tags_docker():
    for name in ("docker-ce", "docker-ce-cli", "containerd.io", "moby-engine",
                 "docker.io", "containerd", "runc"):
        assert package_tags(pkg(name), "apt") == ["restarts Docker"]


def test_package_tags_security_apt_only():
    assert package_tags(pkg("openssl", "noble-security"), "apt") == ["security"]
    assert package_tags(pkg("openssl", "noble-security"), "dnf") == []
    assert package_tags(pkg("openssl", "noble-updates"), "apt") == []
    assert package_tags(pkg("openssl", None), "apt") == []


def test_package_tags_order():
    assert package_tags(pkg("docker-ce", "x-security"), "apt") == ["restarts Docker", "security"]
