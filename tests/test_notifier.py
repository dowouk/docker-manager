"""Notifier: sending, failure isolation, check alerts, update de-duplication, digest."""
import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.checker import CheckResult, ContainerStatus, MailcowStatus, Status
from app.inventory import ContainerInfo
from app.keys import SecretBox
from app.notify import notifier as notifier_mod
from app.notify.channels import Channel, ChannelStore
from app.notify.notifier import Notifier, check_failed, current_updates
from app.notify.providers import NO_ANSWER, REJECTED
from app.store import Store
from notify_fakes import FakeProvider, failing, providers_for

NOW = datetime(2026, 10, 17, 7, 0, tzinfo=timezone.utc)
ACS = {"connection_string": "endpoint=https://x;accesskey=TOPSECRET", "sender": "from@x.com"}


def cs(name, st=Status.UP_TO_DATE, image="nginx:1.25", **kw):
    c = ContainerInfo(
        id=name, name=name, image_ref=image, image_id="sha256:img",
        running_repo_digests=["nginx@sha256:aaaaaaaaaaaaaaaaaaaa"],
        local_tag_image_id="sha256:img", project="site", working_dir="/x",
        config_files=[], service=name, state="running", is_self=False,
    )
    return ContainerStatus(container=c, status=st, **kw)


def result(*containers, mailcow=None):
    return CheckResult(NOW, list(containers), mailcow)


class Rig:
    def __init__(self, settings, tmp_path, provider=None):
        self.store = Store(str(tmp_path / "d.db"))
        self.channels = ChannelStore(self.store, SecretBox(b"k" * 32), lambda: settings)
        self.provider = provider or FakeProvider()
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
        self.bg: set = set()
        self.notifier = Notifier(self.store, self.channels, lambda: settings, self.http,
                                 providers_for(self.provider), background=self.bg,
                                 kind_labels={"build": "Image update"},
                                 updates_delay=timedelta(0))  # sent at once; see "held" tests

    def channel(self, name="Ops", events=("digest",), recipients=("a@x.com",)):
        return self.channels.save(
            Channel("", name, "acs", {}, list(recipients), set(events)), ACS, "admin")

    async def settle(self):
        await asyncio.gather(*list(self.bg), return_exceptions=True)

    @property
    def subjects(self):
        return [m.subject for _, m in self.provider.sent]


@pytest.fixture
def rig(settings, tmp_path):
    return Rig(settings, tmp_path)


# ---- sending ----

async def test_send_records_success_per_channel(rig):
    ch = rig.channel(events=("job_failed",))
    n = await rig.notifier.send("job_failed", ("S", "plain", "<p>h</p>"))
    assert n == 1
    config, msg = rig.provider.sent[0]
    assert (msg.subject, msg.recipients) == ("S", ("a@x.com",)) and config == ACS
    last = rig.notifier.last_result(ch.id)
    assert last["ok"] is True and last["reason"] is None and last["event"] == "job_failed"
    assert last["at"]


async def test_only_subscribed_channels_get_it(rig):
    rig.channel("A", events=("job_failed",))
    rig.channel("B", events=("digest",))
    assert await rig.notifier.send("job_failed", ("S", "p", "h")) == 1
    assert await rig.notifier.send("updates_found", ("S", "p", "h")) == 0


async def test_provider_error_is_recorded_and_never_raised(settings, tmp_path, caplog):
    rig = Rig(settings, tmp_path, failing())
    ch = rig.channel(events=("job_failed",))
    with caplog.at_level(logging.WARNING):
        assert await rig.notifier.send("job_failed", ("S", "p", "h")) == 0
    last = rig.notifier.last_result(ch.id)
    assert last["ok"] is False and last["reason"] == REJECTED
    assert "Notification to Ops failed (NotifyError)" in caplog.text


async def test_unexpected_exception_gets_a_fixed_reason_and_logs_type_only(
        settings, tmp_path, caplog):
    rig = Rig(settings, tmp_path, FakeProvider(fail=RuntimeError("accesskey=TOPSECRET")))
    ch = rig.channel(events=("job_failed",))
    with caplog.at_level(logging.DEBUG):
        assert await rig.notifier.send("job_failed", ("S", "p", "h")) == 0
    assert rig.notifier.last_result(ch.id)["reason"] == REJECTED
    assert "Notification to Ops failed (RuntimeError)" in caplog.text
    assert "TOPSECRET" not in caplog.text
    assert "TOPSECRET" not in json.dumps(rig.notifier.last_result(ch.id))


async def test_hanging_provider_times_out(settings, tmp_path, monkeypatch):
    rig = Rig(settings, tmp_path, FakeProvider(hang=True))
    monkeypatch.setattr(notifier_mod, "SEND_TIMEOUT", 0.05)
    ch = rig.channel(events=("job_failed",))
    started = time.monotonic()
    assert await rig.notifier.send("job_failed", ("S", "p", "h")) == 0
    assert time.monotonic() - started < 2
    assert rig.notifier.last_result(ch.id)["reason"] == NO_ANSWER


async def test_fire_returns_at_once_and_runs_in_background(settings, tmp_path):
    rig = Rig(settings, tmp_path, FakeProvider(hang=True))
    rig.channel(events=("job_failed",))
    rig.notifier.fire("job_failed", ("S", "p", "h"))  # sync: nothing to wait for
    assert len(rig.bg) == 1
    for task in list(rig.bg):
        task.cancel()
    await rig.settle()


async def test_fire_delivers(rig):
    rig.channel(events=("user_pending",))
    rig.notifier.user_pending("Alice", "alice@example.com")
    await rig.settle()
    assert "waiting for approval" in rig.subjects[0]
    assert "alice@example.com" in rig.provider.sent[0][1].plain


async def test_disabled_channel_is_skipped(rig):
    ch = rig.channel(events=("job_failed",))
    rig.channels.save(Channel(ch.id, ch.name, "acs", {}, ch.recipients, ch.events, False),
                      ACS, "admin")
    assert await rig.notifier.send("job_failed", ("S", "p", "h")) == 0


async def test_test_message_goes_to_one_channel_only(rig):
    a = rig.channel("A", events=())
    rig.channel("B", events=("digest",))
    assert await rig.notifier.test(a.id) is None
    assert len(rig.provider.sent) == 1 and "test notification" in rig.subjects[0]
    assert rig.notifier.last_result(a.id)["event"] == "test"
    assert await rig.notifier.test("nope") == "That channel no longer exists"


async def test_test_returns_fixed_reason(settings, tmp_path):
    rig = Rig(settings, tmp_path, failing("The email service refused the login"))
    ch = rig.channel(events=())
    assert await rig.notifier.test(ch.id) == "The email service refused the login"


# ---- failed-check rule ----

def test_check_failed_rule():
    assert check_failed(None) is True
    assert check_failed(result(cs("a", Status.ERROR), cs("b", Status.ERROR))) is True
    assert check_failed(result(cs("a", Status.ERROR), cs("b"))) is False
    assert check_failed(result()) is False
    assert check_failed(result(cs("a", Status.NOT_CHECKABLE))) is False
    # not-checkable containers don't count towards "all errored"
    assert check_failed(result(cs("a", Status.ERROR), cs("b", Status.NOT_CHECKABLE))) is True


async def test_alert_once_at_second_failure_then_one_recovery(rig):
    rig.channel(events=("check_failing",))
    bad = result(cs("a", Status.ERROR))
    good = result(cs("a"))
    n = rig.notifier
    n.after_check(bad, False)
    await rig.settle()
    assert rig.subjects == []
    n.after_check(None, True)  # raised / Docker unreachable
    await rig.settle()
    assert len(rig.subjects) == 1 and "failing" in rig.subjects[0]
    n.after_check(bad, False)  # third: no second alert
    await rig.settle()
    assert len(rig.subjects) == 1
    n.after_check(good, False)
    await rig.settle()
    assert len(rig.subjects) == 2 and "recovered" in rig.subjects[1]
    n.after_check(good, False)
    await rig.settle()
    assert len(rig.subjects) == 2


async def test_one_failure_then_good_sends_nothing_and_resets(rig):
    rig.channel(events=("check_failing",))
    n = rig.notifier
    n.after_check(result(cs("a", Status.ERROR)), False)
    n.after_check(result(cs("a")), False)
    n.after_check(result(cs("a", Status.ERROR)), False)  # counter restarted: still one failure
    await rig.settle()
    assert rig.subjects == []


async def test_single_image_error_is_not_a_failed_check(rig):
    rig.channel(events=("check_failing",))
    for _ in range(4):
        rig.notifier.after_check(result(cs("a", Status.ERROR), cs("b")), False)
    await rig.settle()
    assert rig.subjects == []


# ---- updates found ----

def test_current_updates_keys_and_signatures():
    r = result(
        cs("web", Status.NEWER_BUILD, remote_digest="sha256:new"),
        cs("db", minor_update="1.26", major_update="2.0"),
        cs("old", Status.NOT_CHECKABLE),
        mailcow=MailcowStatus(update_available=True, current_version="a", latest_release="b"),
    )
    assert current_updates(r) == {
        "web:build": "sha256:new", "db:minor": "1.26", "db:major": "2.0", "mailcow": "b"}
    assert current_updates(result(mailcow=MailcowStatus(error="x", update_available=True))) == {}


async def test_updates_found_notifies_once_per_new_update(rig):
    rig.channel(events=("updates_found",))
    n = rig.notifier
    first = result(cs("web", Status.NEWER_BUILD, remote_digest="d1"))
    n.after_check(first, False)
    await rig.settle()
    assert len(rig.subjects) == 1 and "1 new update available" in rig.subjects[0]
    n.after_check(first, False)  # same result again
    await rig.settle()
    assert len(rig.subjects) == 1
    n.after_check(result(cs("web", Status.NEWER_BUILD, remote_digest="d2")), False)
    await rig.settle()  # a newer digest for the same container
    assert len(rig.subjects) == 2
    n.after_check(result(cs("web")), False)  # fixed...
    n.after_check(result(cs("web", Status.NEWER_BUILD, remote_digest="d2")), False)
    await rig.settle()  # ...and back again
    assert len(rig.subjects) == 3


async def test_only_new_items_are_listed(rig):
    rig.channel(events=("updates_found",))
    n = rig.notifier
    n.after_check(result(cs("a", minor_update="1.1")), False)
    n.after_check(result(cs("a", minor_update="1.1"), cs("b", minor_update="2.1")), False)
    await rig.settle()
    second = rig.provider.sent[1][1].plain
    assert "b" in second and "2.1" in second and "1.1" not in second


async def test_errored_lookup_does_not_forget_a_notified_update(rig):
    rig.channel(events=("updates_found",))
    n = rig.notifier
    n.after_check(result(cs("a", minor_update="1.1"), cs("b")), False)
    n.after_check(result(cs("a", Status.ERROR), cs("b")), False)  # a's lookup failed
    n.after_check(result(cs("a", minor_update="1.1"), cs("b")), False)
    await rig.settle()
    assert len(rig.subjects) == 1


async def test_updates_tracked_even_when_nobody_subscribes_yet(rig):
    n = rig.notifier
    n.after_check(result(cs("a", minor_update="1.1")), False)
    rig.channel(events=("updates_found",))  # subscribes later: the old update stays quiet
    n.after_check(result(cs("a", minor_update="1.1")), False)
    await rig.settle()
    assert rig.subjects == []


# ---- updates found are held for an hour ----

@pytest.fixture
def held(settings, tmp_path):
    rig = Rig(settings, tmp_path)
    rig.now = NOW
    rig.notifier = Notifier(rig.store, rig.channels, lambda: settings, rig.http,
                            providers_for(rig.provider), background=rig.bg,
                            clock=lambda: rig.now)
    rig.channel(events=("updates_found",))
    return rig


def _stored(rig, r):
    rig.store.save_check(r.to_dict(), r.checked_at)
    rig.notifier.after_check(r, False)


async def test_new_update_waits_an_hour_then_sends(held):
    _stored(held, result(cs("web", minor_update="1.26")))
    held.now += timedelta(minutes=59)
    held.notifier.flush_updates()
    await held.settle()
    assert held.subjects == []
    held.now += timedelta(minutes=2)
    held.notifier.flush_updates()
    await held.settle()
    assert len(held.subjects) == 1 and "1 new update" in held.subjects[0]
    held.notifier.flush_updates()  # sent once only
    _stored(held, result(cs("web", minor_update="1.26")))
    held.now += timedelta(hours=2)
    held.notifier.flush_updates()
    await held.settle()
    assert len(held.subjects) == 1


async def test_update_applied_within_the_hour_is_never_sent(held):
    _stored(held, result(cs("web", minor_update="1.26"), cs("db", minor_update="16.3")))
    held.now += timedelta(minutes=10)
    _stored(held, result(cs("web"), cs("db", minor_update="16.3")))  # web was updated
    held.now += timedelta(hours=1)
    held.notifier.flush_updates()
    await held.settle()
    assert len(held.subjects) == 1
    plain = held.provider.sent[0][1].plain
    assert "db" in plain and "web" not in plain


async def test_update_replaced_within_the_hour_waits_for_its_own_hour(held):
    _stored(held, result(cs("web", Status.NEWER_BUILD, remote_digest="d1")))
    held.now += timedelta(minutes=30)
    _stored(held, result(cs("web", Status.NEWER_BUILD, remote_digest="d2")))
    held.now += timedelta(minutes=31)
    held.notifier.flush_updates()
    await held.settle()
    assert held.subjects == []
    held.now += timedelta(minutes=30)
    held.notifier.flush_updates()
    await held.settle()
    assert len(held.subjects) == 1


async def test_held_update_survives_a_failed_lookup(held):
    _stored(held, result(cs("web", minor_update="1.26"), cs("db")))
    _stored(held, result(cs("web", Status.ERROR), cs("db")))
    held.now += timedelta(hours=1)
    _stored(held, result(cs("web", minor_update="1.26"), cs("db")))
    await held.settle()
    assert len(held.subjects) == 1


def test_flush_with_nothing_held_reads_nothing(held, monkeypatch):
    monkeypatch.setattr(held.store, "latest_check", lambda: pytest.fail("must not read"))
    held.notifier.flush_updates()


# ---- jobs, users, digest ----

async def test_job_events_go_to_subscribed_channels_only(rig):
    rig.channel("Fail", events=("job_failed",))
    rig.channel("Win", events=("job_succeeded",))
    rig.notifier.job_finished("build", "web", "failed", "me@x.com", 7)
    await rig.settle()
    assert len(rig.provider.sent) == 1 and "failed" in rig.subjects[0]
    assert "https://dash.example.com/jobs/7" in rig.provider.sent[0][1].plain
    assert "Image update" in rig.provider.sent[0][1].plain
    rig.notifier.job_finished("build", "web", "succeeded", "me@x.com", 8)
    rig.notifier.job_finished("build", "web", "running", "me@x.com", 9)  # ignored
    await rig.settle()
    assert len(rig.provider.sent) == 2


async def test_digest_outcomes(rig, settings, tmp_path):
    assert await rig.notifier.digest(result(cs("a"))) == "skipped – no channel gets the digest"
    rig.channel(events=("digest",))
    assert await rig.notifier.digest(result(cs("a", minor_update="1.1"))) == "sent"
    assert "1 update available" in rig.subjects[0]
    (tmp_path / "q").mkdir()
    quiet = Rig(settings.model_copy(update={"digest_when_none": False}), tmp_path / "q")
    quiet.channel(events=("digest",))
    assert await quiet.notifier.digest(result(cs("a"))) == "skipped – nothing to report"


async def test_digest_includes_os_updates(rig, settings, tmp_path):
    from app.osupdates import OsStatus, Package
    status = OsStatus(NOW, "apt", "Ubuntu", [Package("curl", "1", "2", None)], [], [], True)
    rig.notifier._os_status = lambda: status
    rig.channel(events=("digest",))
    assert await rig.notifier.digest(result(cs("a"))) == "sent"
    assert "1 OS update waiting – reboot needed" in rig.provider.sent[0][1].plain
    (tmp_path / "q").mkdir()
    quiet = Rig(settings.model_copy(update={"digest_when_none": False}), tmp_path / "q")
    quiet.notifier._os_status = lambda: status
    quiet.channel(events=("digest",))
    assert await quiet.notifier.digest(result(cs("a"))) == "sent"


async def test_digest_reports_failure(settings, tmp_path):
    rig = Rig(settings, tmp_path, failing())
    rig.channel(events=("digest",))
    assert await rig.notifier.digest(result(cs("a", minor_update="1.1"))) == "failed"


# ---- upgraded install: env channel only ----

async def test_env_only_install_only_ever_sends_the_digest(settings, tmp_path, monkeypatch):
    monkeypatch.setenv("ACS_CONNECTION_STRING", ACS["connection_string"])
    monkeypatch.setenv("DIGEST_FROM", "env@x.com")
    monkeypatch.setenv("DIGEST_TO", "e@x.com")
    from app.config import Settings

    env = Settings(_env_file=None)
    rig = Rig(env, tmp_path)
    assert [c.id for c in rig.channels.list()] == ["env"]
    n = rig.notifier
    n.after_check(result(cs("a", minor_update="1.1")), False)
    n.after_check(None, True)
    n.after_check(None, True)
    n.after_check(result(cs("a")), False)
    n.job_finished("build", "web", "failed", "me", 1)
    n.job_finished("build", "web", "succeeded", "me", 2)
    n.user_pending("Alice", "alice@example.com")
    await rig.settle()
    assert rig.subjects == []
    assert await n.digest(result(cs("a", minor_update="1.1"))) == "sent"
    assert len(rig.subjects) == 1 and rig.provider.sent[0][1].recipients == ("e@x.com",)


async def test_unknown_notify_error_text_is_stored_as_rejected(settings, tmp_path):
    rig = Rig(settings, tmp_path, failing("accesskey=TOPSECRET leaked by a provider"))
    ch = rig.channel(events=("job_failed",))
    await rig.notifier.send("job_failed", ("S", "p", "h"))
    last = rig.notifier.last_result(ch.id)
    assert last["reason"] == REJECTED and "TOPSECRET" not in json.dumps(last)


async def test_unknown_provider_is_logged_and_recorded(settings, tmp_path, caplog):
    rig = Rig(settings, tmp_path)
    ch = rig.channel(events=("job_failed",))
    rig.notifier._providers = {}
    with caplog.at_level(logging.WARNING):
        assert await rig.notifier.send("job_failed", ("S", "p", "h")) == 0
    assert "Notification to Ops skipped (unknown provider)" in caplog.text
    assert rig.notifier.last_result(ch.id)["reason"] == notifier_mod.UNKNOWN_PROVIDER


# ---- skips, watch rules and layout (0.5) ----

from app.layout import LayoutProblem
from app.rules import RulesStore
from app.skips import SkipStore


def prob(key, container="web", detail="Bind mount outside /srv"):
    return LayoutProblem(key, container, "site", "bind_outside", detail, "hint", "problem")


def layout_result(*problems, containers=None):
    r = result(*(containers or [cs("web")]))
    r.layout = list(problems)
    return r


@pytest.fixture
def rig2(settings, tmp_path):
    rig = Rig(settings, tmp_path)
    rig.skips = SkipStore(rig.store)
    rig.rules = RulesStore(rig.store)
    rig.notifier = Notifier(rig.store, rig.channels, lambda: settings, rig.http,
                            providers_for(rig.provider), background=rig.bg,
                            skips_getter=lambda: rig.skips, rules_snapshot=rig.rules.snapshot,
                            updates_delay=timedelta(0))
    return rig


async def test_skipped_update_not_notified_nor_in_digest_until_removed(rig2):
    rig2.channel(events=("updates_found", "digest"))
    r = result(cs("web", minor_update="1.26"))
    sk = rig2.skips.skip("site/web", "minor", "1.26", "me")
    rig2.notifier.after_check(r, False)
    await rig2.settle()
    assert rig2.subjects == []
    assert await rig2.notifier.digest(r) == "sent"
    assert "web" not in rig2.provider.sent[-1][1].html
    assert "1 update skipped or snoozed" in rig2.provider.sent[-1][1].plain
    rig2.skips.remove(sk.id)
    rig2.notifier.after_check(r, False)
    await rig2.settle()
    assert len(rig2.subjects) == 2 and "1 new update available" in rig2.subjects[1]


async def test_newer_version_after_skip_notifies(rig2):
    rig2.channel(events=("updates_found",))
    rig2.skips.skip("site/web", "minor", "1.26", "me")
    rig2.notifier.after_check(result(cs("web", minor_update="1.26")), False)
    rig2.notifier.after_check(result(cs("web", minor_update="1.27")), False)
    await rig2.settle()
    assert len(rig2.subjects) == 1


async def test_hidden_mailcow_update_is_handled(rig2):
    rig2.channel(events=("updates_found", "digest"))
    mc = MailcowStatus(update_available=True, current_version="a", latest_release="b")
    rig2.skips.skip("mailcow", "mailcow", "b", "me")
    rig2.notifier.after_check(result(cs("web"), mailcow=mc), False)
    await rig2.settle()
    assert rig2.subjects == []
    assert await rig2.notifier.digest(result(cs("web"), mailcow=mc)) == "sent"
    assert "1 update skipped" in rig2.provider.sent[-1][1].plain


async def test_notify_false_container_left_out_of_updates_and_digest(rig2):
    rig2.channel(events=("updates_found", "digest"))
    r = result(cs("quiet", minor_update="1.1", notify=False), cs("loud", minor_update="1.2"))
    rig2.notifier.after_check(r, False)
    await rig2.settle()
    assert "1 new update available" in rig2.subjects[0]
    assert "quiet" not in rig2.provider.sent[0][1].html
    await rig2.notifier.digest(r)
    assert "quiet" not in rig2.provider.sent[-1][1].html


async def test_release_notes_in_updates_found(rig2):
    rig2.channel(events=("updates_found",))
    rig2.rules.save("site/web", {"release_notes": "https://notes.test/web"}, "me")
    rig2.notifier.after_check(result(cs("web", minor_update="1.26")), False)
    await rig2.settle()
    assert "https://notes.test/web" in rig2.provider.sent[0][1].html


async def test_layout_baseline_then_new_then_same_then_return(rig2):
    rig2.channel(events=("layout_problems",))
    n = rig2.notifier
    a, b = prob("a"), prob("b", detail="Second")
    n.after_check(layout_result(a), False)  # first run with a list: baseline only
    await rig2.settle()
    assert rig2.subjects == []
    n.after_check(layout_result(a, b), False)
    await rig2.settle()
    assert len(rig2.subjects) == 1
    plain = rig2.provider.sent[0][1].plain
    assert "web: Second" in plain and "Bind mount" not in plain
    n.after_check(layout_result(a, b), False)  # the same again
    await rig2.settle()
    assert len(rig2.subjects) == 1
    n.after_check(layout_result(a), False)  # b fixed
    n.after_check(layout_result(a, b), False)  # ...and back
    await rig2.settle()
    assert len(rig2.subjects) == 2


async def test_layout_none_does_nothing_and_keeps_the_baseline(rig2):
    rig2.channel(events=("layout_problems",))
    n = rig2.notifier
    n.after_check(layout_result(prob("a")), False)
    n.after_check(result(cs("web")), False)  # layout None: not checked
    assert rig2.store.get_meta("notified_layout") == '["a"]'
    n.after_check(layout_result(prob("a")), False)
    await rig2.settle()
    assert rig2.subjects == []


async def test_layout_none_first_does_not_baseline(rig2):
    rig2.channel(events=("layout_problems",))
    rig2.notifier.after_check(result(cs("web")), False)
    assert rig2.store.get_meta("notified_layout") is None
    rig2.notifier.after_check(layout_result(prob("a")), False)  # this is the baseline
    await rig2.settle()
    assert rig2.subjects == []


async def test_layout_caps_lines_and_leaves_out_quiet_containers(rig2):
    rig2.channel(events=("layout_problems",))
    n = rig2.notifier
    containers = [cs("web"), cs("quiet", notify=False)]
    n.after_check(layout_result(containers=containers), False)
    many = [prob(f"k{i}", detail=f"d{i}") for i in range(13)] + [prob("q", "quiet", "hidden")]
    n.after_check(layout_result(*many, containers=containers), False)
    await rig2.settle()
    plain = rig2.provider.sent[0][1].plain
    assert "web: d9" in plain and "web: d10" not in plain and "and 3 more" in plain
    assert "hidden" not in plain


async def test_only_quiet_layout_problems_send_nothing(rig2):
    rig2.channel(events=("layout_problems",))
    containers = [cs("quiet", notify=False)]
    rig2.notifier.after_check(layout_result(containers=containers), False)
    rig2.notifier.after_check(layout_result(prob("q", "quiet"), containers=containers), False)
    await rig2.settle()
    assert rig2.subjects == []


async def test_digest_leaves_out_layout_when_the_check_is_off(rig2, settings):
    rig2.channel(events=("digest",))
    r = layout_result(prob("a"), containers=[cs("web", minor_update="1.1")])
    rig2.notifier._settings = lambda: settings.model_copy(update={"layout_check": True})
    assert await rig2.notifier.digest(r) == "sent"
    assert "layout problem" in rig2.provider.sent[-1][1].plain
    rig2.notifier._settings = lambda: settings.model_copy(update={"layout_check": False})
    assert await rig2.notifier.digest(r) == "sent"
    assert "layout" not in rig2.provider.sent[-1][1].plain.lower()
    only = layout_result(prob("a"), containers=[cs("web")])
    rig2.notifier._settings = lambda: settings.model_copy(
        update={"layout_check": False, "digest_when_none": False})
    assert await rig2.notifier.digest(only) == "skipped – nothing to report"


async def test_skipped_count_leaves_out_quiet_containers(rig2):
    rig2.channel(events=("digest",))
    rig2.skips.skip("site/web", "minor", "1.26", "me")
    rig2.skips.skip("site/quiet", "minor", "1.26", "me")
    r = result(cs("web", minor_update="1.26"), cs("quiet", minor_update="1.26", notify=False))
    assert await rig2.notifier.digest(r) == "sent"
    plain = rig2.provider.sent[-1][1].plain
    assert "1 update skipped or snoozed" in plain and "2 updates" not in plain


async def test_layout_notification_counts_problems_and_notices_separately(rig2):
    rig2.channel(events=("layout_problems",))
    n = rig2.notifier
    n.after_check(layout_result(), False)  # baseline
    notice = LayoutProblem("n", "web", None, "not_compose", "Not started by compose", "h", "notice")
    n.after_check(layout_result(prob("a"), prob("b"), notice), False)
    await rig2.settle()
    assert "2 layout problems and 1 notice" in rig2.provider.sent[0][1].plain
