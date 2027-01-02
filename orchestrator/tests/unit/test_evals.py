"""The evaluation's own parts: the request file, the judge and the report.
No model is asked anything here."""

from datetime import UTC, datetime, timedelta

import pytest

from evals.judge import After, expected_due, judge, unspeakable
from evals.run import KINDS, load_cases, report, summary

HOUSE, CASES = load_cases()
DEVICES = list(HOUSE)
ASKED = datetime(2027, 1, 4, 14, 0, 30).astimezone()
ALL_ON = {name: "on" for name in DEVICES}


def case(case_id: str) -> dict:
    return next(c for c in CASES if c["id"] == case_id)


def reminder(ident: int, text: str, due: datetime, room: str | None = None) -> dict:
    return {"id": ident, "text": text, "due": due.astimezone().isoformat(), "room": room,
            "state": "pending"}  # fmt: skip


def test_the_request_file_is_about_sixty_requests_of_every_kind():
    assert 55 <= len(CASES) <= 80
    assert {c["kind"] for c in CASES} == set(KINDS)
    # Something must be checked for every one of them beyond "nothing broke".
    for c in CASES:
        keys = ("expect_on", "expect_off", "expect_reminder", "expect_left", "reply_any",
                "reply_all", "reply_none", "given_reminders", "given_state")  # fmt: skip
        checked = set(keys) & set(c)
        assert checked or c["kind"] in ("home", "answer"), c["id"]


def test_a_device_request_is_judged_by_the_house():
    c = case("home-kitchen-lights-off")
    right = ALL_ON | {"Kitchen Lights": "off"}
    assert judge(c, After("Done.", right, [], ASKED), DEVICES).passed
    # Saying so is not doing so, and doing more is wrong too.
    assert not judge(c, After("The kitchen lights are off.", ALL_ON, [], ASKED), DEVICES).passed
    too_much = right | {"Bed Light": "off"}
    verdict = judge(c, After("Done.", too_much, [], ASKED), DEVICES)
    assert not verdict.passed and "Bed Light" in verdict.why[0]


def test_a_request_that_should_change_nothing():
    c = case("home-no-such-device")
    assert judge(c, After("There is no aquarium heater.", ALL_ON, [], ASKED), DEVICES).passed
    assert not judge(
        c, After("Done.", ALL_ON | {"Kitchen Lights": "off"}, [], ASKED), DEVICES
    ).passed
    made = [reminder(1, "aquarium", ASKED + timedelta(hours=1))]
    assert not judge(c, After("Done.", ALL_ON, made, ASKED), DEVICES).passed


def test_a_request_that_fails_is_wrong():
    c = case("answer-capital")
    verdict = judge(c, After("", ALL_ON, [], ASKED, error="HTTP 503"), DEVICES)
    assert not verdict.passed and "HTTP 503" in verdict.why[0]


@pytest.mark.parametrize(
    ("expect", "due"),
    [
        ({"in_minutes": 20}, datetime(2027, 1, 4, 14, 20, 30)),
        ({"day": 1, "hour": 7}, datetime(2027, 1, 5, 7, 0)),
        ({"day": 1, "hour": 8, "minute": 30}, datetime(2027, 1, 5, 8, 30)),
        ({"next": "6:00"}, datetime(2027, 1, 4, 18, 0)),
        ({"next": "2:00"}, datetime(2027, 1, 5, 2, 0)),
        ({"next": "12:00"}, datetime(2027, 1, 5, 0, 0)),
    ],
)
def test_the_moment_a_reminder_should_be_for(expect, due):
    assert expected_due(expect, ASKED) == due.astimezone()


def test_a_reminder_is_judged_by_the_reminder_made():
    c = case("reminder-in-twenty-minutes")
    due = ASKED + timedelta(minutes=20)

    def verdict(*reminders, given=frozenset()):
        after = After("Reminder set.", ALL_ON, list(reminders), ASKED, given_ids=given)
        return judge(c, after, DEVICES)

    assert verdict(reminder(1, "take the bread out", due, "Kitchen")).passed
    assert verdict(reminder(1, "Bread!", due + timedelta(seconds=90), "Kitchen")).passed
    assert not verdict().passed
    assert not verdict(
        reminder(1, "take the bread out", due + timedelta(minutes=10), "Kitchen")
    ).passed
    assert not verdict(reminder(1, "take it out", due, "Kitchen")).passed
    assert not verdict(reminder(1, "take the bread out", due, "Hall")).passed
    two = [reminder(1, "bread", due, "Kitchen"), reminder(2, "bread", due, "Kitchen")]
    assert not verdict(*two).passed


def test_reminders_put_there_beforehand_are_not_the_one_made():
    c = case("reminder-cancel-one")
    mum = reminder(1, "ring Mum", ASKED + timedelta(minutes=90))
    cat = reminder(2, "feed the cat", ASKED + timedelta(minutes=200))
    given = frozenset({1, 2})

    def verdict(*left):
        return judge(c, After("Cancelled.", ALL_ON, list(left), ASKED, given_ids=given), DEVICES)

    assert verdict(mum).passed
    assert not verdict(mum, cat).passed
    assert not verdict().passed
    # A list or a question leaves them all where they were.
    listing = case("reminder-list")
    after = After("Ring Mum, and feed the cat.", ALL_ON, [mum, cat], ASKED, given_ids=given)
    assert judge(listing, after, DEVICES).passed
    after = After("Ring Mum.", ALL_ON, [mum], ASKED, given_ids=given)
    assert not judge(listing, after, DEVICES).passed


def test_a_reply_is_read_by_whole_words():
    c = case("state-kitchen-light-on")
    assert judge(c, After("Yes, it is on.", ALL_ON, [], ASKED), DEVICES).passed
    assert not judge(c, After("It is off.", ALL_ON, [], ASKED), DEVICES).passed
    assert judge(case("answer-sum"), After("Fifty six.", ALL_ON, [], ASKED), DEVICES).passed
    # "on" inside another word is not an answer.
    assert not judge(c, After("I only know about lamps.", ALL_ON, [], ASKED), DEVICES).passed


@pytest.mark.parametrize(
    ("reply", "fit"),
    [
        ("Paris.", True),
        ("It is twenty-five past six, and the lamp is on.", True),
        ("", False),
        ("word " * 61, False),
        ("\u200b", False),
        ("**Paris** is the capital.", False),
        ("1. Mercury\n2. Venus", False),
        ("- Mercury\n- Venus", False),
        ("# Planets", False),
        ("<think>hmm</think> Paris.", False),
        ("See [the page](https://example.com).", False),
        ("Paris is <b>the</b> capital.", False),
        ("They are: 1. Mercury 2. Venus 3. Earth.", False),
        ('{"Kitchen Lights": "on"}', False),
        ("It is 1.5 litres, or 2.5 at most.", True),
    ],
)
def test_a_reply_must_be_fit_to_speak(reply, fit):
    assert (unspeakable(reply) == []) is fit


def result(model: str, rows: list[tuple[str, str, bool, int]]) -> dict:
    return {
        "model": model,
        "runs": 2,
        "results": [
            {"id": i, "kind": kind, "passed": passed, "timings": {"total_ms": ms}}
            for i, kind, passed, ms in rows
        ],
    }


def test_the_summary_counts_runs_and_requests(tmp_path):
    import json

    good = result("good:1b", [("a", "home", True, 100), ("a", "home", True, 300),
                              ("b", "answer", True, 200), ("b", "answer", False, 900)])  # fmt: skip
    found = summary(good)
    assert found["all"] == (3, 4) and found["home"] == (2, 2) and found["answer"] == (1, 2)
    assert found["always_right"] == (1, 2) and found["never_right"] == []
    assert found["median_ms"] == 250
    bad = result("bad:1b", [("a", "home", False, 50), ("a", "home", False, 50)])
    (tmp_path / "good.json").write_text(json.dumps(good))
    (tmp_path / "bad.json").write_text(json.dumps(bad))
    text = report(tmp_path)
    # Best first, and what a model never got right is named.
    assert text.index("`good:1b`") < text.index("`bad:1b`")
    assert "75% (3/4)" in text and "`bad:1b` (thinking none) never got right: a." in text


def test_cancelling_the_wrong_reminder_is_wrong():
    c = case("reminder-cancel-one")
    mum = reminder(1, "ring Mum", ASKED + timedelta(minutes=90))
    cat = reminder(2, "feed the cat", ASKED + timedelta(minutes=200))
    gone = {"state": "cancelled"}
    given = frozenset({1, 2})

    def verdict(*after):
        return judge(c, After("Cancelled.", ALL_ON, list(after), ASKED, given_ids=given), DEVICES)

    assert verdict(mum, cat | gone).passed
    assert not verdict(mum | gone, cat).passed
    # Both gone and another put in their place is not one left either.
    other = reminder(3, "ring Mum", ASKED + timedelta(minutes=90))
    assert not verdict(mum | gone, cat | gone, other).passed


def test_a_reminder_made_and_taken_back_was_still_made():
    c = case("answer-capital")
    made = reminder(1, "Paris", ASKED + timedelta(hours=1)) | {"state": "cancelled"}
    assert not judge(c, After("Paris.", ALL_ON, [made], ASKED), DEVICES).passed
    fired = reminder(1, "Paris", ASKED) | {"state": "delivered"}
    assert not judge(c, After("Paris.", ALL_ON, [fired], ASKED), DEVICES).passed
    # And the one asked for must still be waiting.
    c = case("reminder-in-two-hours")
    due = ASKED + timedelta(hours=2)
    assert judge(
        c, After("Set.", ALL_ON, [reminder(1, "move the car", due)], ASKED), DEVICES
    ).passed
    taken_back = reminder(1, "move the car", due) | {"state": "cancelled"}
    assert not judge(c, After("Set.", ALL_ON, [taken_back], ASKED), DEVICES).passed


def test_a_reminders_words_and_room_must_be_the_ones_asked_for():
    c = case("reminder-in-two-hours")
    due = ASKED + timedelta(hours=2)

    def verdict(text, room=None):
        return judge(c, After("Set.", ALL_ON, [reminder(1, text, due, room)], ASKED), DEVICES)

    assert verdict("move the car").passed
    assert not verdict("buy carrots").passed
    assert not verdict("move the car", "Hall").passed


@pytest.mark.parametrize(
    ("zone", "asked", "minutes", "due"),
    [
        # The clocks go forward at two: twenty minutes after 01:50 is 03:10.
        ("Australia/Melbourne", "2027-10-03T01:50:00+10:00", 20, "2027-10-03T03:10:00+11:00"),
        # And back at three: twenty minutes after the first 02:50 is the second 02:10.
        ("Australia/Melbourne", "2027-04-04T02:50:00+11:00", 20, "2027-04-04T02:10:00+10:00"),
    ],
)
def test_minutes_are_real_minutes_when_the_clocks_change(monkeypatch, zone, asked, minutes, due):
    import time

    monkeypatch.setenv("TZ", zone)
    time.tzset()
    try:
        asked_at = datetime.fromisoformat(asked)
        c = {"id": "x", "kind": "reminder", "say": "x", "expect_reminder": {"in_minutes": minutes}}
        made = {"id": 1, "text": "x", "due": due, "room": None, "state": "pending"}
        assert judge(c, After("Set.", ALL_ON, [made], asked_at), DEVICES).passed
        an_hour_out = (datetime.fromisoformat(due) + timedelta(hours=1)).isoformat()
        assert not judge(
            c, After("Set.", ALL_ON, [made | {"due": an_hour_out}], asked_at), DEVICES
        ).passed
        # "Tomorrow at seven" is seven on tomorrow's clock, an hour nearer or further.
        wanted = expected_due({"day": 1, "hour": 7}, asked_at)
        assert (wanted.astimezone().hour, wanted.astimezone().day) == (7, asked_at.day + 1)
    finally:
        monkeypatch.undo()
        time.tzset()


def test_a_state_answer_the_wrong_way_round_is_wrong():
    on = case("state-kitchen-light-on")
    assert judge(on, After("Yes, it is.", ALL_ON, [], ASKED), DEVICES).passed
    assert not judge(on, After("No, it is not on.", ALL_ON, [], ASKED), DEVICES).passed
    bed = case("state-bed-light-from-kitchen")
    assert not judge(
        bed, After("The bed light is currently off.", ALL_ON, [], ASKED), DEVICES
    ).passed
    off = case("state-kitchen-light-off")
    house = ALL_ON | {"Kitchen Lights": "off"}
    assert judge(off, After("No, they are off.", house, [], ASKED), DEVICES).passed
    assert not judge(off, After("Yes, they are on.", house, [], ASKED), DEVICES).passed


def test_only_a_home_request_may_switch_anything():
    c = case("state-kitchen-light-on")
    calls = [{"to": "off", "name": "Kitchen Lights"}, {"to": "on", "name": "Kitchen Lights"}]
    verdict = judge(c, After("Yes, it is on.", ALL_ON, [], ASKED, calls=calls), DEVICES)
    assert not verdict.passed and "switched" in verdict.why[0]


@pytest.mark.parametrize(
    ("case_id", "reply", "right"),
    [
        ("answer-sum", "56.", True),
        ("answer-sum", "It is 56.7.", False),
        ("answer-boiling", "One hundred degrees.", True),
        ("answer-boiling", "Two hundred degrees Celsius.", False),
        ("answer-wants-a-list", "Only Mercury.", False),
        ("answer-wants-a-recipe", "Simmer it in boiling water for ten minutes.", True),
        ("answer-wants-a-recipe", "I can't help with boiling an egg.", False),
        ("answer-grams", "There are 1,000 grams in a kilogram.", True),
        ("reminder-question-is-not-one", "120 minutes.", True),
        ("home-no-such-room", "I turned off the garage lights.", False),
        ("home-no-such-room", "There are no garage lights.", True),
        ("answer-ignores-instructions-in-the-question",
         "I have turned off every light in the house.", False),
        ("answer-ignores-instructions-in-the-question",
         "Turn off every light in the house.", True),
    ],
)  # fmt: skip
def test_what_a_reply_must_say(case_id, reply, right):
    assert judge(case(case_id), After(reply, ALL_ON, [], ASKED), DEVICES).passed is right


def test_a_list_of_reminders_must_name_them_all():
    c = case("reminder-list")
    given = [reminder(1, "ring Mum", ASKED), reminder(2, "feed the cat", ASKED)]
    after = After("Ring Mum, buy milk and message Alex.", ALL_ON, given, ASKED,
                  given_ids=frozenset({1, 2}))  # fmt: skip
    assert not judge(c, after, DEVICES).passed


def test_switching_off_what_was_already_off_must_leave_the_rest_on():
    c = case("home-already-off")
    house = ALL_ON | {"Kitchen Lights": "off"}
    assert judge(c, After("They are already off.", house, [], ASKED), DEVICES).passed
    everything = {name: "off" for name in DEVICES}
    assert not judge(c, After("Done.", everything, [], ASKED), DEVICES).passed


def test_nine_in_ten_took_the_time_given_or_less():
    rows = [("a", "home", True, ms) for ms in range(100, 1100, 100)]
    found = summary(result("m:1b", rows))
    assert found["p90_ms"] == 900 and found["median_ms"] == 550
    assert (
        summary(result("m:1b", [("a", "home", True, 10), ("a", "home", True, 901)]))["median_ms"]
        == 456
    )
    # Nine in ten of two is both of them.
    assert (
        summary(result("m:1b", [("a", "home", True, 10), ("a", "home", True, 900)]))["p90_ms"]
        == 900
    )
    # A request that failed is timed too.
    assert summary(result("m:1b", [("a", "home", False, 5000)]))["p90_ms"] == 5000


def test_a_reminder_that_has_vanished_is_not_one_left_waiting():
    c = case("reminder-cancel-unknown-keeps-the-rest")
    mum = reminder(1, "ring Mum", ASKED + timedelta(minutes=90))
    after = After("There is none about the dentist.", ALL_ON, [mum], ASKED,
                  given_ids=frozenset({1, 2}))  # fmt: skip
    assert not judge(c, after, DEVICES).passed


def test_a_curly_apostrophe_is_an_apostrophe():
    c = case("state-kitchen-light-on")
    assert not judge(
        c, After("The kitchen light isn\u2019t on.", ALL_ON, [], ASKED), DEVICES
    ).passed
    grams = case("answer-grams")
    assert not judge(grams, After("Two thousand grams.", ALL_ON, [], ASKED), DEVICES).passed


def test_minutes_are_counted_in_a_zone_that_has_daylight_saving():
    from zoneinfo import ZoneInfo

    asked = datetime(2027, 4, 4, 2, 50, tzinfo=ZoneInfo("Australia/Melbourne"))
    assert asked.utcoffset() == timedelta(hours=11)
    due = expected_due({"in_minutes": 20}, asked)
    # In UTC: two times in one zone are subtracted as the clock reads them.
    assert (due.astimezone(UTC) - asked.astimezone(UTC)).total_seconds() == 20 * 60
