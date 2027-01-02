"""Working out the moment from a time and a day as they were said."""

from datetime import datetime

import pytest

from jarvis_orchestrator.when import WhenError, minutes_said, resolve

# Monday 4 January 2027.
TWO_PM = datetime(2027, 1, 4, 14, 0)
EIGHT_PM = datetime(2027, 1, 4, 20, 0)


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2027, 1, day, hour, minute)


@pytest.mark.parametrize(
    ("now", "time_said", "day_said", "expected"),
    [
        # With no am or pm and no day: the next time the clock shows it.
        (TWO_PM, "6", "", at(4, 18)),
        (TWO_PM, "six", "", at(4, 18)),
        (TWO_PM, "at six o'clock", "", at(4, 18)),
        (TWO_PM, "06:00", "", at(4, 18)),
        (EIGHT_PM, "6", "", at(5, 6)),
        (EIGHT_PM, "9", "", at(4, 21)),
        (TWO_PM, "2:02", "", at(4, 14, 2)),
        (TWO_PM, "2", "tomorrow", at(5, 14)),
        (TWO_PM, "2:30", "", at(4, 14, 30)),
        (TWO_PM, "12", "", at(5, 0)),
        (datetime(2027, 1, 4, 9, 0), "12", "", at(4, 12)),
        # Said which half of the day.
        (TWO_PM, "6am", "", at(5, 6)),
        (TWO_PM, "6 a.m.", "", at(5, 6)),
        (TWO_PM, "6 in the morning", "", at(5, 6)),
        (TWO_PM, "6pm", "", at(4, 18)),
        (TWO_PM, "6:30 PM", "", at(4, 18, 30)),
        (TWO_PM, "six in the evening", "", at(4, 18)),
        (TWO_PM, "12am", "", at(5, 0)),
        (TWO_PM, "12pm", "", at(5, 12)),
        (TWO_PM, "1pm", "", at(5, 13)),
        # A twenty-four hour clock is never guessed at.
        (TWO_PM, "18:30", "", at(4, 18, 30)),
        (TWO_PM, "1830", "", at(4, 18, 30)),
        (TWO_PM, "13:00", "", at(5, 13)),
        (TWO_PM, "0:15", "", at(5, 0, 15)),
        (TWO_PM, "noon", "", at(5, 12)),
        (TWO_PM, "midnight", "", at(5, 0)),
        # In words.
        (TWO_PM, "half past six", "", at(4, 18, 30)),
        (TWO_PM, "quarter past six", "", at(4, 18, 15)),
        (TWO_PM, "quarter to seven", "", at(4, 18, 45)),
        (TWO_PM, "quarter to one", "", at(5, 0, 45)),
        (TWO_PM, "six thirty", "", at(4, 18, 30)),
        (TWO_PM, "six forty-five", "", at(4, 18, 45)),
        # Today, named.
        (TWO_PM, "6", "today", at(4, 18)),
        (TWO_PM, "6", "tonight", at(4, 18)),
        (TWO_PM, "9", "tonight", at(4, 21)),
        # Another day: the one in waking hours.
        (TWO_PM, "6", "tomorrow", at(5, 18)),
        (TWO_PM, "7", "tomorrow", at(5, 7)),
        (TWO_PM, "11", "tomorrow", at(5, 11)),
        (TWO_PM, "12", "tomorrow", at(5, 12)),
        (TWO_PM, "1", "tomorrow", at(5, 13)),
        (TWO_PM, "6am", "tomorrow", at(5, 6)),
        (TWO_PM, "8", "tomorrow night", at(5, 20)),
        (TWO_PM, "18:00", "tomorrow", at(5, 18)),
        (TWO_PM, "6", "tomorrow morning", at(5, 6)),
        (TWO_PM, "7", "tomorrow evening", at(5, 19)),
        (TWO_PM, "9 at night", "", at(4, 21)),
        (TWO_PM, "6.30", "", at(4, 18, 30)),
        (TWO_PM, "6.30 p.m.", "", at(4, 18, 30)),
        (datetime(2027, 1, 4, 10, 0), "quarter to twelve tonight", "", at(4, 23, 45)),
        (TWO_PM, "6.30pm", "", at(4, 18, 30)),
        (TWO_PM, "6pm sharp", "", at(4, 18)),
        (TWO_PM, "6:30 PM sharp", "", at(4, 18, 30)),
        (TWO_PM, "at 6", "", at(4, 18)),
        (TWO_PM, "9am", "Friday morning", at(8, 9)),
        # Twelve hours from now is a time, not the model filling a gap.
        (TWO_PM, "2am", "", at(5, 2)),
        (datetime(2027, 1, 4, 12, 0), "midnight", "", at(5, 0)),
        # Days of the week, and dates.
        (TWO_PM, "9am", "Wednesday", at(6, 9)),
        (TWO_PM, "9am", "on Sunday", at(10, 9)),
        # Today's name is read as no day at all.
        (TWO_PM, "9am", "Monday", at(5, 9)),
        (TWO_PM, "6", "Monday", at(4, 18)),
        (EIGHT_PM, "6", "on Monday", at(5, 6)),
        (TWO_PM, "3pm", "2027-01-20", at(20, 15)),
        # A day and no time.
        (TWO_PM, "", "tomorrow", at(5, 9)),
        (TWO_PM, "", "Friday", at(8, 9)),
    ],
)
def test_the_moment_is_worked_out(now, time_said, day_said, expected):
    assert resolve(now, time_said=time_said, day_said=day_said) == expected


def test_minutes_from_now():
    assert resolve(TWO_PM, in_minutes=20) == at(4, 14, 20)
    assert resolve(TWO_PM, in_minutes=24 * 60) == at(5, 14)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({}, "needs a time"),
        ({"day_said": "today"}, "needs a time"),
        ({"day_said": "Monday"}, "needs a time"),
        ({"time_said": "6", "in_minutes": 10}, "not both"),
        ({"day_said": "tomorrow", "in_minutes": 10}, "not both"),
        ({"in_minutes": -5}, "number of minutes"),
        ({"in_minutes": 10**9}, "number of minutes"),
        # The time it is now is the model filling a gap, not a request.
        ({"time_said": "14:00"}, "gave no time"),
        ({"time_said": "2"}, "gave no time"),
        ({"time_said": "2:01 pm", "day_said": "Monday"}, "gave no time"),
        ({"time_said": "1:59"}, "gave no time"),
        ({"time_said": "2pm"}, "gave no time"),
        ({"day_said": "tomorrow evening"}, "needs a time"),
        ({"in_minutes": True}, "number of minutes"),
        ({"time_said": "-5"}, "not a time"),
        ({"time_said": "6 at 10"}, "not a time"),
        ({"time_said": "9am", "day_said": "Friday evening"}, "do not agree"),
        ({"time_said": "18:00", "day_said": "tomorrow morning"}, "do not agree"),
        ({"time_said": "1.5"}, "not a time"),
        ({"time_said": "noon am"}, "not a time"),
        ({"time_said": "\u00b2"}, "not a time"),
        ({"time_said": "9" * 5000}, "not a time"),
        ({"time_said": None}, "not a time"),
        ({"time_said": 14}, "not a time"),
        ({"time_said": "6", "day_said": "x" * 500}, "not a day"),
        ({"time_said": "soon"}, "not a time"),
        ({"time_said": "25:00"}, "not a time"),
        ({"time_said": "6:75"}, "not a time"),
        ({"time_said": "18am"}, "not a time"),
        ({"time_said": "thirteen"}, "not a time"),
        ({"time_said": "6", "day_said": "someday"}, "not a day"),
        ({"time_said": "6", "day_said": "2026-12-25"}, "already passed"),
        ({"time_said": "1pm", "day_said": "today"}, "already passed"),
        ({"time_said": "1", "day_said": "today"}, "already passed"),
        ({"time_said": "9am", "day_said": "today"}, "already passed"),
    ],
)
def test_what_cannot_be_worked_out_says_why(kwargs, message):
    with pytest.raises(WhenError, match=message):
        resolve(TWO_PM, **kwargs)


def test_a_time_just_past_is_the_next_one():
    assert resolve(datetime(2027, 1, 4, 13, 5), time_said="1") == at(5, 1)


def test_nothing_but_a_when_error_is_ever_raised():
    from datetime import datetime as real

    with pytest.raises(WhenError):
        resolve(real(9999, 12, 31, 23, 0), time_said="10")


@pytest.mark.parametrize(
    ("said", "minutes"),
    [
        ("an hour and a half", 90),
        ("20 minutes", 20),
        ("twenty minutes", 20),
        ("two hours", 120),
        ("an hour", 60),
        ("half an hour", 30),
        ("a quarter of an hour", 15),
        ("three quarters of an hour", 45),
        ("two and a half hours", 150),
        ("one and a half hours", 90),
        ("an hour and twenty minutes", 80),
        ("1 hour 30 minutes", 90),
        ("1h30m", 90),
        ("2h", 120),
        ("1hr30min", 90),
        ("1hour30minutes", 90),
        ("2.5 hours", 150),
        ("0.75 hours", 45),
        ("one hour thirty minutes", 90),
        ("an hour twenty minutes", 80),
        ("half an hour and ten minutes", 40),
        ("1.5 hours", 90),
        ("45 mins", 45),
        ("forty-five minutes", 45),
        ("a couple of hours", 120),
        ("a day", 1440),
        ("two weeks", 20160),
        ("In about ten minutes from now.", 10),
        (20, 20),
    ],
)
def test_a_length_of_time_as_it_is_said(said, minutes):
    assert minutes_said(said) == minutes


@pytest.mark.parametrize(
    "said",
    ["1.30 hours", "2.30 hours", "2.05 hours", "1h-30m", "1 hour,-30 minutes",
     "-five minutes", "a.m.", "a m", "p.m.", "am",
     "-20 minutes", "1 hour -30 minutes", "0700 hours",
     "1830 hours", "a minute and a half", "two and a half minutes",
     "three quarters of a minute", "m", "h", "an h", "morning", "zero minutes",
     "", "6", "90", "ten", "soon", "thirty seconds", "twenty minutes and an hour", "2 hours 15",
     "an hour and an hour", "six o'clock", "half past six", "0 minutes", "x" * 61, 0, -5, True,
     10**9, None, 1.5, ["20 minutes"], "9" * 5 + " weeks"],
)  # fmt: skip
def test_what_is_not_a_length_of_time(said):
    with pytest.raises(WhenError):
        minutes_said(said)


def test_each_refusal_is_its_own():
    # One shared exception would gather the traceback of every call.
    errors = []
    for _ in range(2):
        with pytest.raises(WhenError) as caught:
            minutes_said("soon")
        errors.append(caught.value)
    assert errors[0] is not errors[1]
