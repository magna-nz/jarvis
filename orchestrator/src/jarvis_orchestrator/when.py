"""Turning "at six" into a moment.

The LLM is not asked to do arithmetic with dates: a small model gets it
wrong. It passes the time and the day as the person said them, and this
works out the moment from the clock.

The rules, for a time with no "am" or "pm":
- With no day, or today: the next time the clock shows it. "At six" said at
  2 PM is 6 PM today; said at 8 PM it is 6 AM tomorrow.
- On another day: the one in waking hours. One to six is the afternoon,
  seven to eleven the morning, twelve is noon.
"""

import re
from datetime import date, datetime, time, timedelta

# The hour of a reminder for a day with no time: "remind me tomorrow to ...".
DEFAULT_HOUR = 9
MAX_MINUTES = 366 * 24 * 60


class WhenError(Exception):
    """The time cannot be worked out; the message can be said aloud."""


_NUMBERS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
}  # fmt: skip
_MINUTES = {
    "oh five": 5, "five": 5, "ten": 10, "fifteen": 15, "twenty": 20, "twenty five": 25,
    "thirty": 30, "thirty five": 35, "forty": 40, "forty five": 45, "fifty": 50,
    "fifty five": 55,
}  # fmt: skip
_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_AM = ("in the morning", "this morning", "am", "a m")
_PM = ("in the afternoon", "in the evening", "at night", "tonight", "this afternoon",
       "this evening", "pm", "p m")  # fmt: skip


def resolve(
    now: datetime, *, time_said: str = "", day_said: str = "", in_minutes: int = 0
) -> datetime:
    """The moment meant, on the same local clock as `now`: both are times
    with no zone. The caller turns the answer into an instant, which is
    where a clock change between now and then is accounted for."""
    time_said, day_said = time_said.strip(), day_said.strip()
    if in_minutes:
        if time_said or day_said:
            raise WhenError("Give either a time or a number of minutes from now, not both.")
        if not 1 <= in_minutes <= MAX_MINUTES:
            raise WhenError("That is not a number of minutes from now that can be used.")
        return now + timedelta(minutes=in_minutes)
    if not time_said and not day_said:
        raise WhenError(
            "No reminder was set, because a reminder needs a time. Ask them what time they want it."
        )

    day, pm_from_day = _day(day_said, now)
    if day == now.date() and _is_weekday(day_said):
        # A small model names today when the person named no day at all, so
        # today's name is read as no day: the next time the clock shows it.
        day = None
    if not time_said:
        if day is None or day == now.date():
            raise WhenError(
                "No reminder was set, because a reminder needs a time. "
                "Ask them what time they want it."
            )
        hour, minute, half = DEFAULT_HOUR, 0, "am"
    else:
        hour, minute, half = _time(time_said)
        if day is None and _is_the_time_now(hour, minute, now):
            # Measured: asked to "remind me to ring Mum", with no time, a
            # small model passes the time it is now, copied from its prompt.
            # Nobody asks to be reminded at the minute they are speaking.
            raise WhenError(
                "No reminder was set, because the person gave no time. "
                "Ask them what time they want it."
            )
    if half is None and pm_from_day and 1 <= hour <= 12:
        half = "pm"

    if half is not None:
        # The hour on a twenty-four hour clock is known.
        hour24 = _on_24_hour_clock(hour, half)
        if day is not None:
            moment = _at(now, day, hour24, minute)
            if moment <= now:
                raise WhenError("That time has already passed.")
            return moment
        moment = _at(now, now.date(), hour24, minute)
        return moment if moment > now else _at(now, now.date() + timedelta(days=1), hour24, minute)

    # One to twelve, and not said which half of the day.
    both = sorted({hour % 12, hour % 12 + 12})
    if day is None or day == now.date():
        days = [now.date()] if day is not None else [now.date(), now.date() + timedelta(days=1)]
        for candidate_day in days:
            for hour24 in both:
                moment = _at(now, candidate_day, hour24, minute)
                if moment > now:
                    return moment
        raise WhenError("That time has already passed.")
    hour24 = hour + 12 if 1 <= hour <= 6 else hour
    return _at(now, day, hour24, minute)


def _at(now: datetime, day: date, hour: int, minute: int) -> datetime:
    return datetime.combine(day, time(hour, minute))


def _on_24_hour_clock(hour: int, half: str) -> int:
    if half == "24":
        return hour
    if half == "am":
        return 0 if hour == 12 else hour
    return 12 if hour == 12 else hour + 12


def _time(said: str) -> tuple[int, int, str | None]:
    """The hour, the minute, and "am", "pm", "24" (the hour is already on a
    twenty-four hour clock) or None when one to twelve could be either."""
    text = re.sub(r"[.,]", "", said.lower())
    text = re.sub(r"\b(at|around|about|o'?clock|sharp)\b", " ", text)
    text = " ".join(text.replace("-", " ").split())
    half = None
    for words, which in ((_AM, "am"), (_PM, "pm")):
        for phrase in words:
            match = re.search(rf"(?:(?<=\d)|\b){phrase}$", text)
            if match and half is None:
                half = which
                text = text[: match.start()].strip()
    if text in ("noon", "midday", "12 noon"):
        return 12, 0, "pm"
    if text == "midnight":
        return 0, 0, "24"

    hour = minute = None
    if match := re.fullmatch(r"(\d{1,2})(?:[: ]?(\d{2}))?", text):
        hour, minute = int(match[1]), int(match[2] or 0)
    elif match := re.fullmatch(r"(half|quarter) past (\w+)", text):
        hour, minute = _hour_word(match[2]), 30 if match[1] == "half" else 15
    elif match := re.fullmatch(r"quarter to (\w+)", text):
        hour = _hour_word(match[1])
        hour, minute = (None if hour is None else (hour - 2) % 12 + 1), 45
    elif match := re.fullmatch(r"(\w+)(?: (.+))?", text):
        hour = _hour_word(match[1])
        minute = 0 if match[2] is None else _MINUTES.get(match[2])
    if hour is None or minute is None or hour > 23 or minute > 59:
        raise WhenError(
            f"{said!r} is not a time that can be used. Give it like 6, 6:30, 6pm or 18:30."
        )
    if hour == 0 or hour > 12:
        if half == "am" or (half == "pm" and hour == 0):
            raise WhenError(f"{said!r} is not a time that can be used.")
        return hour, minute, "24"
    return hour, minute, half


def _hour_word(word: str) -> int | None:
    if word.isdigit():
        return int(word) if 1 <= int(word) <= 12 else None
    return _NUMBERS.get(word)


def _is_the_time_now(hour: int, minute: int, now: datetime) -> bool:
    apart = abs((hour % 12) * 60 + minute - ((now.hour % 12) * 60 + now.minute))
    return min(apart, 720 - apart) <= 1


def _is_weekday(said: str) -> bool:
    return re.sub(r"^(on|this|next) ", "", said.strip().lower()) in _DAYS


def _day(said: str, now: datetime) -> tuple[date | None, bool]:
    """The day meant, or None when none was said; and whether the word for it
    also says it is after noon ("tonight")."""
    text = " ".join(re.sub(r"[.,]", "", said.lower()).split())
    text = re.sub(r"^(on|this|next) ", "", text)
    today = now.date()
    if not text:
        return None, False
    if text in ("today", "now"):
        return today, False
    if text in ("tonight", "evening", "afternoon"):
        return today, True
    if text in ("tomorrow", "tomorrow morning"):
        return today + timedelta(days=1), False
    if text in ("tomorrow night", "tomorrow evening", "tomorrow afternoon"):
        return today + timedelta(days=1), True
    if text in _DAYS:
        return today + timedelta(days=(_DAYS.index(text) - today.weekday()) % 7), False
    try:
        day = date.fromisoformat(text)
    except ValueError:
        raise WhenError(
            f"{said!r} is not a day that can be used. Give today, tomorrow, "
            "a day of the week, or a date like 2027-01-31."
        ) from None
    if day < today:
        raise WhenError("That day has already passed.")
    return day, False
