"""The calendar as a week grid: days as columns, the time of day as rows,
overlapping events side by side, all-day events in a strip above; v
switches between it and the agenda list."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
import tomlkit
from rich.cells import cell_len

from ewstui import config_file
from ewstui.app import EwstuiApp
from ewstui.config import config_from_args
from ewstui.demo_backend import DemoCalendarClient, DemoMailClient
from ewstui.event_detail import EventDetailScreen
from ewstui.ews_client import EventSummary
from ewstui.week_layout import (
    EventBlock,
    assign_lanes,
    build_day_label,
    choose_default_top_row,
    choose_visible_days,
    count_hidden_blocks,
    fit_text,
    layout_day,
    list_all_day_events,
    map_event_to_rows,
    order_day_events,
    scroll_to_show_rows,
    split_width,
)
from ewstui.widgets.calendar_view import CalendarView
from ewstui.widgets.week_grid import WeekGrid, _Line

MONDAY = date(2026, 9, 28)


def at(day: int, hour: int, minute: int = 0) -> datetime:
    """Build a time on the test week's day `day` (0 = Monday).

    Parameters
    ----------
    day : int
        Days after MONDAY.
    hour, minute : int
        The time of day.

    Returns
    -------
    datetime
        The naive local time.
    """
    return datetime.combine(MONDAY + timedelta(days=day), datetime.min.time()) + timedelta(
        hours=hour, minutes=minute
    )


def build_event(
    event_id: str, start: datetime, end: datetime, subject: str = "", all_day: bool = False
) -> EventSummary:
    """Build an event for a test.

    Parameters
    ----------
    event_id : str
        Its id.
    start, end : datetime
        When.
    subject : str
        Its subject (the id if empty).
    all_day : bool
        An all-day event.

    Returns
    -------
    EventSummary
        The event.
    """
    return EventSummary(event_id, "c", subject or event_id, start, end, "", "", all_day)


# -- layout -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "start, end, expected",
    [
        (at(0, 9), at(0, 10), (18, 20, False, False)),
        (at(0, 9, 15), at(0, 9, 45), (18, 20, False, False)),  # rounded out to whole slots
        (at(0, 9), at(0, 9, 5), (18, 19, False, False)),  # shorter than a slot: still a row
        (at(0, 9), at(0, 9), (18, 19, False, False)),  # no length
        (at(0, 0), at(0, 23, 59), (0, 48, False, False)),
        (at(0, 23), at(1, 1), (46, 48, False, True)),  # crosses midnight: to the end of the day
        (at(-1, 23), at(0, 1), (0, 2, True, False)),  # and from the start of the next
        (at(1, 9), at(1, 10), None),  # another day
        (at(-1, 9), at(0, 0), None),  # ends at midnight: not on the next day
    ],
)
def test_map_event_to_rows(start: datetime, end: datetime, expected: tuple | None) -> None:
    assert map_event_to_rows(build_event("x", start, end), MONDAY) == expected


def test_overlapping_spans_share_the_width() -> None:
    # a and b overlap, c overlaps b only (still the same group), d is alone
    spans = [(18, 22), (20, 24), (22, 26), (30, 32)]
    assert assign_lanes(spans) == [(0, 2), (1, 2), (0, 2), (0, 1)]


def test_back_to_back_spans_dont_overlap() -> None:
    assert assign_lanes([(18, 20), (20, 22)]) == [(0, 1), (0, 1)]


def test_three_at_once_get_three_lanes_given_order_breaks_ties() -> None:
    assert assign_lanes([(30, 32), (30, 31), (30, 34)]) == [(0, 3), (1, 3), (2, 3)]


def test_layout_day_puts_the_earlier_start_left_and_skips_all_day() -> None:
    events = [
        build_event("deploy", at(0, 15, 15), at(0, 17)),
        build_event("retro", at(0, 15), at(0, 16)),
        build_event("holiday", at(0, 0), at(1, 0), all_day=True),
        build_event("other-day", at(1, 9), at(1, 10)),
    ]
    blocks = layout_day(events, MONDAY)
    assert [(b.event.id, b.first_row, b.end_row, b.lane, b.lanes) for b in blocks] == [
        ("retro", 30, 32, 0, 2),
        ("deploy", 30, 34, 1, 2),
    ]


def test_all_day_events_are_on_each_day_they_cover() -> None:
    conference = build_event("conf", at(1, 0), at(3, 0), all_day=True)  # Tuesday and Wednesday
    assert list_all_day_events([conference], MONDAY) == []
    assert list_all_day_events([conference], MONDAY + timedelta(days=1)) == [conference]
    assert list_all_day_events([conference], MONDAY + timedelta(days=2)) == [conference]
    assert list_all_day_events([conference], MONDAY + timedelta(days=3)) == []


def test_order_day_events_all_day_first_then_by_time() -> None:
    events = [
        build_event("late", at(0, 16), at(0, 17)),
        build_event("early", at(0, 8), at(0, 9)),
        build_event("holiday", at(0, 0), at(1, 0), all_day=True),
    ]
    assert [e.id for e in order_day_events(events, MONDAY)] == ["holiday", "early", "late"]


def test_default_view_is_the_working_day() -> None:
    assert choose_default_top_row(20) == 16  # 08:00-18:00
    assert choose_default_top_row(10) == 16  # small: from 08:00
    assert choose_default_top_row(40) == 8  # big: never past midnight at the bottom
    assert choose_default_top_row(60) == 0


def test_scrolling_to_show_an_event() -> None:
    assert scroll_to_show_rows(16, 20, 18, 20) == 16  # in view: stays
    assert scroll_to_show_rows(16, 20, 44, 46) == 26  # late: its end at the bottom
    assert scroll_to_show_rows(16, 20, 12, 14) == 12  # early: its start at the top
    assert scroll_to_show_rows(16, 4, 20, 30) == 20  # longer than the view: its start
    assert scroll_to_show_rows(16, 20, 46, 50) == 28  # never past the end of the day


def test_hidden_counts() -> None:
    blocks = [
        EventBlock(build_event(str(i), at(0, 0), at(0, 1)), first, end)
        for i, (first, end) in enumerate([(2, 4), (15, 17), (18, 20), (36, 38), (40, 42)])
    ]
    assert count_hidden_blocks(blocks, 16, 20) == (1, 2)  # 15-17 still shows in part


def test_split_width_and_visible_days() -> None:
    assert split_width(10, 3) == [(0, 4), (4, 3), (7, 3)]
    assert split_width(5, 0) == [(0, 5)]
    assert choose_visible_days(5, 2, 154) == range(0, 5)
    assert choose_visible_days(5, 4, 40, 13) == range(2, 5)  # three fit, the cursor's at the end
    assert choose_visible_days(5, 0, 5, 13) == range(0, 1)


def test_labels_and_text_fit() -> None:
    assert build_day_label(MONDAY, 20) == "Mon 28 Sep"
    assert build_day_label(MONDAY, 7) == "Mon 28"
    assert build_day_label(MONDAY, 3) == "28"
    assert fit_text("Standup", 10) == "Standup   "
    assert fit_text("Planning meeting", 8) == "Plannin…"
    assert fit_text("x", 0) == ""


def test_text_with_wide_characters_fits_in_cells() -> None:
    # Chinese characters are two cells each: counted by cells, the line can't overflow.
    assert fit_text("转发：Regular meeting", 10) == "转发：Reg…"
    assert cell_len(fit_text("转发：Regular meeting", 10)) == 10
    assert cell_len(fit_text("会议", 7)) == 7
    assert cell_len(fit_text("转发转发", 6)) == 6  # cut between halves: padded, not overflowing


def test_line_keeps_its_width_with_wide_characters() -> None:
    line = _Line(12)
    line.put_text(0, "会议 notes", "")
    assert cell_len(line.build_text().plain) == 12
    line.put_text(1, "x", "")  # over the second half of 会: it's blanked, not left to spill
    assert line.build_text().plain.startswith(" x议")
    assert cell_len(line.build_text().plain) == 12


# -- config -----------------------------------------------------------------------


def test_calendar_view_is_saved_in_the_profile(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('[accounts.work]\nemail = "me@corp.example"\n')
    doc = config_file.load(path)
    assert config_file.read_calendar_view(doc, "work") == "agenda"
    config_file.save_calendar_view(path, "work", "week")
    assert config_file.read_calendar_view(config_file.load(path), "work") == "week"
    config_file.save_calendar_view(path, "work", "agenda")
    assert "calendar_view" not in path.read_text()


def test_unknown_calendar_view_is_rejected(tmp_path: Path) -> None:
    doc = tomlkit.parse('[accounts.work]\ncalendar_view = "month"\n')
    with pytest.raises(config_file.ConfigFileError):
        config_file.read_calendar_view(doc, "work")


# -- in the app -------------------------------------------------------------------


class WeekCalendar(DemoCalendarClient):
    """A pinned week: Monday standup + lunch + a late call, Tuesday a
    holiday, Wednesday a review."""

    def __init__(self) -> None:
        super().__init__()
        self._events = [
            build_event("m1", at(0, 9), at(0, 10), "Standup"),
            build_event("m2", at(0, 12), at(0, 13), "Lunch"),
            build_event("m3", at(0, 22), at(0, 23), "Late call"),
            build_event("t1", at(1, 0), at(2, 0), "Holiday", all_day=True),
            build_event("w1", at(2, 9), at(2, 10), "Review"),
        ]
        self.ranges: list[tuple[datetime, datetime]] = []

    def list_events(self, start: datetime, end: datetime) -> list[EventSummary]:
        self.ranges.append((start, end))
        return super().list_events(start, end)


def make_app(tmp_path: Path, args: list[str] | None = None) -> tuple[EwstuiApp, WeekCalendar]:
    """Build the demo app on the pinned week.

    Parameters
    ----------
    tmp_path : Path
        For the priority file.
    args : list of str or None
        Extra command-line arguments.

    Returns
    -------
    tuple of (EwstuiApp, WeekCalendar)
        The app and its calendar.
    """
    cfg = config_from_args(["--demo", "--priority-file", str(tmp_path / "todo.txt"), *(args or [])])
    calendar = WeekCalendar()
    app = EwstuiApp(DemoMailClient(calendar=calendar), calendar, cfg)
    app.calendar_range_start = datetime.combine(MONDAY, datetime.min.time())
    return app, calendar


async def show_week_grid(app: EwstuiApp, pilot: object) -> WeekGrid:
    """Go to the calendar and switch it to the week grid.

    Parameters
    ----------
    app : EwstuiApp
        The app.
    pilot : object
        Its test pilot.

    Returns
    -------
    WeekGrid
        The grid.
    """
    await pilot.press("3")
    await pilot.pause()
    await pilot.press("v")
    await pilot.pause()
    return app.query_one("#calendar-week", WeekGrid)


async def test_v_switches_between_agenda_and_week_grid(tmp_path: Path) -> None:
    app, _ = make_app(tmp_path)
    async with app.run_test(size=(120, 30)) as pilot:
        grid = await show_week_grid(app, pilot)
        agenda = app.query_one("#calendar", CalendarView)
        assert grid.display and not agenda.display and app.focused is grid
        assert app.config.calendar_view == "week"
        text = grid.render().plain
        assert (
            "Mon 28 Sep" in text
            and "Fri 02 Oct" in text
            and "09:00 Standup" in text
            and "Holiday" in text
        )
        await pilot.press("1", "3")  # the choice stays when coming back to the tab
        await pilot.pause()
        assert grid.display and not agenda.display
        await pilot.press("v")
        await pilot.pause()
        assert agenda.display and not grid.display and app.focused is agenda
        assert app.config.calendar_view == "agenda"


async def test_the_choice_is_remembered_in_the_profile(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('default_account = "work"\n[accounts.work]\nemail = "me@corp.example"\n')
    app, _ = make_app(tmp_path, ["--config", str(path)])
    async with app.run_test(size=(120, 30)) as pilot:
        await show_week_grid(app, pilot)
    assert config_file.read_calendar_view(config_file.load(path), "work") == "week"
    app, _ = make_app(tmp_path, ["--config", str(path)])
    assert app.config.calendar_view == "week"
    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.press("3")
        await pilot.pause()
        assert app.focused is app.query_one("#calendar-week", WeekGrid)


async def test_h_l_move_between_days_and_j_k_between_events(tmp_path: Path) -> None:
    app, _ = make_app(tmp_path)
    async with app.run_test(size=(120, 30)) as pilot:
        grid = await show_week_grid(app, pilot)
        visited = []
        for key in ["j", "j", "j", "k", "k", "l", "l", "h", "h", "G", "g"]:
            await pilot.press(key)
            await pilot.pause()
            visited.append((grid.days[grid.cursor_day].weekday(), grid.cursor_event_id))
        assert visited == [
            (0, "m2"),
            (0, "m3"),
            (0, "m3"),
            (0, "m2"),
            (0, "m1"),
            (1, "t1"),  # a day with only an all-day event
            (2, "w1"),
            (1, "t1"),
            (0, "m1"),  # from an all-day event: the first one in the hours shown
            (0, "m3"),
            (0, "m1"),
        ]


async def test_an_event_outside_the_hours_shown_scrolls_into_view(tmp_path: Path) -> None:
    app, _ = make_app(tmp_path)
    async with app.run_test(size=(120, 30)) as pilot:
        grid = await show_week_grid(app, pilot)
        assert grid.top_row == 16 and "Late call" not in grid.render().plain
        assert "↓1" in grid.render().plain  # Monday has one more, later
        await pilot.press("G")
        await pilot.pause()
        assert grid.cursor_event_id == "m3" and "22:00 Late call" in grid.render().plain
        await pilot.press("ctrl+u", "ctrl+u", "ctrl+u")
        await pilot.pause()
        assert grid.top_row < 16


async def test_enter_and_o_open_the_event_popup(tmp_path: Path) -> None:
    app, _ = make_app(tmp_path)
    async with app.run_test(size=(120, 30)) as pilot:
        await show_week_grid(app, pilot)
        for key in ("enter", "o"):
            await pilot.press(key)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, EventDetailScreen)
            assert app.screen.event.id == "m1"
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, EventDetailScreen)


async def test_brackets_load_another_week_and_d_deletes(tmp_path: Path) -> None:
    app, calendar = make_app(tmp_path)
    async with app.run_test(size=(120, 30)) as pilot:
        grid = await show_week_grid(app, pilot)
        await pilot.press("]")
        await pilot.pause()
        assert calendar.ranges[-1][0].date() == MONDAY + timedelta(weeks=1)
        assert grid.days[0] == MONDAY + timedelta(weeks=1) and grid.cursor_event_id is None
        await pilot.press("[")
        await pilot.pause()
        assert grid.days[0] == MONDAY and grid.cursor_event_id == "m1"
        await pilot.press("d")
        await pilot.pause()
        assert "m1" not in {e.id for e in grid.events} and grid.cursor_event_id == "m2"


async def test_switching_keeps_the_event_under_the_cursor(tmp_path: Path) -> None:
    app, _ = make_app(tmp_path)
    async with app.run_test(size=(120, 30)) as pilot:
        grid = await show_week_grid(app, pilot)
        await pilot.press("l", "l")
        await pilot.pause()
        await pilot.press("v")
        await pilot.pause()
        assert app.query_one("#calendar", CalendarView).find_cursor_event_id() == "w1"
        await pilot.press("k", "k")  # the agenda: back over Tuesday's holiday... onto Monday
        await pilot.pause()
        event_id = app.query_one("#calendar", CalendarView).find_cursor_event_id()
        await pilot.press("v")
        await pilot.pause()
        assert grid.cursor_event_id == event_id


@pytest.mark.parametrize("size", [(160, 42), (120, 30), (60, 20), (40, 14)])
async def test_draws_at_any_size(tmp_path: Path, size: tuple[int, int]) -> None:
    app, _ = make_app(tmp_path)
    async with app.run_test(size=size) as pilot:
        grid = await show_week_grid(app, pilot)
        lines = grid.render().plain.split("\n")
        assert len(lines) == grid.size.height
        assert all(cell_len(line) == grid.size.width for line in lines)
        assert "Mon" in lines[0]  # the cursor day is always shown


async def test_wide_characters_dont_push_the_grid_down(tmp_path: Path) -> None:
    app, calendar = make_app(tmp_path)
    calendar._events.append(
        build_event("c1", at(4, 14), at(4, 15), "转发：Regular meeting for the NiB development")
    )
    calendar._events.append(build_event("c2", at(4, 15), at(4, 16), "Microsoft Teams 会议"))
    async with app.run_test(size=(160, 42)) as pilot:
        grid = await show_week_grid(app, pilot)
        lines = grid.render().plain.split("\n")
        assert all(cell_len(line) == grid.size.width for line in lines)
        assert any("转发" in line for line in lines)


async def test_a_terminal_taller_than_the_day_shows_no_hours_past_midnight(tmp_path: Path) -> None:
    app, _ = make_app(tmp_path)
    async with app.run_test(size=(120, 70)) as pilot:  # 48 half-hour rows fit, with room to spare
        grid = await show_week_grid(app, pilot)
        text = grid.render().plain
        assert "23:00" in text and "24:00" not in text and "25:00" not in text
        assert all(cell_len(line) == grid.size.width for line in text.split("\n"))
