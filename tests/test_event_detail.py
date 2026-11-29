"""Enter / o in the calendar: the event in a popup, filled in from the server."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta

import pytest

from ewstui import teams
from ewstui.app import EwstuiApp
from ewstui.config import config_from_args
from ewstui.demo_backend import DemoCalendarClient, DemoMailClient
from ewstui.event_detail import (
    EventDetailScreen,
    format_duration,
    format_event_when,
    render_event_detail,
    summarize_responses,
)
from ewstui.ews_client import EventDetail, EventSummary
from ewstui.screens import InviteResponseScreen
from ewstui.widgets.calendar_view import CalendarView


def summary(start: datetime, end: datetime, all_day: bool = False) -> EventSummary:
    return EventSummary("x", "c", "Sync", start, end, "Room 4B", "boss@corp.example", all_day)


def test_format_duration() -> None:
    assert format_duration(timedelta(minutes=15)) == "15 min"
    assert format_duration(timedelta(hours=1)) == "1 h"
    assert format_duration(timedelta(hours=1, minutes=30)) == "1 h 30 min"
    assert format_duration(timedelta(days=2)) == "2 days"


def test_format_event_when() -> None:
    assert (
        format_event_when(summary(datetime(2026, 11, 27, 15), datetime(2026, 11, 27, 16, 30)))
        == "Fri 2026-11-27 · 15:00–16:30 (1 h 30 min)"
    )
    # All day: Exchange's end is the following midnight
    assert (
        format_event_when(summary(datetime(2026, 9, 28), datetime(2026, 9, 29), all_day=True))
        == "Mon 2026-09-28 · all day"
    )
    assert (
        format_event_when(summary(datetime(2026, 9, 28), datetime(2026, 9, 30), all_day=True))
        == "Mon 2026-09-28 – Tue 2026-09-29 · all day (2 days)"
    )
    assert (
        format_event_when(summary(datetime(2026, 11, 27, 22), datetime(2026, 11, 28, 1)))
        == "Fri 2026-11-27 22:00 – Sat 2026-11-28 01:00 (3 h)"
    )


def test_summarize_responses() -> None:
    responses = {"a": "Accept", "b": "Accept", "c": "Decline", "d": "NoResponseReceived"}
    assert (
        summarize_responses(["a", "b", "c", "d", "e"], responses)
        == "2 accepted · 1 declined · 2 no answer"
    )


def test_render_shows_people_answers_rooms_and_description() -> None:
    ev = DemoCalendarClient().get_event("e4")  # the retro: four invited, a room
    text = render_event_detail(ev, {}).plain
    assert "Friday retro" in text and "Where      Aquarium" in text
    assert "You        ✓ accepted  i to change" in text
    assert "Attendees (4)  2 accepted · 1 declined · 1 no answer" in text
    assert "✗ Sam Okafor <dev2@corp.example>" in text
    assert "? Priya Mehta <pm@corp.example>  optional" in text
    assert (
        "Rooms (1)  1 accepted" in text and "✓ Aquarium (8 seats) <aquarium@corp.example>" in text
    )
    assert "What went well" in text


def test_render_before_and_after_loading() -> None:
    ev = summary(datetime(2026, 11, 27, 15), datetime(2026, 11, 27, 16))
    assert "Loading attendees and description…" in render_event_detail(ev, {}, loading=True).plain
    assert (
        "Couldn't load the rest of the event: timed out"
        in render_event_detail(ev, {}, error="timed out").plain
    )
    detail = EventDetail(**vars(ev))
    text = render_event_detail(detail, {}).plain
    assert "Attendees" not in text and "Description\n(none)" in text


def big_meeting(n: int) -> EventDetail:
    """A meeting with `n` attendees, the first one declined."""
    people = [f"p{i}@corp.example" for i in range(n)]
    return EventDetail(
        "big",
        "c",
        "All hands",
        datetime(2026, 11, 27, 15),
        datetime(2026, 11, 27, 16),
        "Hall A",
        "ceo@corp.example",
        False,
        attendees=people,
        responses={address: "Accept" for address in people} | {people[0]: "Decline"},
        is_meeting=True,
    )


def test_a_long_attendee_list_is_folded() -> None:
    text = render_event_detail(big_meeting(30), {}).plain
    assert "Attendees (30)  29 accepted · 1 declined" in text  # the counts cover everyone
    assert "p5@corp.example" in text and "p6@corp.example" not in text
    assert "… 24 more · a shows all" in text
    full = render_event_detail(big_meeting(30), {}, all_people=True).plain
    assert "p29@corp.example" in full and "a shows fewer" in full and "more ·" not in full


def test_a_short_list_is_never_folded() -> None:
    text = render_event_detail(big_meeting(8), {}).plain
    assert "p7@corp.example" in text and "more" not in text and "a shows" not in text


async def test_a_shows_all_attendees_and_folds_them_again(tmp_path) -> None:
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(app, pilot)
        app.push_screen(EventDetailScreen(big_meeting(30)))
        await settle(app, pilot)

        def shown() -> str:
            return str(app.screen.query_one("#event-text").render())

        assert "p29@corp.example" not in shown()
        await pilot.press("a")
        await pilot.pause()
        assert "p29@corp.example" in shown()
        await pilot.press("a")
        await pilot.pause()
        assert "p29@corp.example" not in shown()


def test_render_says_t_joins_a_teams_meeting() -> None:
    assert (
        "Teams      T joins the meeting"
        in render_event_detail(DemoCalendarClient().get_event("e2"), {}).plain
    )


# -- in the app -----------------------------------------------------------------


def make_app(tmp_path, calendar=None) -> EwstuiApp:
    cfg = config_from_args(["--demo", "--priority-file", str(tmp_path / "todo.txt")])
    calendar = calendar or DemoCalendarClient()
    app = EwstuiApp(DemoMailClient(calendar=calendar), calendar, cfg)
    # From today, a week: the demo events are today and the next days
    # (whatever weekday the tests run on).
    app.calendar_range_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    app.calendar_range_days = 7
    return app


async def settle(app, pilot) -> None:
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


async def open_event(app, pilot, event_id: str, key: str = "enter") -> None:
    await pilot.press("3")
    await settle(app, pilot)
    cal = app.query_one("#calendar", CalendarView)
    cal.move_cursor(row=cal.get_row_index(event_id))
    await pilot.press(key)
    await settle(app, pilot)


@pytest.mark.parametrize("key", ["enter", "o", "l"])
async def test_enter_opens_the_event_in_full(tmp_path, key) -> None:
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(app, pilot)
        await open_event(app, pilot, "e4", key)
        assert isinstance(app.screen, EventDetailScreen)
        assert isinstance(app.screen.event, EventDetail)
        text = str(app.screen.query_one("#event-text").render())
        assert "Sam Okafor" in text and "What went well" in text
        await pilot.press("escape")
        await settle(app, pilot)
        assert not isinstance(app.screen, EventDetailScreen)


async def test_moving_the_cursor_fetches_nothing(tmp_path, monkeypatch) -> None:
    calendar = DemoCalendarClient()
    app = make_app(tmp_path, calendar)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(app, pilot)
        await pilot.press("3")
        await settle(app, pilot)
        calls = []
        monkeypatch.setattr(calendar, "list_events", lambda *a: calls.append(a) or [])
        monkeypatch.setattr(calendar, "get_event", lambda *a: calls.append(a))
        await pilot.press("j", "j", "k")
        await settle(app, pilot)
    assert calls == []


async def test_popup_shows_at_once_while_the_details_load(tmp_path, monkeypatch) -> None:
    calendar = DemoCalendarClient()
    release = threading.Event()
    real = calendar.get_event
    monkeypatch.setattr(calendar, "get_event", lambda eid: release.wait(5) and real(eid))
    app = make_app(tmp_path, calendar)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(app, pilot)
        await pilot.press("3")
        await settle(app, pilot)
        cal = app.query_one("#calendar", CalendarView)
        cal.move_cursor(row=cal.get_row_index("e4"))
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, EventDetailScreen)
        assert "Loading attendees" in str(app.screen.query_one("#event-text").render())
        release.set()
        await settle(app, pilot)
        assert "Sam Okafor" in str(app.screen.query_one("#event-text").render())


async def test_a_failed_fetch_is_shown_in_the_popup(tmp_path, monkeypatch) -> None:
    calendar = DemoCalendarClient()

    def fail(event_id):
        raise TimeoutError("gateway timed out")

    monkeypatch.setattr(calendar, "get_event", fail)
    app = make_app(tmp_path, calendar)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(app, pilot)
        await open_event(app, pilot, "e4")
        text = str(app.screen.query_one("#event-text").render())
        assert "Couldn't load the rest of the event: gateway timed out" in text
        assert "Friday retro" in text  # what the agenda knew stays


async def test_T_in_the_popup_joins_the_teams_meeting(tmp_path, monkeypatch) -> None:
    joined = []
    monkeypatch.setattr(teams, "join_meeting", lambda link: joined.append(link) or "app")
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(app, pilot)
        await open_event(app, pilot, "e2")
        await pilot.press("T")
        await settle(app, pilot)
        assert not isinstance(app.screen, EventDetailScreen)
    assert joined == [
        "https://teams.microsoft.com/l/meetup-join/19%3ameeting_demo%40thread.v2/0?context=%7b%7d"
    ]


async def test_d_in_the_popup_deletes_the_event(tmp_path) -> None:
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(app, pilot)
        await open_event(app, pilot, "e1")
        await pilot.press("d")
        await settle(app, pilot)
        assert "e1" not in {e.id for e in app.calendar_client._events}
        cal = app.query_one("#calendar", CalendarView)
        assert "e1" not in {row.value for row in cal.rows}


def test_render_offers_i_only_for_meetings_others_organised() -> None:
    calendar = DemoCalendarClient()
    assert (
        "You        ✓ accepted  i to change"
        in render_event_detail(calendar.get_event("e4"), {}).plain
    )
    standup = calendar.get_event("e1")  # an appointment: nobody invited
    assert "i to" not in render_event_detail(standup, {}).plain


async def answer(app, pilot, key: str, *, toggle_send: bool = False) -> None:
    await pilot.press("i")
    await settle(app, pilot)
    assert isinstance(app.screen, InviteResponseScreen)
    if toggle_send:
        await pilot.press("s")
    await pilot.press(key)
    await settle(app, pilot)


async def test_i_changes_your_answer_and_the_popup_shows_it(tmp_path) -> None:
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(app, pilot)
        await open_event(app, pilot, "e4")
        await answer(app, pilot, "t")
        assert isinstance(app.screen, EventDetailScreen)
        assert app.screen.event.my_response == "Tentative"
        assert "~ tentative  i to change" in str(app.screen.query_one("#event-text").render())
    assert app.calendar_client.event_responses == [
        {"event_id": "e4", "response": "tentative", "note": "", "send": True, "proposed": None}
    ]


async def test_answering_without_sending(tmp_path) -> None:
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(app, pilot)
        await open_event(app, pilot, "e4")
        await answer(app, pilot, "a", toggle_send=True)
    assert app.calendar_client.event_responses[0]["send"] is False


async def test_declining_closes_the_popup_and_drops_the_event(tmp_path) -> None:
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(app, pilot)
        await open_event(app, pilot, "e4")
        await answer(app, pilot, "d")
        assert not isinstance(app.screen, (EventDetailScreen, InviteResponseScreen))
        assert "e4" not in {row.value for row in app.query_one("#calendar", CalendarView).rows}


async def test_i_on_an_appointment_says_theres_nothing_to_answer(tmp_path) -> None:
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(app, pilot)
        await open_event(app, pilot, "e1")
        await pilot.press("i")
        await settle(app, pilot)
        assert isinstance(app.screen, EventDetailScreen)
    assert app.calendar_client.event_responses == []


async def test_a_failed_answer_keeps_the_popup_as_it_was(tmp_path, monkeypatch) -> None:
    app = make_app(tmp_path)

    def fail(*a, **kw):
        raise ConnectionError("gateway down")

    monkeypatch.setattr(app.calendar_client, "respond_to_event", fail)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(app, pilot)
        await open_event(app, pilot, "e4")
        await answer(app, pilot, "d")
        assert isinstance(app.screen, EventDetailScreen)
        assert app.screen.event.my_response == "Accept"
        assert "Loading" not in str(app.screen.query_one("#event-text").render())


def test_live_respond_to_event_sends_the_answer() -> None:
    from types import SimpleNamespace

    from exchangelib.items import SAVE_ONLY, SEND_AND_SAVE_COPY

    from ewstui.ews_client import CalendarClient

    calls = []
    item = SimpleNamespace(
        accept=lambda **kw: calls.append(("accept", kw)),
        tentatively_accept=lambda **kw: calls.append(("tentative", kw)),
        decline=lambda **kw: calls.append(("decline", kw)),
    )

    class Query:
        def only(self, *fields):
            return self

        def get(self, id):
            return item

    client = CalendarClient(SimpleNamespace(calendar=SimpleNamespace(all=Query)))
    client.respond_to_event("ev1", "accept", note="See you")
    client.respond_to_event("ev1", "decline", send=False)
    client.respond_to_event(
        "ev1", "tentative", proposed=(datetime(2026, 12, 1, 10), datetime(2026, 12, 1, 11))
    )
    assert calls[0] == ("accept", {"message_disposition": SEND_AND_SAVE_COPY, "body": "See you"})
    assert calls[1] == ("decline", {"message_disposition": SAVE_ONLY, "body": None})
    assert calls[2][0] == "tentative" and {"proposed_start", "proposed_end"} <= set(calls[2][1])


async def test_Y_copies_the_description(tmp_path, monkeypatch) -> None:
    app = make_app(tmp_path)
    copied = []
    monkeypatch.setattr(app, "copy_to_clipboard", copied.append)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(app, pilot)
        await open_event(app, pilot, "e4")
        await pilot.press("Y")
        await settle(app, pilot)
    assert copied and copied[0].startswith("What went well")
