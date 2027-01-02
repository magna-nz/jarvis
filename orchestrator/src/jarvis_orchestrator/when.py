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
    where a clock change between now and then is accounted for.

    Whatever it is given, it raises nothing but WhenError."""
    try:
        return _resolve(now, time_said, day_said, in_minutes)
    except WhenError:
        raise
    except (ValueError, OverflowError, TypeError, AttributeError):
        raise WhenError("That is not a time that can be used.") from None


def minutes_from_now(in_minutes: object) -> int:
    """Checks a number of minutes from now, which is not a time on the clock:
    the caller adds it to the instant, so a clock change does not alter it."""
    if isinstance(in_minutes, bool) or not isinstance(in_minutes, int):
        raise WhenError("That is not a number of minutes from now that can be used.")
    if not 1 <= in_minutes <= MAX_MINUTES:
        raise WhenError("That is not a number of minutes from now that can be used.")
    return in_minutes


_SMALL = {
    "a": 1, "an": 1, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19, "couple": 2, "a couple": 2,
    "a couple of": 2, "couple of": 2,
} | _NUMBERS  # fmt: skip
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
         "eighty": 80, "ninety": 90}  # fmt: skip
_UNITS = {
    "minute": 1, "minutes": 1, "min": 1, "mins": 1,
    "hour": 60, "hours": 60, "hr": 60, "hrs": 60,
    "day": 1440, "days": 1440, "week": 10080, "weeks": 10080,
}  # fmt: skip
_FRACTIONS = {"a half": 0.5, "half": 0.5, "a quarter": 0.25, "three quarters": 0.75}


def _not_a_length() -> WhenError:
    return WhenError(
        "That is not a length of time that can be used. Give it as said, like "
        '"20 minutes", "two hours" or "an hour and a half".'
    )


def minutes_said(said: object) -> int:
    """How many minutes "an hour and a half" is: a length of time from now,
    as the person said it. The LLM is not asked to work it out: measured,
    a small model makes "an hour and a half" 108 minutes, or 180, or 1080.

    A whole number is taken as minutes. Words must name their unit: a bare
    "6" is more likely an hour of the day put in the wrong place. Anything
    that is not plainly a length of time is refused, and so is one that is
    not a whole number of minutes: a wrong moment is worse than a question."""
    if isinstance(said, bool):
        raise _not_a_length()
    if isinstance(said, int):
        return minutes_from_now(said)
    if not isinstance(said, str) or len(said) > 60:
        raise _not_a_length()
    text = said.lower()
    # A minus sign is not a hyphen: "-20 minutes" is not twenty minutes.
    if re.search(r"[-\u2212]\s*\d|(^|[^a-z0-9])[-\u2212]", text):
        raise _not_a_length()
    text = re.sub(r"[,]|\.(?!\d)", " ", text.replace("-", " "))
    # "2h", "1h30m": a letter for the unit only straight after a figure.
    text = re.sub(r"(\d) ?h(?![a-z])", r"\1 hours ", text)
    text = re.sub(r"(\d) ?m(?![a-z])", r"\1 minutes ", text)
    text = re.sub(r"(\d)([a-z])", r"\1 \2", text)
    text = re.sub(r"([a-z])(\d)", r"\1 \2", text)
    text = " ".join(text.split())
    text = re.sub(r"^in ", "", text)
    text = re.sub(r" (from now|time|later)$", "", text)
    text = re.sub(r"^(about|around|roughly) ", "", text)
    total = _length(text)
    # 2.05 hours is 123 minutes, whatever floating point makes of it.
    total = None if total is None else round(total, 6)
    if total is None or total != round(total):
        raise _not_a_length()
    if not 1 <= total <= MAX_MINUTES:
        raise WhenError("That is not a number of minutes from now that can be used.")
    return round(total)


def _length(text: str) -> float | None:
    """Minutes in a length of time in words, or None if it is not one."""
    fractions = "|".join(_FRACTIONS)
    # "two and a half hours".
    if match := re.fullmatch(rf"(.+) and ({fractions}) ([a-z]+)", text):
        number, unit = _number(match[1]), _UNITS.get(match[3])
        if number is not None and unit is not None:
            return (number + _FRACTIONS[match[2]]) * unit
    # "an hour and a half": the fraction is of the last unit named.
    if match := re.fullmatch(rf"(.+ ([a-z]+)) and ({fractions})", text):
        rest, unit = _length(match[1]), _UNITS.get(match[2])
        return None if rest is None or unit is None else rest + _FRACTIONS[match[3]] * unit
    # "an hour", "one hour thirty minutes", "half an hour and ten minutes".
    total, seen = 0.0, []
    for part in text.split(" and "):
        # "half an hour", "a quarter of an hour", "three quarters of an hour".
        if match := re.fullmatch(rf"({fractions}) (?:of )?(?:an? )?([a-z]+)", part):
            groups = [(_FRACTIONS[match[1]], _UNITS.get(match[2]))]
        else:
            groups, words = [], []
            for word in part.split():
                if word in _UNITS and words:
                    groups.append((_number(" ".join(words)), _UNITS[word]))
                    words = []
                else:
                    words.append(word)
            if words or not groups:
                return None
        for number, unit in groups:
            if number is None or unit is None or unit in seen:
                return None
            seen.append(unit)
            total += number * unit
    # Largest first, as anyone says it: "twenty minutes and an hour" is not trusted.
    return total if seen == sorted(seen, reverse=True) else None


def _number(words: str) -> float | None:
    # No leading nought and no more than three figures: "0700 hours" and
    # "1830 hours" are times of day, not lengths of time.
    if re.fullmatch(r"(0|[1-9]\d{0,2})(\.\d{1,2})?", words):
        return float(words)
    if words in _SMALL:
        return float(_SMALL[words])
    first, _, second = words.partition(" ")
    if first in _TENS and (not second or second in _NUMBERS and _NUMBERS[second] < 10):
        return float(_TENS[first] + (_NUMBERS[second] if second else 0))
    return None


def _resolve(now: datetime, time_said: str, day_said: str, in_minutes: int) -> datetime:
    if not isinstance(time_said, str) or not isinstance(day_said, str):
        raise WhenError("That is not a time that can be used.")
    time_said, day_said = time_said.strip(), day_said.strip()
    if in_minutes:
        if time_said or day_said:
            raise WhenError("Give either a time or a number of minutes from now, not both.")
        return now + timedelta(minutes=minutes_from_now(in_minutes))
    if not time_said and not day_said:
        raise WhenError(
            "No reminder was set, because a reminder needs a time. Ask them what time they want it."
        )

    day, half_of_day = _day(day_said, now)
    if day == now.date() and _is_weekday(day_said):
        # A small model names today when the person named no day at all, so
        # today's name is read as no day: the next time the clock shows it.
        day = None
    if not time_said:
        if day is None or day == now.date() or half_of_day == "pm":
            raise WhenError(
                "No reminder was set, because a reminder needs a time. "
                "Ask them what time they want it."
            )
        hour, minute, half = DEFAULT_HOUR, 0, "am"
    else:
        hour, minute, half = _time(time_said)
        if day is None and _is_the_time_now(hour, minute, half, now):
            # Measured: asked to "remind me to ring Mum", with no time, a
            # small model passes the time it is now, copied from its prompt.
            # Nobody asks to be reminded at the minute they are speaking.
            raise WhenError(
                "No reminder was set, because the person gave no time. "
                "Ask them what time they want it."
            )
    if half is None and half_of_day and 1 <= hour <= 12:
        # "Tomorrow morning at six", "tonight at nine".
        half = half_of_day
    elif half_of_day and time_said:
        hour24 = _on_24_hour_clock(hour, half) if half else hour
        if (hour24 < 12) != (half_of_day == "am"):
            raise WhenError("The time and the day do not agree about morning or evening.")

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
    bad = WhenError(
        f"{said[:40]!r} is not a time that can be used. Give it like 6, 6:30, 6pm or 18:30."
    )
    text = said.lower().strip()
    if not text.isascii() or len(text) > 40:
        raise bad
    # "6.30" is half past six; other full stops are the ones in "p.m.".
    text = re.sub(r"(?<=\d)\.(?=\d\d(?!\d))", ":", text)
    text = re.sub(r"(?<=[a-z])\.", "", text).replace(",", " ")
    text = " ".join(re.sub(r"(?<=[a-z])-(?=[a-z])", " ", text).split())
    text = " ".join(re.sub(r"\b(o'?clock|sharp)\b", " ", text).split())
    # Which half of the day, before "at" is taken off the front.
    half = None
    for words, which in ((_AM, "am"), (_PM, "pm")):
        for phrase in words:
            match = re.search(rf"(?:(?<=\d)|\b){phrase}$", text)
            if match and half is None:
                half = which
                text = text[: match.start()].strip()
    # Only in front: "6 at 10" is not a time.
    text = re.sub(r"^(at|around|about) ", "", text).strip()
    if text in ("noon", "midday", "12 noon"):
        if half == "am":
            raise bad
        return 12, 0, "pm"
    if text == "midnight":
        if half == "pm":
            raise bad
        return 0, 0, "24"

    hour = minute = None
    if match := re.fullmatch(r"(\d{1,2})(?:[: ]?(\d{2}))?", text):
        hour, minute = int(match[1]), int(match[2] or 0)
    elif match := re.fullmatch(r"(half|quarter) past ([a-z0-9]+)", text):
        hour, minute = _hour_word(match[2]), 30 if match[1] == "half" else 15
    elif match := re.fullmatch(r"quarter to ([a-z0-9]+)", text):
        named = _hour_word(match[1])
        if named is not None:
            hour, minute = (named - 2) % 12 + 1, 45
    elif match := re.fullmatch(r"([a-z0-9]+)(?: ([a-z ]+))?", text):
        hour = _hour_word(match[1])
        minute = 0 if match[2] is None else _MINUTES.get(match[2])
    if hour is None or minute is None or hour > 23 or minute > 59:
        raise bad
    if hour == 0 or hour > 12:
        if half == "am" or (half == "pm" and hour == 0):
            raise bad
        return hour, minute, "24"
    return hour, minute, half


def _hour_word(word: str) -> int | None:
    if word.isascii() and word.isdigit():
        return int(word) if len(word) <= 2 and 1 <= int(word) <= 12 else None
    return _NUMBERS.get(word)


def _is_the_time_now(hour: int, minute: int, half: str | None, now: datetime) -> bool:
    if half is None:
        # One to twelve, either half of the day: compared on a twelve-hour clock.
        apart = abs((hour % 12) * 60 + minute - ((now.hour % 12) * 60 + now.minute))
        return min(apart, 720 - apart) <= 1
    apart = abs(_on_24_hour_clock(hour, half) * 60 + minute - (now.hour * 60 + now.minute))
    return min(apart, 1440 - apart) <= 1


def _is_weekday(said: str) -> bool:
    return re.sub(r"^(on|this|next) ", "", said.strip().lower()) in _DAYS


def _day(said: str, now: datetime) -> tuple[date | None, str | None]:
    """The day meant, or None when none was said; and "am" or "pm" when the
    words for it also say which half of the day ("tonight", "tomorrow morning")."""
    if len(said) > 40:
        raise WhenError("That is not a day that can be used.")
    text = " ".join(re.sub(r"[.,]", "", said.lower()).split())
    text = re.sub(r"^(on|this|next) ", "", text)
    today = now.date()
    if not text:
        return None, None
    half = None
    if match := re.fullmatch(r"(.*?) ?\b(morning|afternoon|evening|night)", text):
        text, half = match[1], "am" if match[2] == "morning" else "pm"
    if text == "tonight":
        text, half = "today", "pm"
    if text in ("", "today", "now"):
        return today, half
    if text == "tomorrow":
        return today + timedelta(days=1), half
    if text in _DAYS:
        return today + timedelta(days=(_DAYS.index(text) - today.weekday()) % 7), half
    try:
        day = date.fromisoformat(text)
    except ValueError:
        raise WhenError(
            f"{said!r} is not a day that can be used. Give today, tomorrow, "
            "a day of the week, or a date like 2027-01-31."
        ) from None
    if day < today:
        raise WhenError("That day has already passed.")
    return day, half
