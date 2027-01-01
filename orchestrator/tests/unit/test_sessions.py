import asyncio

from jarvis_orchestrator.sessions import SessionStore


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def store(clock: Clock, **overrides) -> SessionStore:
    options = {"idle_seconds": 300, "max_exchanges": 10, "max_count": 100} | overrides
    return SessionStore(clock=clock, **options)


def test_no_id_makes_a_new_session_each_time():
    sessions = store(Clock())
    first, second = sessions.open(None), sessions.open(None)
    assert first.id and second.id and first.id != second.id
    assert first.history == []


def test_the_same_id_returns_the_same_session_with_its_history():
    sessions = store(Clock())
    session = sessions.open("abc")
    sessions.record(session, "hello", "hi")
    again = sessions.open("abc")
    assert again is session
    assert again.history == [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
    ]


def test_an_unknown_id_is_kept_for_the_new_session():
    assert store(Clock()).open("from-home-assistant").id == "from-home-assistant"


def test_a_session_expires_after_the_idle_period():
    clock = Clock()
    sessions = store(clock, idle_seconds=300)
    sessions.record(sessions.open("abc"), "hello", "hi")
    clock.now += 300
    fresh = sessions.open("abc")
    assert fresh.id == "abc"
    assert fresh.history == []


def test_a_session_just_inside_the_idle_period_is_kept():
    clock = Clock()
    sessions = store(clock, idle_seconds=300)
    sessions.record(sessions.open("abc"), "hello", "hi")
    clock.now += 299.9
    assert len(sessions.open("abc").history) == 2


def test_each_request_restarts_the_idle_period():
    clock = Clock()
    sessions = store(clock, idle_seconds=300)
    sessions.record(sessions.open("abc"), "one", "1")
    for _ in range(5):
        clock.now += 200
        sessions.open("abc")
    assert len(sessions.open("abc").history) == 2


def test_expired_sessions_are_removed_from_memory():
    clock = Clock()
    sessions = store(clock, idle_seconds=300)
    for name in ("a", "b", "c"):
        sessions.open(name)
    clock.now += 301
    sessions.open("d")
    assert len(sessions) == 1


def test_history_keeps_only_the_most_recent_exchanges():
    sessions = store(Clock(), max_exchanges=2)
    session = sessions.open("abc")
    for n in range(1, 5):
        sessions.record(session, f"q{n}", f"a{n}")
    assert [m["content"] for m in session.history] == ["q3", "a3", "q4", "a4"]


def test_the_longest_idle_session_is_dropped_when_full():
    clock = Clock()
    sessions = store(clock, max_count=2)
    sessions.open("old")
    clock.now += 1
    sessions.open("newer")
    clock.now += 1
    sessions.open("newest")
    assert len(sessions) == 2
    assert sessions.open("newer").id == "newer"
    clock.now += 1
    # "old" was dropped, so it comes back empty rather than with its history.
    sessions.record(sessions.open("newest"), "q", "a")
    assert sessions.open("old").history == []


async def test_a_session_in_the_middle_of_a_turn_does_not_expire():
    clock = Clock()
    sessions = store(clock, idle_seconds=300)
    async with sessions.use("abc") as session:
        sessions.record(session, "hello", "hi")
        clock.now += 1000
        sessions.open("someone else")  # a request that would sweep out expired sessions
        assert len(sessions) == 2
    # Finishing a turn counts as use, so the idle period starts from here.
    clock.now += 299
    assert sessions.open("abc") is session


async def test_the_lock_lets_one_turn_through_at_a_time():
    session = store(Clock()).open("abc")
    order: list[str] = []

    async def turn(name: str) -> None:
        async with session.lock:
            order.append(f"{name} start")
            await asyncio.sleep(0)
            order.append(f"{name} end")

    await asyncio.gather(turn("a"), turn("b"))
    assert order == ["a start", "a end", "b start", "b end"]
