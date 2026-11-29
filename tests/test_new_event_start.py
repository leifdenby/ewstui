"""n in the calendar: the new event starts after the selected one, on its day."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from test_week_grid import MONDAY, at, build_event, make_app, show_week_grid

from ewstui.screens import NewEventScreen, choose_new_event_start
from ewstui.widgets.calendar_view import CalendarView

NOW = datetime(2026, 11, 30, 10, 40)  # a Monday


@pytest.mark.parametrize(
    "day, after, expected",
    [
        # after the selected event, whatever the time now
        (None, build_event("x", at(0, 9), at(0, 10)), at(0, 10)),
        (
            None,
            build_event("x", datetime(2026, 12, 2, 14), datetime(2026, 12, 2, 15, 30)),
            datetime(2026, 12, 2, 15, 30),
        ),
        # an all-day event: its day, from 09:00
        (None, build_event("x", at(1, 0), at(2, 0), all_day=True), at(1, 9)),
        # a day with nothing on: 09:00
        (date(2026, 12, 3), None, datetime(2026, 12, 3, 9)),
        (MONDAY, None, at(0, 9)),  # also a past day
        # today, after 09:00: the next half hour
        (NOW.date(), None, datetime(2026, 11, 30, 11, 0)),
        (None, None, datetime(2026, 11, 30, 11, 0)),
    ],
)
def test_choose_new_event_start(day: date | None, after: object, expected: datetime) -> None:
    assert choose_new_event_start(NOW, day=day, after=after) == expected


def test_next_half_hour_rounds_up() -> None:
    assert choose_new_event_start(datetime(2026, 11, 30, 10, 5)) == datetime(2026, 11, 30, 10, 30)
    assert choose_new_event_start(datetime(2026, 11, 30, 7, 5)) == datetime(2026, 11, 30, 9)


def test_an_event_from_the_server_is_in_local_time() -> None:
    end = datetime(2026, 12, 2, 14, tzinfo=timezone.utc)
    event = build_event("x", end.replace(hour=13), end)
    assert choose_new_event_start(NOW, after=event) == end.astimezone().replace(tzinfo=None)


def read_form_start(app: object) -> str:
    """Read the start the new-event form was filled in with.

    Parameters
    ----------
    app : EwstuiApp
        The app, showing the form.

    Returns
    -------
    str
        The start field's text.
    """
    assert isinstance(app.screen, NewEventScreen)
    return app.screen.query_one("#event-start").value


async def test_n_in_the_agenda_starts_after_the_event(tmp_path: Path) -> None:
    app, _ = make_app(tmp_path)
    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.press("3")
        await pilot.pause()
        agenda = app.query_one("#calendar", CalendarView)
        agenda.move_to_event("m2")  # Monday's lunch, 12-13
        await pilot.pause()
        await pilot.press("n")
        await pilot.pause()
        assert read_form_start(app) == "2026-09-28 13:00"


async def test_n_in_the_agenda_on_a_day_with_nothing_on(tmp_path: Path) -> None:
    app, _ = make_app(tmp_path)
    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.press("3")
        await pilot.pause()
        agenda = app.query_one("#calendar", CalendarView)
        thursday = next(
            i
            for i in range(agenda.row_count)
            if agenda.coordinate_to_cell_key((i, 0)).row_key.value == "empty:2026-10-01"
        )
        agenda.move_cursor(row=thursday)
        await pilot.pause()
        await pilot.press("n")
        await pilot.pause()
        assert read_form_start(app) == "2026-10-01 09:00"


async def test_n_in_the_week_grid(tmp_path: Path) -> None:
    app, _ = make_app(tmp_path)
    async with app.run_test(size=(120, 30)) as pilot:
        await show_week_grid(app, pilot)
        await pilot.press("j", "n")  # Monday's lunch
        await pilot.pause()
        assert read_form_start(app) == "2026-09-28 13:00"
        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("l", "l", "l", "n")  # Thursday: nothing on
        await pilot.pause()
        assert read_form_start(app) == "2026-10-01 09:00"
