"""Reminders: what is kept, what is said, and when the scheduler fires."""

import asyncio
import json
import logging
import sqlite3
from datetime import datetime

import pytest

from jarvis_orchestrator.reminders import (
    DeliveryError,
    LogOnly,
    Reminder,
    ReminderError,
    ReminderStore,
    ReminderStoreError,
    Scheduler,
    clock_time,
    spoken,
)

# Monday 4 January 2027, 2 PM, local time.
NOW = datetime(2027, 1, 4, 14, 0).timestamp()
SIX = datetime(2027, 1, 4, 18, 0).timestamp()


@pytest.fixture
def store(tmp_path):
    store = ReminderStore(tmp_path / "reminders.db")
    yield store
    store.close()


class Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Recorder:
    """A deliverer that remembers what it was given, and can be made to fail."""

    def __init__(self, how: str = "announced") -> None:
        self.how = how
        self.said: list[tuple[int, str]] = []
        self.failing = False

    async def deliver(self, reminder: Reminder, words: str) -> str:
        if self.failing:
            raise DeliveryError("nothing to speak through")
        self.said.append((reminder.id, words))
        return self.how


# --- the store


def test_a_reminder_is_kept_as_it_was_given(store):
    made = store.add("ring Mum", SIX, now=NOW, room="Kitchen", satellite_id="assist_satellite.k")
    assert made.state == "pending"
    assert (made.text, made.due, made.room, made.satellite_id) == (
        "ring Mum",
        SIX,
        "Kitchen",
        "assist_satellite.k",
    )
    assert store.get(made.id) == made
    assert store.listed() == [made]


def test_a_reminder_outlives_the_store_that_made_it(tmp_path):
    path = tmp_path / "reminders.db"
    first = ReminderStore(path)
    made = first.add("ring Mum", SIX, now=NOW)
    first.close()
    second = ReminderStore(path)
    try:
        assert second.listed() == [made]
    finally:
        second.close()


def test_the_words_are_tidied(store):
    assert store.add("  ring\n  Mum  ", SIX, now=NOW).text == "ring Mum"


@pytest.mark.parametrize(
    ("text", "due", "message"),
    [
        ("   ", SIX, "needs something to say"),
        ("!!!", SIX, "needs something to say"),
        ("x" * 201, SIX, "at most 200 characters"),
        ("ring Mum", NOW, "already passed"),
        ("ring Mum", NOW - 60, "already passed"),
        ("ring Mum", NOW + 367 * 24 * 3600, "a year ahead"),
    ],
)
def test_a_reminder_that_cannot_be_made_says_why(store, text, due, message):
    with pytest.raises(ReminderError, match=message):
        store.add(text, due, now=NOW)
    assert store.listed(None) == []


def test_only_so_many_may_wait_at_once(tmp_path):
    store = ReminderStore(tmp_path / "r.db", max_pending=2)
    try:
        first = store.add("one", SIX, now=NOW)
        store.add("two", SIX, now=NOW)
        with pytest.raises(ReminderError, match="already 2 reminders waiting"):
            store.add("three", SIX, now=NOW)
        # One that is over with makes room.
        store.finish(first.id, "cancelled", now=NOW)
        store.add("three", SIX, now=NOW)
    finally:
        store.close()


def test_due_reminders_come_oldest_first_and_only_pending(store):
    late = store.add("late", NOW + 20, now=NOW)
    early = store.add("early", NOW + 10, now=NOW)
    store.add("not yet", NOW + 100, now=NOW)
    gone = store.add("cancelled", NOW + 5, now=NOW)
    store.finish(gone.id, "cancelled", now=NOW)
    assert [r.id for r in store.due(NOW + 20)] == [early.id, late.id]
    assert store.next_due() == NOW + 10


def test_the_first_to_finish_a_reminder_wins(store):
    made = store.add("ring Mum", SIX, now=NOW)
    done = store.finish(made.id, "delivered", now=SIX + 1, how="announced")
    assert (done.state, done.finished, done.how) == ("delivered", SIX + 1, "announced")
    assert store.finish(made.id, "cancelled", now=SIX + 2) is None
    assert store.get(made.id).state == "delivered"
    assert store.finish(999, "cancelled", now=NOW) is None
    assert store.next_due() is None


def test_listing_by_state(store):
    a = store.add("a", SIX, now=NOW)
    b = store.add("b", SIX + 1, now=NOW)
    store.finish(a.id, "missed", now=SIX)
    assert [r.id for r in store.listed("pending")] == [b.id]
    assert [r.id for r in store.listed("missed")] == [a.id]
    assert [r.id for r in store.listed(None)] == [a.id, b.id]


def test_old_finished_reminders_are_forgotten_and_waiting_ones_never(store):
    old = store.add("old", NOW + 1, now=NOW)
    store.finish(old.id, "delivered", now=NOW + 1)
    recent = store.add("recent", NOW + 2, now=NOW)
    waiting = store.add("waiting", NOW + 3, now=NOW)
    later = NOW + 31 * 24 * 3600
    store.finish(recent.id, "delivered", now=later - 60)
    assert store.forget_old(later) == 1
    assert [r.id for r in store.listed(None)] == [recent.id, waiting.id]


def test_a_file_that_is_not_reminders_is_refused_without_its_path(tmp_path):
    path = tmp_path / "secret-place" / "notes.txt"
    path.parent.mkdir()
    path.write_text("these are not reminders, " * 100)
    with pytest.raises(ReminderStoreError) as error:
        ReminderStore(path)
    assert "notes.txt" in str(error.value)
    assert "secret-place" not in str(error.value)


@pytest.mark.parametrize(
    "schema",
    [
        "CREATE TABLE reminders (id INTEGER)",
        "CREATE TABLE contacts (name TEXT)",
        "CREATE VIEW other AS SELECT 1 AS one",
    ],
)
def test_some_other_database_is_refused_and_left_as_it_was(tmp_path, schema):
    path = tmp_path / "other.db"
    db = sqlite3.connect(path)
    db.execute(schema)
    db.commit()
    db.close()
    before = path.read_bytes()
    with pytest.raises(ReminderStoreError, match="not a file of reminders"):
        ReminderStore(path)
    assert path.read_bytes() == before


@pytest.mark.parametrize("nowhere", [":memory:", " :memory:", ":temp:", "", "  "])
def test_a_store_that_would_keep_nothing_is_refused(nowhere):
    with pytest.raises(ReminderStoreError, match="not the path of a file"):
        ReminderStore(nowhere)


def test_a_write_that_fails_as_it_is_committed_leaves_the_store_usable(tmp_path):
    path = tmp_path / "r.db"
    ReminderStore(path).close()
    # A rule that is only checked at the commit, and is broken by any reminder.
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE owners (id INTEGER PRIMARY KEY)")
    db.execute(
        "CREATE TABLE checks (reminder INTEGER REFERENCES owners(id) DEFERRABLE INITIALLY DEFERRED)"
    )
    db.commit()
    db.close()
    store = ReminderStore(path)
    try:
        store._db.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError), store._lock, store._writing():
            store._db.execute("INSERT INTO checks VALUES (12345)")
        assert not store._db.in_transaction
        assert store.add("ring Mum", SIX, now=NOW).text == "ring Mum"
    finally:
        store.close()


def test_a_file_that_cannot_be_opened_is_refused(tmp_path):
    with pytest.raises(ReminderStoreError, match="cannot be opened"):
        ReminderStore(tmp_path / "no-such-directory" / "reminders.db")


def test_a_file_from_a_newer_version_is_refused(tmp_path):
    path = tmp_path / "r.db"
    db = sqlite3.connect(path)
    db.execute("PRAGMA user_version = 99")
    db.close()
    with pytest.raises(ReminderStoreError, match="newer version"):
        ReminderStore(path)


# --- what is said


def reminder(text: str = "ring Mum", due: float = SIX) -> Reminder:
    return Reminder(1, text, due, None, None, "pending", NOW)


def test_a_reminder_on_time_is_just_said():
    assert spoken(reminder(), SIX + 2) == "Reminder: ring Mum."
    assert spoken(reminder("Ring Mum!"), SIX) == "Reminder: Ring Mum."


def test_a_late_reminder_says_when_it_was_due():
    assert spoken(reminder(), SIX + 20 * 60) == "A reminder that was due at 6 PM: ring Mum."


@pytest.mark.parametrize(
    ("moment", "said"),
    [
        (datetime(2027, 1, 4, 18, 0), "6 PM"),
        (datetime(2027, 1, 4, 18, 5), "6:05 PM"),
        (datetime(2027, 1, 4, 0, 30), "12:30 AM"),
        (datetime(2027, 1, 4, 12, 0), "12 PM"),
        (datetime(2027, 1, 3, 23, 0), "11 PM yesterday"),
        (datetime(2027, 1, 5, 7, 0), "7 AM tomorrow"),
        (datetime(2027, 1, 9, 9, 15), "9:15 AM on Saturday 9 January"),
    ],
)
def test_times_are_said_for_the_ear(moment, said):
    assert clock_time(moment.timestamp(), NOW) == said


# --- the scheduler


async def test_nothing_fires_before_its_time(store):
    clock, out = Clock(), Recorder()
    store.add("ring Mum", SIX, now=NOW)
    wait = await Scheduler(store, out, clock=clock).fire_due()
    assert out.said == []
    assert wait == SIX - NOW


async def test_a_due_reminder_is_delivered_once(store):
    clock, out = Clock(), Recorder()
    made = store.add("ring Mum", SIX, now=NOW)
    scheduler = Scheduler(store, out, clock=clock)
    clock.now = SIX + 1
    assert await scheduler.fire_due() is None
    assert out.said == [(made.id, "Reminder: ring Mum.")]
    assert (store.get(made.id).state, store.get(made.id).how) == ("delivered", "announced")
    await scheduler.fire_due()
    assert len(out.said) == 1


async def test_one_found_late_says_so(store):
    clock, out = Clock(), Recorder()
    store.add("ring Mum", SIX, now=NOW)
    clock.now = SIX + 30 * 60
    await Scheduler(store, out, clock=clock).fire_due()
    assert out.said[0][1] == "A reminder that was due at 6 PM: ring Mum."


async def test_one_found_too_late_is_missed_and_not_said(store, caplog):
    clock, out = Clock(), Recorder()
    made = store.add("ring Mum", SIX, now=NOW)
    clock.now = SIX + 3601
    with caplog.at_level(logging.INFO, logger="jarvis_orchestrator.reminders"):
        await Scheduler(store, out, late_seconds=3600, clock=clock).fire_due()
    assert out.said == []
    assert store.get(made.id).state == "missed"
    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("reminder {")]
    record = json.loads(line.removeprefix("reminder "))
    assert record == {
        "id": made.id,
        "state": "missed",
        "how": None,
        "room": None,
        "late_s": 3601.0,
    }
    # It may have been spoken before a crash; the list of missed has the words.
    assert "ring Mum" not in caplog.text
    assert [r.text for r in store.listed("missed")] == ["ring Mum"]


async def test_exactly_at_the_limit_is_still_said(store):
    clock, out = Clock(), Recorder()
    store.add("ring Mum", SIX, now=NOW)
    clock.now = SIX + 3600
    await Scheduler(store, out, late_seconds=3600, clock=clock).fire_due()
    assert len(out.said) == 1


async def test_a_failed_delivery_is_tried_again_then_given_up_on(store):
    clock, out = Clock(), Recorder()
    made = store.add("ring Mum", SIX, now=NOW)
    scheduler = Scheduler(
        store, out, late_seconds=600, retry_seconds=30, clock=clock, monotonic=clock
    )
    out.failing = True
    clock.now = SIX + 1
    assert await scheduler.fire_due() == 30
    assert store.get(made.id).state == "pending"
    # Not before the retry is due, even when something else wakes it.
    out.failing = False
    clock.now = SIX + 20
    assert await scheduler.fire_due() == 11
    assert out.said == []
    clock.now = SIX + 31
    await scheduler.fire_due()
    assert [said[0] for said in out.said] == [made.id]
    # One that never gets through is missed once its moment has gone.
    stuck = store.add("water the plants", clock.now + 10, now=clock.now)
    out.failing = True
    clock.now += 20
    await scheduler.fire_due()
    assert store.get(stuck.id).state == "pending"
    clock.now += 601
    await scheduler.fire_due()
    assert store.get(stuck.id).state == "missed"


async def test_a_failure_does_not_delay_one_due_just_after(store):
    class OnlyFeedTheCat(Recorder):
        async def deliver(self, reminder, words):
            if reminder.text != "feed the cat":
                raise DeliveryError("no")
            return await super().deliver(reminder, words)

    clock, out = Clock(), OnlyFeedTheCat()
    store.add("ring Mum", SIX, now=NOW)
    later = store.add("feed the cat", SIX + 5, now=NOW)
    scheduler = Scheduler(
        store, out, late_seconds=10, retry_seconds=30, clock=clock, monotonic=clock
    )
    clock.now = SIX + 1
    # The next thing to do is the other reminder, in four seconds, not the retry.
    assert await scheduler.fire_due() == 4
    clock.now = SIX + 5
    # Then the moment the first becomes too late, which is before its retry.
    assert await scheduler.fire_due() == pytest.approx(5.01)
    assert [said[0] for said in out.said] == [later.id]
    clock.now = SIX + 10.01
    assert await scheduler.fire_due() is None
    assert [r.text for r in store.listed("missed")] == ["ring Mum"]


async def test_time_spent_on_the_one_before_does_not_make_the_next_missed(store):
    class SlowToFail(Recorder):
        async def deliver(self, reminder, words):
            if reminder.text == "first":
                clock.now += 15
                raise DeliveryError("no")
            return await super().deliver(reminder, words)

    clock, out = Clock(), SlowToFail()
    store.add("first", SIX, now=NOW)
    second = store.add("second", SIX + 1, now=NOW)
    clock.now = SIX + 2
    await Scheduler(store, out, late_seconds=10, clock=clock, monotonic=clock).fire_due()
    assert [said[0] for said in out.said] == [second.id]


async def test_a_deliverer_that_breaks_is_one_failure_and_keeps_its_words_out_of_the_log(
    store, caplog
):
    class Breaks(Recorder):
        async def deliver(self, reminder, words):
            if reminder.text == "ring the clinic":
                raise RuntimeError(f"could not say {words}")
            return await super().deliver(reminder, words)

    clock, out = Clock(), Breaks()
    broken = store.add("ring the clinic", SIX, now=NOW)
    fine = store.add("feed the cat", SIX, now=NOW)
    clock.now = SIX + 1
    with caplog.at_level(logging.DEBUG):
        assert await Scheduler(store, out, clock=clock, monotonic=clock).fire_due() == 30
    assert [said[0] for said in out.said] == [fine.id]
    assert store.get(broken.id).state == "pending"
    assert "the delivery broke (RuntimeError)" in caplog.text
    assert "clinic" not in caplog.text


async def test_one_cancelled_while_another_is_being_spoken_is_not_said(store):
    class CancelsTheNext(Recorder):
        async def deliver(self, reminder, words):
            store.finish(second.id, "cancelled", now=SIX)
            return await super().deliver(reminder, words)

    clock, out = Clock(SIX + 1), CancelsTheNext()
    first = store.add("first", SIX, now=NOW)
    second = store.add("second", SIX, now=NOW)
    await Scheduler(store, out, clock=clock).fire_due()
    assert [said[0] for said in out.said] == [first.id]
    assert store.get(second.id).state == "cancelled"


async def test_the_clock_going_back_during_a_delivery_does_not_fire_one_early(store):
    class SetsTheClockBack(Recorder):
        async def deliver(self, reminder, words):
            clock.now = SIX - 3600
            return await super().deliver(reminder, words)

    clock, out = Clock(SIX + 1), SetsTheClockBack()
    store.add("first", SIX, now=NOW)
    second = store.add("second", SIX, now=NOW)
    await Scheduler(store, out, clock=clock).fire_due()
    assert len(out.said) == 1
    assert store.get(second.id).state == "pending"


async def test_one_failure_does_not_hold_up_the_others(store):
    class OnlyTheSecond(Recorder):
        async def deliver(self, reminder, words):
            if reminder.text == "first":
                raise DeliveryError("no")
            return await super().deliver(reminder, words)

    clock, out = Clock(), OnlyTheSecond()
    store.add("first", SIX, now=NOW)
    second = store.add("second", SIX + 1, now=NOW)
    clock.now = SIX + 2
    await Scheduler(store, out, clock=clock).fire_due()
    assert [said[0] for said in out.said] == [second.id]


async def test_cancelled_while_it_is_itself_being_spoken_stays_cancelled(store, caplog):
    """Too late to stop the words, but the record says what the person did."""

    class CancelsMeanwhile(Recorder):
        async def deliver(self, reminder, words):
            store.finish(reminder.id, "cancelled", now=SIX)
            return await super().deliver(reminder, words)

    clock, out = Clock(SIX), CancelsMeanwhile()
    made = store.add("ring Mum", SIX, now=NOW)
    with caplog.at_level(logging.INFO, logger="jarvis_orchestrator.reminders"):
        await Scheduler(store, out, clock=clock).fire_due()
    assert len(out.said) == 1
    assert store.get(made.id).state == "cancelled"
    assert not [r for r in caplog.records if r.getMessage().startswith("reminder {")]


async def test_with_nothing_to_speak_through_the_log_is_the_delivery(store, caplog):
    clock = Clock(SIX)
    made = store.add("ring Mum", SIX, now=NOW, room="Kitchen")
    # Still seen when only warnings are logged.
    with caplog.at_level(logging.WARNING, logger="jarvis_orchestrator.reminders"):
        await Scheduler(store, LogOnly(), clock=clock).fire_due()
    assert [r.getMessage() for r in caplog.records] == [
        f"reminder {made.id}, with nothing to speak through: Reminder: ring Mum."
    ]
    assert store.get(made.id).how == "logged"


async def test_the_log_is_written_before_the_reminder_is_recorded_as_delivered(store, caplog):
    """Stopped in between, it is logged again at the next start, not lost."""

    class StopsAfterDelivering(LogOnly):
        async def deliver(self, reminder, words):
            await super().deliver(reminder, words)
            raise asyncio.CancelledError

    made = store.add("ring Mum", SIX, now=NOW)
    with caplog.at_level(logging.WARNING), pytest.raises(asyncio.CancelledError):
        await Scheduler(store, StopsAfterDelivering(), clock=Clock(SIX)).fire_due()
    assert "Reminder: ring Mum." in caplog.text
    assert store.get(made.id).state == "pending"


async def test_what_was_spoken_is_not_repeated_in_the_log(store, caplog):
    clock = Clock(SIX)
    store.add("ring the clinic about the results", SIX, now=NOW)
    with caplog.at_level(logging.DEBUG):
        await Scheduler(store, Recorder("announced"), clock=clock).fire_due()
    assert "clinic" not in caplog.text


async def test_the_running_scheduler_fires_and_wakes_for_a_new_reminder(store):
    import time

    out = Recorder()
    scheduler = Scheduler(store, out)
    scheduler.start()
    try:
        # Asleep with nothing waiting; a new reminder must wake it.
        await asyncio.sleep(0.05)
        made = store.add("ring Mum", time.time() + 0.2, now=time.time())
        scheduler.wake()
        for _ in range(100):
            if out.said:
                break
            await asyncio.sleep(0.05)
        assert out.said == [(made.id, "Reminder: ring Mum.")]
    finally:
        await scheduler.stop()


async def test_the_scheduler_survives_a_deliverer_that_breaks(store, caplog):
    import time

    class Breaks(Recorder):
        calls = 0

        async def deliver(self, reminder, words):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("not a delivery error")
            return await super().deliver(reminder, words)

    out = Breaks()
    store.add("ring Mum", time.time() + 0.05, now=time.time())
    scheduler = Scheduler(store, out, retry_seconds=0.1)
    scheduler.start()
    try:
        for _ in range(100):
            if out.said:
                break
            await asyncio.sleep(0.05)
        assert len(out.said) == 1
    finally:
        await scheduler.stop()
    assert "the delivery broke (RuntimeError)" in caplog.text


async def test_a_reminder_that_was_said_but_could_not_be_recorded_is_not_said_again(store):
    clock, out = Clock(), Recorder()
    first = store.add("first", SIX, now=NOW)
    second = store.add("second", SIX, now=NOW)
    scheduler = Scheduler(store, out, clock=clock, monotonic=clock)
    clock.now = SIX + 1
    finish, failures = store.finish, [first.id]

    def finish_failing_once(reminder_id, *args, **kwargs):
        if reminder_id in failures:
            failures.remove(reminder_id)
            raise sqlite3.OperationalError("disk I/O error")
        return finish(reminder_id, *args, **kwargs)

    store.finish = finish_failing_once
    # The second is still delivered in the same pass.
    await scheduler.fire_due()
    assert [said[0] for said in out.said] == [first.id, second.id]
    assert store.get(first.id).state == "pending"
    await scheduler.fire_due()
    assert [said[0] for said in out.said] == [first.id, second.id]
    assert (store.get(first.id).state, store.get(first.id).how) == ("delivered", "announced")


async def test_the_scheduler_survives_a_store_that_fails_for_a_while(store, caplog):
    import time

    out, due, failures = Recorder(), store.due, [RuntimeError("no"), sqlite3.OperationalError("no")]

    def due_failing_twice(now):
        if failures:
            raise failures.pop()
        return due(now)

    store.due = due_failing_twice
    store.add("ring Mum", time.time() + 0.05, now=time.time())
    scheduler = Scheduler(store, out, retry_seconds=0.1)
    scheduler.start()
    try:
        for _ in range(100):
            if out.said:
                break
            await asyncio.sleep(0.05)
        assert len(out.said) == 1
    finally:
        await scheduler.stop()
    assert caplog.text.count("the reminder scheduler failed") == 2
