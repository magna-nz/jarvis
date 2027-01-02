"""The evaluation's own parts: the request file, the judge and the report.
No model is asked anything here."""

from datetime import datetime, timedelta

import pytest

from evals.judge import After, expected_due, judge, unspeakable
from evals.run import KINDS, load_cases, report, summary

HOUSE, CASES = load_cases()
DEVICES = list(HOUSE)
ASKED = datetime(2027, 1, 4, 14, 0, 30)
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
        checked = {"expect_on", "expect_off", "expect_reminder", "expect_pending", "reply_any",
                   "reply_none"} & set(c)  # fmt: skip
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
    assert expected_due(expect, ASKED) == due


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
        ("**Paris** is the capital.", False),
        ("1. Mercury\n2. Venus", False),
        ("- Mercury\n- Venus", False),
        ("# Planets", False),
        ("<think>hmm</think> Paris.", False),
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
