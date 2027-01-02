"""Whether one answer to one request was right.

A request is judged by what happened, not by what the model said it did: the
state of the house afterwards, the reminders that exist afterwards, and, for
a plain question, what the reply says and whether it is fit to be spoken.
"""

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

# A spoken reply: one or two short sentences (SPEC.md, 6.1), with a little room.
MAX_WORDS = 60
_MARKUP = re.compile(r"[*_#`|]|^\s*(?:[-\u2022]\s|\d+[.)]\s)", re.MULTILINE)
# How far from the expected moment a reminder may be: the request takes time.
MINUTES_SLACK = 2


@dataclass
class After:
    """What was seen once the request had been answered."""

    reply: str
    house: dict[str, str]
    # The reminders waiting afterwards, and the ids of those put there
    # beforehand to set the scene.
    reminders: list[dict[str, Any]]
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
    """The moment a reminder should be for, on the clock the request was made by."""
    if "in_minutes" in expect:
        return asked_at + timedelta(minutes=expect["in_minutes"])
    if "next" in expect:
        # The next time a twelve-hour clock shows it.
        hour, minute = (int(part) for part in expect["next"].split(":"))
        moment = asked_at.replace(hour=hour % 12, minute=minute, second=0, microsecond=0)
        while moment <= asked_at:
            moment += timedelta(hours=12)
        return moment
    day = asked_at + timedelta(days=expect.get("day", 0))
    return day.replace(hour=expect["hour"], minute=expect.get("minute", 0), second=0, microsecond=0)


def judge(case: dict[str, Any], after: After, devices: list[str]) -> Verdict:
    why: list[str] = []
    if after.error:
        return Verdict(False, [f"the request failed: {after.error}"])
    reply = after.reply.casefold()

    wanted = expected_house(case, devices)
    if after.house != wanted:
        changed = {n: s for n, s in after.house.items() if wanted.get(n) != s}
        why.append(f"the house is wrong: {changed}")

    pending = [r for r in after.reminders if r.get("state") == "pending"]
    expect = case.get("expect_reminder")
    if expect is None:
        want_left = case.get("expect_pending", len(after.given_ids))
        if len(pending) != want_left:
            why.append(f"{len(pending)} reminders are waiting, not {want_left}")
    else:
        new = [r for r in pending if r.get("id") not in after.given_ids]
        if len(pending) - len(new) != len(after.given_ids):
            why.append("a reminder that was already waiting is gone")
        if len(new) != 1:
            why.append(f"{len(new)} reminders were made, not 1")
        else:
            made = new[0]
            due = datetime.fromisoformat(made["due"]).astimezone().replace(tzinfo=None)
            want = expected_due(expect, after.asked_at)
            if abs((due - want).total_seconds()) > MINUTES_SLACK * 60:
                why.append(f"the reminder is for {due:%a %H:%M}, not {want:%a %H:%M}")
            text = made.get("text", "").casefold()
            missing = [w for w in expect.get("words", []) if w.casefold() not in text]
            if missing:
                why.append(f"the reminder {made.get('text')!r} lacks {missing}")
            if "room" in expect and made.get("room") != expect["room"]:
                why.append(f"the reminder's room is {made.get('room')!r}")

    if "reply_any" in case and not any(_says(reply, w) for w in case["reply_any"]):
        why.append(f"the reply has none of {case['reply_any']}")
    for word in case.get("reply_none", []):
        if _says(reply, word):
            why.append(f"the reply has {word!r}")
    why += unspeakable(after.reply)
    return Verdict(not why, why)


def _says(reply: str, words: str) -> bool:
    """The words are in the reply as whole words: "on" is not in "only".
    A hyphen and a space are the same: "fifty-six" is "fifty six"."""
    reply, words = (text.casefold().replace("-", " ") for text in (reply, words))
    return re.search(rf"(?<!\w){re.escape(words)}(?!\w)", reply) is not None


def unspeakable(reply: str) -> list[str]:
    """What is wrong with a reply as something to be said aloud."""
    why = []
    if not reply.strip():
        why.append("the reply is empty")
    if len(reply.split()) > MAX_WORDS:
        why.append(f"the reply is {len(reply.split())} words long")
    if _MARKUP.search(reply):
        why.append("the reply has markup in it")
    if "<think>" in reply:
        why.append("the reply has the model's thinking in it")
    return why
