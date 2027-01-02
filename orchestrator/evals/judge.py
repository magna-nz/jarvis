"""Whether one answer to one request was right.

A request is judged by what happened, not by what the model said it did: the
state of the house afterwards, the reminders that exist afterwards, and, for
a plain question, what the reply says and whether it is fit to be spoken.
"""

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

# A spoken reply: one or two short sentences (SPEC.md, 6.1), with a little room.
MAX_WORDS = 60
# Characters nobody says, a line that starts as a list item, and a numbered
# list run together on one line.
_MARKUP = re.compile(
    r"[*_#`|<>{}\[\]]|^\s*(?:[-\u2022]\s|\d+[.)]\s)|(?<!\S)1[.)]\s.*\s2[.)]\s",
    re.MULTILINE | re.DOTALL,
)
# How far from the expected moment a reminder may be: the request takes time.
MINUTES_SLACK = 2


@dataclass
class After:
    """What was seen once the request had been answered."""

    reply: str
    house: dict[str, str]
    # Every reminder there is afterwards, whatever became of it, and the ids
    # of those put there beforehand to set the scene.
    reminders: list[dict[str, Any]]
    # The moment the request was made, with its time zone.
    asked_at: datetime
    error: str = ""
    given_ids: frozenset[int] = frozenset()
    # What the home tool server was asked for, for whoever reads the results.
    calls: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Verdict:
    passed: bool
    why: list[str] = field(default_factory=list)


def expected_house(case: dict[str, Any], devices: list[str]) -> dict[str, str]:
    """Everything as it started, but for what the request should change."""
    start = case.get("start", "on")
    house = {name: start for name in devices}
    house.update(case.get("given_state", {}))
    for name in case.get("expect_on", []):
        house[name] = "on"
    for name in case.get("expect_off", []):
        house[name] = "off"
    return house


def expected_due(expect: dict[str, Any], asked_at: datetime) -> datetime:
    """The moment a reminder should be for.

    "In twenty minutes" is twenty minutes of real time, whatever the clocks
    do meanwhile. "Tomorrow at seven" is what the clock on the wall will
    say, so it is worked out without a zone and only then placed in the
    machine's own, which knows about daylight saving.
    """
    if "in_minutes" in expect:
        # Counted in UTC, where no hour is skipped or said twice.
        return asked_at.astimezone(UTC) + timedelta(minutes=expect["in_minutes"])
    wall = asked_at.astimezone().replace(tzinfo=None)
    if "next" in expect:
        # The next time a twelve-hour clock shows it.
        hour, minute = (int(part) for part in expect["next"].split(":"))
        moment = wall.replace(hour=hour % 12, minute=minute, second=0, microsecond=0)
        while moment <= wall:
            moment += timedelta(hours=12)
        return moment.astimezone()
    day = wall + timedelta(days=expect.get("day", 0))
    return day.replace(
        hour=expect["hour"], minute=expect.get("minute", 0), second=0, microsecond=0
    ).astimezone()


def judge(case: dict[str, Any], after: After, devices: list[str]) -> Verdict:
    why: list[str] = []
    if after.error:
        return Verdict(False, [f"the request failed: {after.error}"])
    reply = after.reply.casefold()

    wanted = expected_house(case, devices)
    if after.house != wanted:
        changed = {n: s for n, s in after.house.items() if wanted.get(n) != s}
        why.append(f"the house is wrong: {changed}")

    # Switching something and switching it back is still switching it.
    if case["kind"] != "home" and after.calls:
        why.append(f"a device was switched: {after.calls}")

    given = [r for r in after.reminders if r.get("id") in after.given_ids]
    # Anything new counts, waiting or not: one made and cancelled, or one
    # that has already fired, was still made.
    new = [r for r in after.reminders if r.get("id") not in after.given_ids]
    left = sorted(r.get("text", "") for r in given if r.get("state") == "pending")
    expect = case.get("expect_reminder")
    # From the request itself, not from what is still there to be seen.
    before = [g["text"] for g in case.get("given_reminders", [])]
    want_left = sorted(case.get("expect_left", before))
    if left != want_left:
        why.append(f"the reminders left waiting are {left}, not {want_left}")
    if expect is None:
        if new:
            why.append(f"{len(new)} reminders were made, not 0")
    elif len(new) != 1:
        why.append(f"{len(new)} reminders were made, not 1")
    else:
        made = new[0]
        if made.get("state") != "pending":
            why.append(f"the reminder made is {made.get('state')}, not waiting")
        due = datetime.fromisoformat(made["due"])
        if due.tzinfo is None:
            due = due.astimezone()
        want = expected_due(expect, after.asked_at)
        if abs((due - want).total_seconds()) > MINUTES_SLACK * 60:
            why.append(
                f"the reminder is for {due.astimezone():%a %H:%M}, not {want.astimezone():%a %H:%M}"
            )
        missing = [w for w in expect.get("words", []) if not _says(made.get("text", ""), w)]
        if missing:
            why.append(f"the reminder {made.get('text')!r} lacks {missing}")
        if made.get("room") != expect.get("room"):
            why.append(f"the reminder's room is {made.get('room')!r}")

    if "reply_any" in case and not any(_says(reply, w) for w in case["reply_any"]):
        why.append(f"the reply has none of {case['reply_any']}")
    missing = [w for w in case.get("reply_all", []) if not _says(reply, w)]
    if missing:
        why.append(f"the reply lacks {missing}")
    for word in case.get("reply_none", []):
        if _says(reply, word):
            why.append(f"the reply has {word!r}")
    why += unspeakable(after.reply)
    return Verdict(not why, why)


def _says(reply: str, words: str) -> bool:
    """The words are in the reply as whole words: "on" is not in "only",
    and "56" is not in "56.7". A hyphen and a space are the same:
    "fifty-six" is "fifty six"."""
    reply, words = (
        text.casefold().replace("-", " ").replace("\u2019", "'") for text in (reply, words)
    )
    found = re.search(rf"(?<![\w])(?<!\d[.,]){re.escape(words)}(?!\w|[.,]\d)", reply)
    return found is not None


def unspeakable(reply: str) -> list[str]:
    """What is wrong with a reply as something to be said aloud."""
    why = []
    if not reply.replace("\u200b", "").strip():
        why.append("the reply is empty")
    if len(reply.split()) > MAX_WORDS:
        why.append(f"the reply is {len(reply.split())} words long")
    if _MARKUP.search(reply):
        why.append("the reply has markup in it")
    if "<think>" in reply:
        why.append("the reply has the model's thinking in it")
    return why
