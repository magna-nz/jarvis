"""Reminders: kept on disk, and spoken when they fall due (SPEC.md, 6.3).

A reminder is a few words and the moment to say them. It is written to a
SQLite file before the request that made it is answered, so one made before
a restart still fires after it. The scheduler sleeps until the next one is
due, hands it to whatever delivers it, and records what happened.

A reminder is an instant, kept in UTC. The local time is only worked out to
be said aloud.
"""

import asyncio
import contextlib
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol

log = logging.getLogger(__name__)

State = Literal["pending", "delivered", "missed", "cancelled"]
STATES: tuple[State, ...] = ("pending", "delivered", "missed", "cancelled")

# What is written to the file, so a later version knows what it is reading.
_SCHEMA_VERSION = 1
# A reminder this much late or more is said with the time it was due.
LATE_WORDING_SECONDS = 60.0
# The scheduler never sleeps longer than this. A computer that was asleep, or
# whose clock was set, is noticed within this long.
_LONGEST_SLEEP_SECONDS = 30.0
# Reminders that are over with are kept this long, to be listed, then removed.
_KEEP_FINISHED_SECONDS = 30 * 24 * 3600.0
MAX_TEXT_LENGTH = 200
# Further ahead than this is more likely a mistake than a plan.
MAX_AHEAD_SECONDS = 366 * 24 * 3600.0


class ReminderError(Exception):
    """A reminder that cannot be made; the message can be said aloud."""


class ReminderStoreError(Exception):
    """The file of reminders cannot be used."""


class DeliveryError(Exception):
    """A reminder could not be delivered now; it is tried again."""


@dataclass(frozen=True)
class Reminder:
    id: int
    text: str
    # Seconds since the epoch.
    due: float
    room: str | None
    satellite_id: str | None
    state: State
    created: float
    # When it was delivered, cancelled or given up on.
    finished: float | None = None
    # How it was delivered: "announced", "notified" or "logged".
    how: str | None = None


class Deliverer(Protocol):
    async def deliver(self, reminder: Reminder, words: str) -> str:
        """Says or shows the words, and returns how: "announced", "notified"
        or "logged". Raises DeliveryError when it could not."""
        ...


class LogOnly:
    """Delivery when there is nothing to speak through: the log is it.

    Written as a warning, so it is still seen with LOG_LEVEL=warning, and
    written here, before the reminder is recorded as delivered, so stopping
    in between repeats it at the next start and never loses it.
    """

    async def deliver(self, reminder: Reminder, words: str) -> str:
        log.warning("reminder %d, with nothing to speak through: %s", reminder.id, words)
        return "logged"


def spoken(reminder: Reminder, now: float) -> str:
    """What is said when a reminder fires."""
    text = reminder.text.rstrip(".!? ")
    if now - reminder.due < LATE_WORDING_SECONDS:
        return f"Reminder: {text}."
    return f"A reminder that was due at {clock_time(reminder.due, now)}: {text}."


def clock_time(moment: float, now: float) -> str:
    """A time for the ear, in local time: "6 PM", "6:05 PM", and the day too
    when it is not today."""
    then = datetime.fromtimestamp(moment).astimezone()
    today = datetime.fromtimestamp(now).astimezone()
    hour = then.hour % 12 or 12
    half = "AM" if then.hour < 12 else "PM"
    said = f"{hour} {half}" if then.minute == 0 else f"{hour}:{then.minute:02d} {half}"
    days = (then.date() - today.date()).days
    if days == 0:
        return said
    if days == -1:
        return f"{said} yesterday"
    if days == 1:
        return f"{said} tomorrow"
    return f"{said} on {then.strftime('%A')} {then.day} {then.strftime('%B')}"


class ReminderStore:
    """The reminders, in one SQLite file.

    Every call is short and made under one lock, so it can be used from the
    event loop's worker threads without two of them meeting.
    """

    def __init__(self, path: str | Path, *, max_pending: int = 200) -> None:
        self._max_pending = max_pending
        self._lock = threading.Lock()
        if not str(path).strip() or str(path).strip().startswith(":"):
            # ":memory:" and its like are SQLite's names for nowhere at all.
            raise ReminderStoreError(_cannot_use(path, "is not the path of a file"))
        try:
            self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        except sqlite3.Error:
            raise ReminderStoreError(_cannot_use(path, "cannot be opened")) from None
        try:
            self._db.row_factory = sqlite3.Row
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if version > _SCHEMA_VERSION:
                raise ReminderStoreError(
                    _cannot_use(path, "was written by a newer version of the orchestrator")
                )
            # Tables, views and anything else it holds.
            things = {row[0] for row in self._db.execute("SELECT name FROM sqlite_master")}
            if things - {"sqlite_sequence"} and "reminders" not in things:
                # Some other database: not ours to add a table to.
                raise ReminderStoreError(_cannot_use(path, "is not a file of reminders"))
            self._db.execute(
                """CREATE TABLE IF NOT EXISTS reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    text TEXT NOT NULL,
                    due REAL NOT NULL,
                    room TEXT,
                    satellite_id TEXT,
                    state TEXT NOT NULL,
                    created REAL NOT NULL,
                    finished REAL,
                    how TEXT
                )"""
            )
            # Fails if a table of that name is not the one made above.
            self._db.execute(
                "SELECT id, text, due, room, satellite_id, state, created, finished, how"
                " FROM reminders LIMIT 0"
            )
            self._db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        except sqlite3.Error:
            self._db.close()
            raise ReminderStoreError(_cannot_use(path, "is not a file of reminders")) from None
        except ReminderStoreError:
            self._db.close()
            raise

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def add(
        self,
        text: str,
        due: float,
        *,
        now: float,
        room: str | None = None,
        satellite_id: str | None = None,
    ) -> Reminder:
        text = " ".join(text.split())
        if not any(c.isalnum() for c in text):
            raise ReminderError("A reminder needs something to say.")
        if len(text) > MAX_TEXT_LENGTH:
            raise ReminderError(f"A reminder can be at most {MAX_TEXT_LENGTH} characters long.")
        if due <= now:
            raise ReminderError("That time has already passed.")
        if due - now > MAX_AHEAD_SECONDS:
            raise ReminderError("A reminder can be at most a year ahead.")
        with self._lock, self._writing():
            (pending,) = self._db.execute(
                "SELECT COUNT(*) FROM reminders WHERE state = 'pending'"
            ).fetchone()
            if pending >= self._max_pending:
                raise ReminderError(
                    f"There are already {pending} reminders waiting; cancel one first."
                )
            cursor = self._db.execute(
                "INSERT INTO reminders (text, due, room, satellite_id, state, created)"
                " VALUES (?, ?, ?, ?, 'pending', ?)",
                (text, due, room, satellite_id, now),
            )
            return self._get(cursor.lastrowid)

    def get(self, reminder_id: int) -> Reminder | None:
        with self._lock:
            return self._get(reminder_id)

    def listed(self, state: State | None = "pending") -> list[Reminder]:
        """Reminders in one state, or all of them: the soonest first."""
        with self._lock:
            if state is None:
                rows = self._db.execute("SELECT * FROM reminders ORDER BY due, id")
            else:
                rows = self._db.execute(
                    "SELECT * FROM reminders WHERE state = ? ORDER BY due, id", (state,)
                )
            return [_reminder(row) for row in rows.fetchall()]

    def due(self, now: float) -> list[Reminder]:
        """The pending reminders whose time has come, the oldest first."""
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM reminders WHERE state = 'pending' AND due <= ? ORDER BY due, id",
                (now,),
            )
            return [_reminder(row) for row in rows.fetchall()]

    def next_due(self) -> float | None:
        with self._lock:
            (due,) = self._db.execute(
                "SELECT MIN(due) FROM reminders WHERE state = 'pending'"
            ).fetchone()
            return due

    def finish(
        self, reminder_id: int, state: State, *, now: float, how: str | None = None
    ) -> Reminder | None:
        """Moves a pending reminder to its final state. Returns it, or None
        when it was no longer pending: the first to finish it wins."""
        with self._lock, self._writing():
            changed = self._db.execute(
                "UPDATE reminders SET state = ?, finished = ?, how = ?"
                " WHERE id = ? AND state = 'pending'",
                (state, now, how, reminder_id),
            ).rowcount
            return self._get(reminder_id) if changed else None

    def forget_old(self, now: float) -> int:
        """Removes reminders that were over with long ago."""
        with self._lock, self._writing():
            return self._db.execute(
                "DELETE FROM reminders WHERE state != 'pending' AND finished < ?",
                (now - _KEEP_FINISHED_SECONDS,),
            ).rowcount

    def _get(self, reminder_id: int | None) -> Reminder | None:
        row = self._db.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
        return _reminder(row) if row is not None else None

    @contextlib.contextmanager
    def _writing(self):
        # One transaction, written to disk before the caller is answered.
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.execute("COMMIT")
        except BaseException:
            # A commit that fails can leave the transaction open, and the
            # next write would then fail too.
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise


def _reminder(row: sqlite3.Row) -> Reminder:
    return Reminder(
        id=row["id"],
        text=row["text"],
        due=row["due"],
        room=row["room"],
        satellite_id=row["satellite_id"],
        state=row["state"],
        created=row["created"],
        finished=row["finished"],
        how=row["how"],
    )


def _cannot_use(path: str | Path, why: str) -> str:
    return f"REMINDERS_FILE: {Path(path).name!r} {why}"


class Scheduler:
    """Fires reminders as they fall due.

    A reminder found more than `late_seconds` after its time (the computer
    was off, or nothing could deliver it for that long) is recorded as missed
    and not spoken: the moment has gone. One found sooner is delivered, and
    says when it was due if it is more than a minute late. A delivery that
    fails is tried again every `retry_seconds` until that limit, and does
    not hold up the others.
    """

    def __init__(
        self,
        store: ReminderStore,
        deliverer: Deliverer,
        *,
        late_seconds: float = 3600.0,
        retry_seconds: float = 30.0,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._deliverer = deliverer
        self._late_seconds = late_seconds
        self._retry_seconds = retry_seconds
        self._clock = clock
        self._monotonic = monotonic
        # When each reminder that failed may be tried again, by id.
        self._retry_at: dict[int, float] = {}
        # Delivered, but not yet recorded as delivered because the file could
        # not be written: how each was delivered, by id. Never said twice.
        self._said: dict[int, str] = {}
        self._changed = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="reminders")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def wake(self) -> None:
        """Call after a reminder is added or cancelled: the next one due may
        have changed."""
        self._changed.set()

    async def _run(self) -> None:
        with contextlib.suppress(sqlite3.Error):
            removed = await asyncio.to_thread(self._store.forget_old, self._clock())
            if removed:
                log.info("forgot %d old reminders", removed)
        while True:
            self._changed.clear()
            try:
                wait = await self.fire_due()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Never let one bad pass end reminders for good.
                log.exception("the reminder scheduler failed; trying again")
                wait = self._retry_seconds
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._changed.wait(), _sleep_for(wait))

    async def fire_due(self) -> float | None:
        """Delivers what is due now. Returns the seconds until there is more
        to do, or None when nothing is waiting."""
        started = self._clock()
        for found in await asyncio.to_thread(self._store.due, started):
            # Read again: delivering the ones before it took time, and it may
            # have been cancelled meanwhile.
            reminder = await asyncio.to_thread(self._store.get, found.id)
            now = self._clock()
            if reminder is None or reminder.state != "pending" or reminder.due > now:
                continue
            late = now - reminder.due
            # Judged by when this pass began: the time spent delivering the
            # ones before it is not its own lateness.
            if started - reminder.due > self._late_seconds:
                self._retry_at.pop(reminder.id, None)
                await self._record(reminder, "missed", late=late)
                continue
            if reminder.id in self._said:
                await self._record(reminder, "delivered", late=late, how=self._said[reminder.id])
                continue
            if self._retry_at.get(reminder.id, 0.0) > self._monotonic():
                continue
            try:
                how = await self._deliverer.deliver(reminder, spoken(reminder, now))
            except DeliveryError as error:
                problem = str(error)
            except Exception as error:
                # Only what kind of error: its message could carry the words.
                problem = f"the delivery broke ({type(error).__name__})"
            else:
                self._retry_at.pop(reminder.id, None)
                self._said[reminder.id] = how
                await self._record(reminder, "delivered", late=late, how=how)
                continue
            self._retry_at[reminder.id] = self._monotonic() + self._retry_seconds
            log.warning("reminder %d not delivered yet: %s", reminder.id, problem)
        return await self._until_next()

    async def _until_next(self) -> float | None:
        pending = await asyncio.to_thread(self._store.listed, "pending")
        waiting = {reminder.id for reminder in pending}
        self._retry_at = {id_: at for id_, at in self._retry_at.items() if id_ in waiting}
        self._said = {id_: how for id_, how in self._said.items() if id_ in waiting}
        now, monotonic = self._clock(), self._monotonic()
        waits = []
        for reminder in pending:
            wait = max(0.0, reminder.due - now)
            retry_at = self._retry_at.get(reminder.id)
            if retry_at is not None:
                # Its next try, or the moment it becomes too late to try:
                # whichever comes first. Just past that moment, not on it.
                gone = max(0.0, reminder.due + self._late_seconds - now) + 0.01
                wait = min(max(wait, retry_at - monotonic), gone)
            waits.append(wait)
        return min(waits) if waits else None

    async def _record(
        self, reminder: Reminder, state: State, *, late: float, how: str | None = None
    ) -> None:
        """Records the outcome. If the file cannot be written now, the rest
        of the pass goes on and this is recorded at the next one."""
        try:
            await self._finish(reminder, state, late=late, how=how)
        except sqlite3.Error:
            log.warning("reminder %d: its outcome could not be written yet", reminder.id)
        else:
            self._said.pop(reminder.id, None)

    async def _finish(
        self, reminder: Reminder, state: State, *, late: float, how: str | None = None
    ) -> None:
        done = await asyncio.to_thread(
            self._store.finish, reminder.id, state, now=self._clock(), how=how
        )
        if done is None:
            # Cancelled while it was being delivered.
            return
        # Never the words: they may have been spoken in a room. A missed
        # reminder's words are in the list of missed reminders.
        record = {
            "id": reminder.id,
            "state": state,
            "how": how,
            "room": reminder.room,
            "late_s": round(late, 1),
        }
        log.info("reminder %s", json.dumps(record, ensure_ascii=False))


def _sleep_for(wait: float | None) -> float:
    return _LONGEST_SLEEP_SECONDS if wait is None else min(max(wait, 0.0), _LONGEST_SLEEP_SECONDS)


def utc(moment: float) -> datetime:
    return datetime.fromtimestamp(moment, UTC)
