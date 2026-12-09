"""
The calendar as a week grid, like Outlook's or Google Calendar's week view:
a column per day of the loaded range (Monday-Friday), the times of day as
rows (half an hour each, labelled on the hour), events as blocks spanning
their rows, overlapping ones side by side. All-day events sit in a strip
above the grid; a red line marks the time now in today's column.

It shows the working day (08:00-18:00) and scrolls (Ctrl+u / Ctrl+d, the
mouse wheel, or by moving to an event outside it) to the rest of the day.
The layout itself (rows, lanes, which part of the day is shown) is in
week_layout.py. It only draws the events the app already loaded for the
agenda (load_calendar_range): no network calls here.
"""

from __future__ import annotations

from datetime import date, datetime

from rich.cells import get_character_cell_size
from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.widget import Widget

from ..ews_client import EventSummary
from ..week_layout import (
    SLOT_MINUTES,
    WORK_END_HOUR,
    WORK_START_HOUR,
    EventBlock,
    build_day_label,
    choose_default_top_row,
    choose_visible_days,
    clamp_top_row,
    count_hidden_blocks,
    count_slots_per_day,
    find_row_of_time,
    fit_text,
    layout_day,
    list_all_day_events,
    order_day_events,
    scroll_to_show_rows,
    split_width,
)
from .calendar_view import CalendarView

TIME_COLUMN = 6  # "08:00 "
MAX_ALL_DAY_ROWS = 3  # more than this in a day: the last row says "+N more"
MIN_DAY_WIDTH = 13  # narrower than this (separator included), fewer days are shown


class _Line:
    """One screen line being drawn: a character and a style per column."""

    def __init__(self, width: int, style: str = "") -> None:
        """Start a blank line.

        Parameters
        ----------
        width : int
            Columns.
        style : str
            The style of the blank columns.
        """
        self.chars = [" "] * width
        self.styles = [style] * width

    def put_text(self, x: int, text: str, style: str) -> None:
        """Write `text` from column `x` (what falls outside is dropped).

        Columns are terminal cells: a wide character (Chinese, most emoji)
        takes two, its second cell holding "" so the line keeps its width.
        A wide character cut in half by the write is blanked instead of
        left to spill into the next column.

        Parameters
        ----------
        x : int
            First column.
        text : str
            The characters.
        style : str
            Their Rich style.
        """
        col = x
        for char in text:
            size = get_character_cell_size(char)
            if size == 0:  # a combining mark: belongs with the character before it
                if 0 < col <= len(self.chars) and self.chars[col - 1]:
                    self.chars[col - 1] += char
                continue
            if 0 <= col and col + size <= len(self.chars):
                self._clear_cells(col, size)
                self.chars[col] = char
                self.styles[col] = style
                for k in range(1, size):
                    self.chars[col + k] = ""
                    self.styles[col + k] = style
            col += size

    def _clear_cells(self, col: int, size: int) -> None:
        """Blank any wide character that overlaps cells [col, col + size)
        only partly, before they're written over.

        Parameters
        ----------
        col : int
            First cell to be written.
        size : int
            How many cells.
        """
        if self.chars[col] == "" and col > 0:  # writing over the second half of a wide character
            self.chars[col - 1] = " "
        end = col + size
        if end < len(self.chars) and self.chars[end] == "":  # its first half is about to go
            self.chars[end] = " "

    def build_text(self) -> Text:
        """Turn the line into Rich text, a span per run of one style.

        Returns
        -------
        Text
            The line.
        """
        text = Text(no_wrap=True, overflow="crop")
        start = 0
        for i in range(1, len(self.chars) + 1):
            if i == len(self.chars) or self.styles[i] != self.styles[start]:
                text.append("".join(self.chars[start:i]), self.styles[start] or None)
                start = i
        return text


class WeekGrid(Widget, can_focus=True):
    """The loaded days as columns, the time of day as rows. h/l a day, j/k
    the day's events in time order (all-day ones first), Enter / o the
    event in full; n f d T [ ] as in the agenda; v back to the agenda."""

    BINDINGS = [
        Binding("h,left", "move_day(-1)", "Previous day", show=False),
        Binding("l,right", "move_day(1)", "Next day", show=False),
        Binding("j,down", "move_event(1)", "Next event", show=False),
        Binding("k,up", "move_event(-1)", "Previous event", show=False),
        Binding("g", "jump_event(0)", "First event", show=False),
        Binding("G", "jump_event(-1)", "Last event", show=False),
        Binding("ctrl+d", "scroll_day(1)", "Later in the day", show=False),
        Binding("ctrl+u", "scroll_day(-1)", "Earlier in the day", show=False),
        Binding("enter,o", "open_event", "Open", show=False),
        Binding("n", "new_event", "New event"),
        Binding("f", "find_room", "Find room"),
        Binding("d", "delete_event", "Delete"),
        Binding("T", "open_in_teams", "Open in Teams"),
        Binding("[", "shift_range(-1)", "Earlier", show=False),
        Binding("]", "shift_range(1)", "Later", show=False),
        Binding("t", "today", "Today", show=False),
        Binding("D", "go_to_date", "Go to date", show=False),
        Binding("v", "toggle_view", "Agenda", show=False),
    ]

    DEFAULT_CSS = """
    WeekGrid {
        width: 1fr;
        height: 1fr;
        background: $background;
    }
    """

    def __init__(self, **kwargs: object) -> None:
        """Start empty; set_events fills it in.

        Parameters
        ----------
        **kwargs : object
            Passed on to Widget (id, classes, ...).
        """
        super().__init__(**kwargs)
        self.days: list[date] = []
        self.events: list[EventSummary] = []
        self.cursor_day = 0  # index into self.days
        self.cursor_event_id: str | None = None
        self.top_row: int | None = (
            None  # first slot shown; None: the working day, once the size is known
        )
        self._blocks: dict[date, list[EventBlock]] = {}
        self._hits: list[
            tuple[int, int, int, int, str]
        ] = []  # (y, x0, x1, day index, event id) for clicks
        self._body_rows = 20  # rows of the time grid, as last drawn

    # -- data ---------------------------------------------------------------------

    def set_events(self, events_: list[EventSummary], days: list[date]) -> None:
        """Show `events_` on `days` (the range the app loaded).

        The cursor stays on its event if that's still there; on a new range
        it goes to today (or the first day) and the next event from now.

        Parameters
        ----------
        events_ : list of EventSummary
            The loaded events.
        days : list of date
            The days to show, one column each.
        """
        same_days = days == self.days
        cursor_date = self.days[self.cursor_day] if self.days and same_days else None
        self.days = list(days)
        self.events = list(events_)
        self._blocks = {day: layout_day(self.events, day) for day in self.days}
        if cursor_date is None:
            today = date.today()
            self.cursor_day = self.days.index(today) if today in self.days else 0
            self.cursor_event_id = None
            self._select_event_near_row(
                find_row_of_time(datetime.now()) if today in self.days else None
            )
        elif self.cursor_event_id not in {e.id for e in self._list_cursor_day_events()}:
            self.cursor_event_id = None
            self._select_event_near_row(None)
        self._scroll_to_cursor()
        self.refresh()

    def find_cursor_event(self) -> EventSummary | None:
        """Find the event under the cursor.

        Returns
        -------
        EventSummary or None
            The event, or None on a day with nothing on.
        """
        return next((e for e in self.events if e.id == self.cursor_event_id), None)

    def move_to_event(self, event_id: str) -> None:
        """Put the cursor on an event (on the first shown day it's on).

        Parameters
        ----------
        event_id : str
            The event's id; nothing changes if it isn't shown.
        """
        for index, day in enumerate(self.days):
            if any(e.id == event_id for e in order_day_events(self.events, day)):
                self.cursor_day, self.cursor_event_id = index, event_id
                self._scroll_to_cursor()
                self.refresh()
                return

    def _list_cursor_day_events(self) -> list[EventSummary]:
        """List the cursor day's events in j/k order.

        Returns
        -------
        list of EventSummary
            All-day ones first, then by start time.
        """
        if not self.days:
            return []
        return order_day_events(self.events, self.days[self.cursor_day])

    def _find_cursor_block(self) -> EventBlock | None:
        """Find the cursor event's block in the cursor day's column.

        Returns
        -------
        EventBlock or None
            The block, or None for an all-day event or no event.
        """
        if not self.days:
            return None
        blocks = self._blocks.get(self.days[self.cursor_day], [])
        return next((b for b in blocks if b.event.id == self.cursor_event_id), None)

    def _select_event_near_row(self, row: int | None) -> None:
        """Put the cursor on the cursor day's event nearest `row`.

        Parameters
        ----------
        row : int or None
            A row (time slot); None picks the first timed event at or after
            the rows shown, else the day's first event.
        """
        day_events = self._list_cursor_day_events()
        if not day_events:
            self.cursor_event_id = None
            return
        blocks = self._blocks.get(self.days[self.cursor_day], [])
        if row is None:
            row = self.top_row if self.top_row is not None else WORK_START_HOUR * 60 // SLOT_MINUTES
            later = [b for b in blocks if b.end_row > row]
            self.cursor_event_id = (
                (later[0] if later else blocks[-1]).event.id if blocks else day_events[0].id
            )
            return
        if not blocks:
            self.cursor_event_id = day_events[0].id
            return
        nearest = min(
            blocks,
            key=lambda b: (0 if b.first_row <= row < b.end_row else 1, abs(b.first_row - row)),
        )
        self.cursor_event_id = nearest.event.id

    def _scroll_to_cursor(self) -> None:
        """Scroll the time grid so the cursor event shows (if it's timed)."""
        if self.top_row is None:
            return
        block = self._find_cursor_block()
        if block is not None:
            self.top_row = scroll_to_show_rows(
                self.top_row, self._body_rows, block.first_row, block.end_row
            )

    # -- actions ------------------------------------------------------------------

    def action_move_day(self, step: int) -> None:
        """h / l: the previous / next day, onto its event nearest in time.

        Parameters
        ----------
        step : int
            -1 or 1.
        """
        if not self.days:
            return
        block = self._find_cursor_block()
        row = block.first_row if block is not None else None
        self.cursor_day = max(0, min(len(self.days) - 1, self.cursor_day + step))
        self._select_event_near_row(row)
        self._scroll_to_cursor()
        self.refresh()

    def action_move_event(self, step: int) -> None:
        """j / k: the day's next / previous event (all-day ones first).

        Parameters
        ----------
        step : int
            1 or -1.
        """
        day_events = self._list_cursor_day_events()
        if not day_events:
            return
        ids = [e.id for e in day_events]
        if self.cursor_event_id not in ids:
            self.cursor_event_id = ids[0]
        else:
            self.cursor_event_id = ids[
                max(0, min(len(ids) - 1, ids.index(self.cursor_event_id) + step))
            ]
        self._scroll_to_cursor()
        self.refresh()

    def action_jump_event(self, index: int) -> None:
        """g / G: the day's first / last event.

        Parameters
        ----------
        index : int
            0 for the first, -1 for the last.
        """
        day_events = self._list_cursor_day_events()
        if day_events:
            self.cursor_event_id = day_events[index].id
            self._scroll_to_cursor()
            self.refresh()

    def action_scroll_day(self, direction: int) -> None:
        """Ctrl+d / Ctrl+u: half a screen later / earlier in the day.

        Parameters
        ----------
        direction : int
            1 or -1.
        """
        self._scroll_rows(direction * max(1, self._body_rows // 2))

    def _scroll_rows(self, rows: int) -> None:
        """Scroll the time grid by `rows` (positive: later).

        Parameters
        ----------
        rows : int
            Rows to scroll.
        """
        top = self.top_row if self.top_row is not None else choose_default_top_row(self._body_rows)
        self.top_row = clamp_top_row(top + rows, self._body_rows)
        self.refresh()

    def action_open_event(self) -> None:
        """Enter / o: the event in full (the app opens its popup)."""
        event = self.find_cursor_event()
        if event is not None:
            self.post_message(CalendarView.EventOpened(event))

    def action_new_event(self) -> None:
        """n: a new event, after the one under the cursor (or on its day)."""
        day = self.days[self.cursor_day] if self.days else None
        self.post_message(CalendarView.NewEventRequested(day=day, after=self.find_cursor_event()))

    def action_find_room(self) -> None:
        """f: find a free meeting room."""
        self.post_message(CalendarView.FindRoomRequested())

    def action_delete_event(self) -> None:
        """d: delete the event under the cursor."""
        if self.cursor_event_id:
            self.post_message(CalendarView.DeleteEventRequested(self.cursor_event_id))

    def action_open_in_teams(self) -> None:
        """T: join the event's Teams meeting, or make one of it."""
        if self.cursor_event_id:
            self.post_message(CalendarView.TeamsRequested(self.cursor_event_id))

    def action_shift_range(self, direction: int) -> None:
        """[ / ]: the previous / next week.

        Parameters
        ----------
        direction : int
            -1 or 1.
        """
        self.post_message(CalendarView.RangeShiftRequested(direction))

    def action_today(self) -> None:
        """t: back to this week."""
        self.post_message(CalendarView.DateJumpRequested(date.today()))

    def action_go_to_date(self) -> None:
        """D: go to a date (popup)."""
        self.post_message(CalendarView.GoToDateRequested())

    def show_day(self, day: date) -> None:
        """Put the cursor on `day` (if shown), on its first event.

        Parameters
        ----------
        day : date
            The day.
        """
        if day not in self.days:
            return
        self.cursor_day = self.days.index(day)
        self.cursor_event_id = None
        self._select_event_near_row(None)
        self._scroll_to_cursor()
        self.refresh()

    def action_toggle_view(self) -> None:
        """v: back to the agenda list."""
        self.post_message(CalendarView.ViewToggleRequested())

    # -- mouse --------------------------------------------------------------------

    def on_click(self, event: events.Click) -> None:
        """A click on an event puts the cursor on it (a double click opens it).

        Parameters
        ----------
        event : events.Click
            The click, in the widget's coordinates.
        """
        for y, x0, x1, day_index, event_id in self._hits:
            if y == event.y and x0 <= event.x < x1:
                self.cursor_day, self.cursor_event_id = day_index, event_id
                self.refresh()
                if event.chain >= 2:
                    self.action_open_event()
                return

    def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        """The wheel scrolls the time of day.

        Parameters
        ----------
        event : events.MouseScrollDown
            The wheel event.
        """
        event.stop()
        self._scroll_rows(2)

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        """The wheel scrolls the time of day.

        Parameters
        ----------
        event : events.MouseScrollUp
            The wheel event.
        """
        event.stop()
        self._scroll_rows(-2)

    def on_focus(self) -> None:
        """The cursor shows brighter with focus."""
        self.refresh()

    def on_blur(self) -> None:
        """The cursor dims without focus."""
        self.refresh()

    # -- drawing ------------------------------------------------------------------

    def _read_colors(self) -> dict[str, str]:
        """Read the theme's colours, with fallbacks.

        Returns
        -------
        dict of str to str
            Colour per role.
        """
        c = self.app.theme_variables
        return {
            "fg": c.get("foreground", "white"),
            "bg": c.get("background", "black"),
            "panel": c.get("panel", "grey11"),
            "dim": c.get("tux-dim", "grey50"),
            "border": c.get("border", "grey23"),
            "accent": c.get("accent", "blue"),
            "key": c.get("tux-key", "yellow"),
            "error": c.get("error", "red"),
            "warning": c.get("warning", "yellow"),
            "block": c.get("block-hover-background", "grey19"),
            "cursor": c.get("block-cursor-background", "grey30"),
            "mode_fg": c.get("tux-mode-fg", "black"),
        }

    def render(self) -> Text:
        """Draw the header, the all-day strip and the visible hours.

        Returns
        -------
        Text
            The whole widget, a line per row.
        """
        width, height = self.size.width, self.size.height
        self._hits = []
        if not self.days or width <= TIME_COLUMN + 2 or height < 4:
            return Text("")
        c = self._read_colors()
        today, now = date.today(), datetime.now()
        shown = choose_visible_days(
            len(self.days), self.cursor_day, width - TIME_COLUMN, MIN_DAY_WIDTH
        )
        columns = [
            (TIME_COLUMN + x + 1, w - 1, index)
            for (x, w), index in zip(
                split_width(width - TIME_COLUMN, len(shown)), shown, strict=True
            )
        ]  # (first column after the separator, width, day index)
        all_day = {index: list_all_day_events(self.events, self.days[index]) for index in shown}
        strip_rows = min(MAX_ALL_DAY_ROWS, max((len(v) for v in all_day.values()), default=0))
        self._body_rows = max(1, height - 2 - strip_rows)
        if self.top_row is None:
            self.top_row = choose_default_top_row(self._body_rows)
            self._scroll_to_cursor()
        self.top_row = clamp_top_row(self.top_row, self._body_rows)
        lines = [self._draw_header(width, columns, c, today)]
        for row in range(strip_rows):
            lines.append(
                self._draw_all_day_row(
                    len(lines), row, strip_rows, width, columns, all_day, c, today
                )
            )
        lines.append(self._draw_separator(width, columns, c))
        day_rows = count_slots_per_day()
        for row in range(self.top_row, self.top_row + self._body_rows):
            # A terminal taller than the whole day: the rest stays blank (no 24:00, 25:00, ...).
            lines.append(
                self._draw_time_row(len(lines), row, width, columns, c, today, now)
                if row < day_rows
                else _Line(width)
            )
        return Text("\n").join(line.build_text() for line in lines)

    def _draw_header(
        self, width: int, columns: list[tuple[int, int, int]], c: dict[str, str], today: date
    ) -> _Line:
        """Draw the day headers: weekday and date, today highlighted, past
        days dim, ↑/↓ counts of events scrolled out of view.

        Parameters
        ----------
        width : int
            The widget's width.
        columns : list of (int, int, int)
            (x, width, day index) of each day column shown.
        c : dict of str to str
            Theme colours.
        today : date
            Today.

        Returns
        -------
        _Line
            The header line.
        """
        line = _Line(width)
        first, last = self.days[0], self.days[-1]
        week = (
            f"w{first.isocalendar()[1]:02d}"
            if first.isocalendar()[1] == last.isocalendar()[1]
            else ""
        )
        line.put_text(0, week, c["dim"])
        for x, w, index in columns:
            day = self.days[index]
            line.put_text(x - 1, "│", c["border"])
            above, below = count_hidden_blocks(
                self._blocks.get(day, []), self.top_row or 0, self._body_rows
            )
            marks = " ".join(
                m for m in (f"↑{above}" if above else "", f"↓{below}" if below else "") if m
            )
            label = build_day_label(day, w - 1)
            if day == today:
                style = f"bold {c['mode_fg']} on {c['accent']}"
            elif day < today:
                style = c["dim"]
            else:
                style = "bold"
            line.put_text(x, " " * w, style)
            line.put_text(
                x + 1,
                label,
                f"{style} underline" if index == self.cursor_day and self.has_focus else style,
            )
            if marks and len(label) + len(marks) + 3 <= w:
                line.put_text(x + w - len(marks) - 1, marks, style)
        return line

    def _draw_all_day_row(
        self,
        y: int,
        row: int,
        strip_rows: int,
        width: int,
        columns: list[tuple[int, int, int]],
        all_day: dict[int, list[EventSummary]],
        c: dict[str, str],
        today: date,
    ) -> _Line:
        """Draw one row of the all-day strip.

        Parameters
        ----------
        y : int
            The line's position in the widget (for clicks).
        row : int
            Which row of the strip.
        strip_rows : int
            How many rows the strip has.
        width : int
            The widget's width.
        columns : list of (int, int, int)
            (x, width, day index) of each day column shown.
        all_day : dict of int to list of EventSummary
            The all-day events per day index.
        c : dict of str to str
            Theme colours.
        today : date
            Today.

        Returns
        -------
        _Line
            The line.
        """
        line = _Line(width)
        if row == 0:
            line.put_text(0, "all", c["dim"])
        for x, w, index in columns:
            line.put_text(x - 1, "│", c["border"])
            day_events = all_day[index]
            if row >= len(day_events):
                continue
            if row == strip_rows - 1 and len(day_events) > strip_rows:
                cursor_hidden = (
                    self.cursor_event_id in {e.id for e in day_events[row:]}
                    and index == self.cursor_day
                )
                if not cursor_hidden:
                    line.put_text(x, fit_text(f" +{len(day_events) - row} more", w), c["dim"])
                    continue
                event = next(e for e in day_events if e.id == self.cursor_event_id)
            else:
                event = day_events[row]
            selected = index == self.cursor_day and event.id == self.cursor_event_id
            past = self.days[index] < today
            style = self._style_block(selected, past, c)
            line.put_text(x, fit_text(f"▌{event.subject}", w), style)
            line.put_text(x, "▌", self._style_bar(event, selected, past, c))
            self._hits.append((y, x, x + w, index, event.id))
        return line

    def _draw_separator(
        self, width: int, columns: list[tuple[int, int, int]], c: dict[str, str]
    ) -> _Line:
        """Draw the rule between the header (and all-day strip) and the hours.

        Parameters
        ----------
        width : int
            The widget's width.
        columns : list of (int, int, int)
            (x, width, day index) of each day column shown.
        c : dict of str to str
            Theme colours.

        Returns
        -------
        _Line
            The line.
        """
        line = _Line(width)
        line.put_text(0, "─" * width, c["border"])
        for x, _, _ in columns:
            line.put_text(x - 1, "┼", c["border"])
        return line

    def _draw_time_row(
        self,
        y: int,
        row: int,
        width: int,
        columns: list[tuple[int, int, int]],
        c: dict[str, str],
        today: date,
        now: datetime,
    ) -> _Line:
        """Draw one half hour across the days: the time label, the hour
        rules, the events' blocks, the line for now in today's column.

        Parameters
        ----------
        y : int
            The line's position in the widget (for clicks).
        row : int
            The time slot.
        width : int
            The widget's width.
        columns : list of (int, int, int)
            (x, width, day index) of each day column shown.
        c : dict of str to str
            Theme colours.
        today : date
            Today.
        now : datetime
            The time now.

        Returns
        -------
        _Line
            The line.
        """
        line = _Line(width)
        minutes = row * SLOT_MINUTES
        on_hour = minutes % 60 == 0
        now_row = find_row_of_time(now)
        working = WORK_START_HOUR * 60 <= minutes < WORK_END_HOUR * 60
        if on_hour:
            line.put_text(0, f"{minutes // 60:02d}:00", c["fg"] if working else c["dim"])
        for x, w, index in columns:
            day = self.days[index]
            line.put_text(x - 1, "│", c["border"])
            empty_bg = f"on {c['panel']}" if working and day.weekday() < 5 else ""
            if on_hour:
                line.put_text(x, "┈" * w, f"{c['border']} {empty_bg}".strip())
            else:
                line.put_text(x, " " * w, empty_bg)
            if day == today and row == now_row:
                line.put_text(x, "━" * w, f"{c['error']} {empty_bg}".strip())
            for block in self._blocks.get(day, []):
                if block.first_row <= row < block.end_row:
                    self._draw_block_cell(line, y, row, x, w, index, block, c, now)
        if (
            today in self.days
            and row == now_row
            and any(self.days[i] == today for _, _, i in columns)
        ):
            line.put_text(0, f"{now:%H:%M}", f"bold {c['error']}")
        return line

    def _draw_block_cell(
        self,
        line: _Line,
        y: int,
        row: int,
        x: int,
        w: int,
        index: int,
        block: EventBlock,
        c: dict[str, str],
        now: datetime,
    ) -> None:
        """Draw an event's part of one row: its lane of the day's column,
        with the time and subject on its first row, the location on its
        second (or after the subject if it has only one).

        Parameters
        ----------
        line : _Line
            The line being drawn.
        y : int
            The line's position in the widget (for clicks).
        row : int
            The time slot.
        x, w : int
            The day column's first column and width.
        index : int
            The day's index.
        block : EventBlock
            The event's block that day.
        c : dict of str to str
            Theme colours.
        now : datetime
            The time now (events over are dim).
        """
        lane_x, lane_w = split_width(w, block.lanes)[block.lane]
        if lane_w <= 0:
            return
        x0 = x + lane_x
        gap = 1 if block.lane < block.lanes - 1 and lane_w > 4 else 0  # a space between lanes
        inner = lane_w - gap
        event = block.event
        selected = index == self.cursor_day and event.id == self.cursor_event_id
        past = event.end <= now
        first_shown = max(block.first_row, self.top_row or 0)
        where = event.location.strip()
        if row == first_shown:
            if block.starts_before:
                when = "…"
            elif row == block.first_row:
                when = f"{event.start:%H:%M}"
            else:
                when = "↑"
            text = f"{when} {event.subject}" if inner >= 9 else event.subject
            if block.end_row - row == 1 and where:
                text += f" · {where}"
        elif row == first_shown + 1 and where:
            text = where
        else:
            text = ""
        line.put_text(x0, fit_text(f"▌{text}", inner), self._style_block(selected, past, c))
        line.put_text(x0, "▌", self._style_bar(event, selected, past, c))
        self._hits.append((y, x0, x0 + inner, index, event.id))

    def _style_block(self, selected: bool, past: bool, c: dict[str, str]) -> str:
        """Choose an event block's style.

        Parameters
        ----------
        selected : bool
            It's under the cursor.
        past : bool
            It's over.
        c : dict of str to str
            Theme colours.

        Returns
        -------
        str
            A Rich style.
        """
        if selected:
            return (
                f"bold {c['mode_fg']} on {c['accent']}"
                if self.has_focus
                else f"bold {c['fg']} on {c['cursor']}"
            )
        return f"{c['dim'] if past else c['fg']} on {c['block']}"

    def _style_bar(self, event: EventSummary, selected: bool, past: bool, c: dict[str, str]) -> str:
        """Choose the colour of the bar on an event's left edge, by how it
        shows in your calendar (busy, tentative, out of office, free).

        Parameters
        ----------
        event : EventSummary
            The event.
        selected : bool
            It's under the cursor.
        past : bool
            It's over.
        c : dict of str to str
            Theme colours.

        Returns
        -------
        str
            A Rich style.
        """
        background = (c["accent"] if self.has_focus else c["cursor"]) if selected else c["block"]
        show_as = (event.show_as or "Busy").lower()
        color = {
            "oof": c["error"],
            "tentative": c["warning"],
            "free": c["dim"],
            "workingelsewhere": c["key"],
        }.get(show_as, c["accent"])
        if selected and self.has_focus:
            color = c["mode_fg"]
        elif past:
            color = c["dim"]
        return f"{color} on {background}"
