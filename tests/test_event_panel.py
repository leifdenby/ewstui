"""c: a calendar event from the email being read (a save-the-date without
an invite), in a panel next to the email."""

from __future__ import annotations

import inspect
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import exchangelib
from exchangelib import CalendarItem, EWSDateTime, EWSTimeZone

from ewstui.app import EwstuiApp
from ewstui.config import config_from_args
from ewstui.demo_backend import DemoCalendarClient, DemoMailClient
from ewstui.event_panel import EventFromEmailPanel, event_subject, parse_time
from ewstui.ews_client import CalendarClient, EventSummary
from ewstui.invites import find_clashing_events, format_clash
from ewstui.widgets.date_picker import DatePicker, add_months
from ewstui.widgets.message_table import MessageTable
from ewstui.widgets.preview import PreviewPane


def test_event_subject_drops_save_the_date_and_reply_prefixes():
    assert event_subject("Fwd: SAVE THE DATE: Autumn workshop") == "Autumn workshop"
    assert event_subject("Save-the-date – Christmas party!") == "Christmas party"
    assert event_subject("[EXT] Re: Save the date") == "Save the date"  # nothing left: keep it
    assert event_subject("Board meeting") == "Board meeting"


def summary(eid: str, start: datetime, end: datetime, all_day: bool = False) -> EventSummary:
    return EventSummary(eid, "ck", f"event {eid}", start, end, "", "", all_day)


def test_find_clashing_events_counts_all_day_and_each_event_once():
    day = datetime(2026, 10, 14)
    offsite = summary("off", day, day + timedelta(days=2), all_day=True)
    standup = summary("su", day + timedelta(hours=9), day + timedelta(hours=9, minutes=15))
    lunch = summary("l", day + timedelta(hours=12), day + timedelta(hours=13))
    next_day = summary("nd", day + timedelta(days=1, hours=10), day + timedelta(days=1, hours=11))
    later = summary("x", day + timedelta(days=5), day + timedelta(days=5, hours=1))
    events = [lunch, standup, offsite, next_day, offsite, later]  # offsite: looked up on both days
    # An all-day event on the 14th clashes with everything that day.
    assert find_clashing_events(events, day, day + timedelta(days=1)) == [offsite, standup, lunch]
    # 11:30–12:30 only with the lunch and the all-day offsite.
    start = day + timedelta(hours=11, minutes=30)
    assert find_clashing_events(events, start, start + timedelta(hours=1)) == [offsite, lunch]
    # Over two days: both days' events, the offsite once.
    two = find_clashing_events(events, day, day + timedelta(days=2))
    assert two == [offsite, standup, lunch, next_day]


def test_format_clash():
    day = datetime(2026, 10, 14)
    standup = summary("su", day + timedelta(hours=9), day + timedelta(hours=9, minutes=15))
    assert format_clash(standup, with_day=False) == "09:00–09:15 event su"
    assert format_clash(standup, with_day=True) == "Wed 14 Oct 09:00–09:15 event su"
    offsite = summary("off", day, day + timedelta(days=2), all_day=True)
    assert format_clash(offsite, with_day=False) == "all day until Thu 15 Oct event off"
    holiday = summary("h", day, day + timedelta(days=1), all_day=True)
    assert format_clash(holiday, with_day=False) == "all day event h"


def test_parse_time():
    assert parse_time("9") == time(9)
    assert parse_time("09.30") == time(9, 30)
    assert parse_time("1415") == time(14, 15)
    assert parse_time("25:00") is None and parse_time("soon") is None


def test_add_months_clamps_the_day():
    assert add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert add_months(date(2026, 12, 15), 1) == date(2027, 1, 15)
    assert add_months(date(2026, 1, 15), -1) == date(2025, 12, 15)


def test_all_day_events_are_created_with_dates(monkeypatch):
    item_cls = MagicMock()
    monkeypatch.setattr(exchangelib, "CalendarItem", item_cls)
    start = datetime(2026, 10, 14)
    CalendarClient(SimpleNamespace(calendar="cal")).create_event(
        "Workshop", start, start + timedelta(days=2), is_all_day=True
    )
    kwargs = item_cls.call_args.kwargs
    # Midnight to midnight as date-times: given EWSDates, exchangelib would
    # add a day to the end (it takes the last day) and make it 3 days long.
    tz = EWSTimeZone.localzone()
    assert kwargs["start"] == EWSDateTime(2026, 10, 14, tzinfo=tz)
    assert kwargs["end"] == EWSDateTime(2026, 10, 16, tzinfo=tz)
    assert kwargs["is_all_day"] is True
    inspect.signature(CalendarItem).bind(**{k: v for k, v in kwargs.items()})  # real field names
    item_cls.return_value.save.assert_called_once_with()  # no invitations


# -- in the app (demo) --------------------------------------------------------


def make_app(tmp_path) -> EwstuiApp:
    cfg = config_from_args(["--demo", "--priority-file", str(tmp_path / "todo.txt")])
    calendar = DemoCalendarClient()
    return EwstuiApp(DemoMailClient(calendar=calendar, with_invites=True), calendar, cfg)


async def settle(app, pilot):
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


async def open_panel(app, pilot, message_id="std1"):
    await pilot.pause()
    table = app.query_one("#messages", MessageTable)
    await pilot.press(*["j"] * table.get_row_index(message_id), "o", "c")
    await settle(app, pilot)
    return app.screen.query_one(EventFromEmailPanel)


async def test_panel_starts_from_the_save_the_date(tmp_path):
    app = make_app(tmp_path)
    workshop = date.today() + timedelta(days=18)
    async with app.run_test(size=(160, 45)) as pilot:
        panel = await open_panel(app, pilot)
        assert (
            app.query_one("#preview", PreviewPane).region.width > 40
        )  # the email stays readable beside it
        assert panel.query_one("#ev-subject").value == "Autumn ML workshop"
        picker = panel.query_one(DatePicker)
        assert picker.value == workshop and isinstance(app.focused, DatePicker)
        assert picker.marked == [workshop, workshop + timedelta(days=1)]
        assert (
            panel.query_one("#ev-start").value == "10:00"
            and panel.query_one("#ev-end").value == "16:00"
        )
        assert not panel.query_one("#ev-allday").value  # a time range was found
        assert "new event" in str(app.query_one("#statusbar").render())


async def test_pick_another_day_and_create(tmp_path):
    app = make_app(tmp_path)
    workshop = date.today() + timedelta(days=18)
    async with app.run_test(size=(160, 45)) as pilot:
        panel = await open_panel(app, pilot)
        panel.query_one("#ev-attendees").value = ""  # a save-the-date: your calendar only
        await pilot.press("n")  # the next date from the email: the dinner
        await pilot.press("l", "h", "j", "k")  # and around the calendar, ending where it started
        await pilot.press("ctrl+s")
        await settle(app, pilot)
        assert not app.screen.query(EventFromEmailPanel)  # closed
        assert isinstance(app.focused, PreviewPane)
        created = app.calendar_client._events[-1]
        assert created.subject == "Autumn ML workshop"
        assert created.start == datetime.combine(workshop + timedelta(days=1), time(10))
        assert created.end == datetime.combine(workshop + timedelta(days=1), time(16))
        assert (
            "From the email “Save the date: Autumn ML workshop”"
            in app.calendar_client.last_created_body
        )


async def test_typed_date_and_all_day(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=(160, 45)) as pilot:
        panel = await open_panel(app, pilot)
        panel.query_one("#ev-date-text").focus()
        await pilot.press(*"tomorrow", "enter")
        await pilot.pause()
        assert panel.query_one(DatePicker).value == date.today() + timedelta(days=1)
        panel.query_one("#ev-allday").value = True
        await pilot.press("v", "l")  # and the day after: two days
        await pilot.press("ctrl+s")
        await settle(app, pilot)
        created = app.calendar_client._events[-1]
        start = datetime.combine(date.today() + timedelta(days=1), time.min)
        assert created.is_all_day and (created.start, created.end) == (
            start,
            start + timedelta(days=2),
        )


async def test_timed_event_over_selected_days(tmp_path):
    app = make_app(tmp_path)
    workshop = date.today() + timedelta(days=18)
    async with app.run_test(size=(160, 45)) as pilot:
        panel = await open_panel(app, pilot)  # 10:00–16:00 from the email
        panel.query_one("#ev-attendees").value = ""  # your calendar only: the whole email
        await pilot.press("v", "l", "l")
        await pilot.pause()
        picker = panel.query_one(DatePicker)
        assert picker.days == (workshop, workshop + timedelta(days=2))
        assert "(3 days" in str(panel.query_one("#ev-day").render())
        await pilot.press("ctrl+s")
        await settle(app, pilot)
        created = app.calendar_client._events[-1]
        assert (created.start, created.end) == (
            datetime.combine(workshop, time(10)),
            datetime.combine(workshop + timedelta(days=2), time(16)),
        )
        body = app.calendar_client.last_created_body
        assert body.endswith("A proper invite follows later.\n")  # the whole email text


async def test_selecting_backwards_and_escape_ends_the_selection_first(tmp_path):
    app = make_app(tmp_path)
    workshop = date.today() + timedelta(days=18)
    async with app.run_test(size=(160, 45)) as pilot:
        panel = await open_panel(app, pilot)
        await pilot.press("v", "k")  # a week back: the range is still first..last
        await pilot.pause()
        picker = panel.query_one(DatePicker)
        assert picker.days == (workshop - timedelta(days=7), workshop)
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen.query(EventFromEmailPanel)  # still open
        assert picker.anchor is None and picker.days == (workshop - timedelta(days=7),) * 2
        await pilot.press("escape")
        await pilot.pause()
        assert not app.screen.query(EventFromEmailPanel)


async def test_a_date_range_in_the_email_is_selected(tmp_path):
    mail_app = make_app(tmp_path)
    conference = date.today() + timedelta(days=40)
    end = conference + timedelta(days=2)
    detail = mail_app.mail_client.get_message("inbox", "std1")
    if end.month != conference.month:  # keep the range within a month, as written in emails
        conference, end = conference.replace(day=1), conference.replace(day=3)
    detail.body_text = f"The conference runs {conference.day}–{end.day} {conference:%B %Y}. Registration opens soon."
    async with mail_app.run_test(size=(160, 45)) as pilot:
        panel = await open_panel(mail_app, pilot)
        picker = panel.query_one(DatePicker)
        assert picker.days == (conference, end)
        assert panel.query_one("#ev-allday").value
        assert conference + timedelta(days=1) in picker.marked
        await pilot.press("ctrl+s")
        await settle(mail_app, pilot)
        created = mail_app.calendar_client._events[-1]
        assert (
            created.is_all_day
            and created.start.date() == conference
            and created.end.date() == end + timedelta(days=1)
        )


async def test_bad_times_keep_the_panel_open(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=(160, 45)) as pilot:
        panel = await open_panel(app, pilot)
        before = len(app.calendar_client._events)
        panel.query_one("#ev-end").value = "09:00"  # before the start
        await pilot.press("ctrl+s")
        await settle(app, pilot)
        assert app.screen.query(EventFromEmailPanel) and len(app.calendar_client._events) == before


async def test_escape_closes_and_the_day_shows_your_calendar(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=(160, 45)) as pilot:
        panel = await open_panel(app, pilot, message_id="m1")  # no dates in it: today
        assert panel.query_one(DatePicker).value == date.today()
        assert panel.query_one("#ev-allday").value  # no time range found: all day
        panel.query_one("#ev-allday").value = False
        panel.query_one("#ev-start").value = "14:00"
        panel.query_one("#ev-end").value = "15:00"
        await settle(app, pilot)
        assert "1:1 with manager" in str(
            panel.query_one("#ev-day").render()
        )  # the demo calendar today
        await pilot.press("escape")
        await pilot.pause()
        assert not app.screen.query(EventFromEmailPanel)


async def test_an_all_day_event_lists_what_it_clashes_with(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=(160, 45)) as pilot:
        panel = await open_panel(app, pilot, message_id="m1")  # no dates: today, all day
        assert panel.query_one("#ev-allday").value
        text = str(panel.query_one("#ev-day").render())
        assert "1:1 with manager" in text and "all-day meeting" not in text
        await pilot.press("v", "l")  # and tomorrow: today's events still listed, with the day
        await settle(app, pilot)
        text = str(panel.query_one("#ev-day").render())
        assert f"{date.today():%a %d %b}" in text and "1:1 with manager" in text


async def test_switching_view_closes_the_panel(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=(160, 45)) as pilot:
        await open_panel(app, pilot)
        app.query_one("#preview", PreviewPane).focus()
        await pilot.press("3")
        await pilot.pause()
        assert not app.screen.query(EventFromEmailPanel)


# -- inviting everyone on the email, and booking a room -----------------------


def test_chain_attendees_is_everyone_on_the_email_but_you():
    from ewstui.event_panel import chain_attendees

    detail = SimpleNamespace(
        sender="xiaohua@corp.example",
        to=["You@corp.example", "kpn@corp.example"],
        cc=["kpn@corp.example", "team@corp.example", "Undisclosed recipients"],
    )
    assert chain_attendees(detail, "you@corp.example") == [
        "xiaohua@corp.example",
        "kpn@corp.example",
        "team@corp.example",
    ]
    mine = SimpleNamespace(sender="you@corp.example", to=["a@corp.example"], cc=[])
    assert chain_attendees(mine, "you@corp.example") == ["a@corp.example"]  # your own email
    alone = SimpleNamespace(sender="you@corp.example", to=["you@corp.example"], cc=[])
    assert chain_attendees(alone, "you@corp.example") == []


async def test_everyone_on_the_email_is_invited_by_default(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=(160, 45)) as pilot:
        panel = await open_panel(app, pilot)  # from friend@, to you
        assert panel.query_one("#ev-attendees").value == "friend@corp.example"
        assert "Ctrl+S invite 1" in panel.border_subtitle
        await pilot.press("ctrl+s")
        await settle(app, pilot)
        assert not app.screen.query(EventFromEmailPanel)
    assert app.calendar_client.last_created_attendees == ["friend@corp.example"]


async def test_an_empty_invite_field_only_adds_it_to_your_calendar(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=(160, 45)) as pilot:
        panel = await open_panel(app, pilot)
        panel.query_one("#ev-attendees").value = ""
        await pilot.pause()
        assert "Ctrl+S create" in panel.border_subtitle
        await pilot.press("ctrl+s")
        await settle(app, pilot)
    assert app.calendar_client.last_created_attendees == []


async def test_a_bad_attendee_keeps_the_panel_open(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=(160, 45)) as pilot:
        panel = await open_panel(app, pilot)
        before = len(app.calendar_client._events)
        panel.query_one("#ev-attendees").value = "friend@corp.example, Casey"
        await pilot.press("ctrl+s")
        await settle(app, pilot)
        assert app.screen.query(EventFromEmailPanel) and len(app.calendar_client._events) == before


async def test_ctrl_r_finds_a_room_and_books_it_with_the_meeting(tmp_path):
    from ewstui.demo_backend import DEMO_ROOMS
    from ewstui.room_grid import FindRoomScreen, RoomGrid

    app = make_app(tmp_path)
    app.config.rooms = list(DEMO_ROOMS)
    workshop = date.today() + timedelta(days=18)
    async with app.run_test(size=(160, 45)) as pilot:
        panel = await open_panel(app, pilot)  # 10:00–16:00 from the email
        panel.query_one("#ev-end").value = "11:30"
        await pilot.press("ctrl+r")
        await settle(app, pilot)
        finder = app.screen
        assert isinstance(finder, FindRoomScreen)
        assert finder._day == workshop and finder.attendees == ["friend@corp.example"]
        assert finder.query_one("#room-duration").value == "90"
        grid = finder.query_one(RoomGrid)
        room = DEMO_ROOMS[0]
        two_pm = datetime.combine(workshop, time(14))
        grid.move_cursor(row=finder._room_offset, column=1 + finder._slots.index(two_pm))
        await pilot.press("enter")
        await settle(app, pilot)
        assert app.screen.query(EventFromEmailPanel)  # back in the panel
        assert panel.query_one("#ev-location").value == room.name
        assert (panel.query_one("#ev-start").value, panel.query_one("#ev-end").value) == (
            "14:00",
            "15:30",
        )
        await pilot.press("ctrl+s")
        await settle(app, pilot)
    calendar = app.calendar_client
    assert calendar.last_created_attendees == ["friend@corp.example"]
    created = calendar._events[-1]
    assert (created.start, created.location) == (two_pm, room.name)
    assert any(b.start == two_pm for b in calendar.room_bookings[room.email])  # booked


async def test_typing_over_the_room_unbooks_it(tmp_path):
    from ewstui.ews_client import Room

    app = make_app(tmp_path)
    async with app.run_test(size=(160, 45)) as pilot:
        panel = await open_panel(app, pilot)
        start = datetime.combine(date.today() + timedelta(days=18), time(14))
        panel.set_room(
            [Room("Havgus", "havgus@corp.example")], start, start + timedelta(hours=1), []
        )
        await pilot.pause()
        assert panel.values()["rooms"] and panel.values()["attendees"] == []
        panel.query_one("#ev-location").value = "Café downstairs"
        await pilot.pause()
        assert panel.values()["rooms"] == []


# -- the event's notes (the invite's text) ------------------------------------


def test_meeting_notes_has_one_re():
    from ewstui.event_panel import meeting_notes

    assert meeting_notes("Re: Re: SWS - Python re-impl?") == "Re: SWS - Python re-impl?"
    assert meeting_notes("Planning") == "Re: Planning"


async def test_a_meeting_gets_short_notes_not_the_whole_email(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=(160, 45)) as pilot:
        panel = await open_panel(app, pilot)  # friend@ invited
        assert "Re: Save the date: Autumn ML workshop" in str(panel.query_one("#ev-notes").render())
        await pilot.press("ctrl+s")
        await settle(app, pilot)
    assert app.calendar_client.last_created_body == "Re: Save the date: Autumn ML workshop"


async def test_calendar_only_keeps_the_email_text(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=(160, 45)) as pilot:
        panel = await open_panel(app, pilot)
        panel.query_one("#ev-attendees").value = ""
        await pilot.pause()
        assert "the email's text" in str(panel.query_one("#ev-notes").render())
        await pilot.press("ctrl+s")
        await settle(app, pilot)
    body = app.calendar_client.last_created_body
    assert body.startswith("From the email “Save the date: Autumn ML workshop”")
    assert body.endswith("A proper invite follows later.\n")


async def test_ctrl_e_edits_the_notes(tmp_path):
    from ewstui.event_panel import NotesEditor
    from ewstui.widgets.vim_text_area import VimTextArea

    app = make_app(tmp_path)
    async with app.run_test(size=(160, 45)) as pilot:
        panel = await open_panel(app, pilot)
        panel.query_one("#ev-location").focus()  # Ctrl+E from inside a field too
        await pilot.press("ctrl+e")
        await pilot.pause()
        editor = app.screen
        assert isinstance(editor, NotesEditor)
        area = editor.query_one(VimTextArea)
        assert area.text == "Re: Save the date: Autumn ML workshop"
        area.text = "Let's go through SWS.\n\nAgenda:\n- Fortran code\n- RMSE"
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert app.screen.query(EventFromEmailPanel)
        assert "Agenda:" in str(panel.query_one("#ev-notes").render())
        # Discarding a second edit keeps the first.
        await pilot.press("ctrl+e")
        await pilot.pause()
        app.screen.query_one(VimTextArea).text = "nope"
        await pilot.press("escape", ":", "q", "!", "enter")
        await pilot.pause()
        assert not isinstance(app.screen, NotesEditor)
        await pilot.press("ctrl+s")
        await settle(app, pilot)
    body = app.calendar_client.last_created_body
    assert body == "Let's go through SWS.\n\nAgenda:\n- Fortran code\n- RMSE"


async def test_edited_notes_are_kept_for_a_calendar_only_event(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=(160, 45)) as pilot:
        panel = await open_panel(app, pilot)
        panel.query_one("#ev-attendees").value = ""
        panel._notes = "Just for me"
        await pilot.press("ctrl+s")
        await settle(app, pilot)
    assert app.calendar_client.last_created_body == "Just for me"
