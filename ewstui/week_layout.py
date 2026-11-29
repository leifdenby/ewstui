"""
Layout for the calendar's week grid (see widgets/week_grid.py), as plain
functions so it can be tested without the TUI: which rows (time slots) an
event covers on a day, how overlapping events share a day's column side by
side (lanes), which events go in the all-day strip, the order j/k steps
through a day's events, and which part of the day is shown.

Rows are time slots of `slot_minutes` (30 by default) counted from
midnight: row 16 is 08:00-08:30. Spans are half-open, (first, end).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from rich.cells import cell_len, set_cell_size

from .ews_client import EventSummary

SLOT_MINUTES = 30
WORK_START_HOUR = 8
WORK_END_HOUR = 18


@dataclass(frozen=True)
class EventBlock:
    """A timed event as drawn in one day's column.

    Attributes
    ----------
    event : EventSummary
        The event.
    first_row, end_row : int
        The rows it covers that day, half-open (clipped to the day).
    lane, lanes : int
        Its place among the events it overlaps: lane `lane` of `lanes`
        side by side.
    starts_before, ends_after : bool
        It started on an earlier day / goes on past midnight.
    """

    event: EventSummary
    first_row: int
    end_row: int
    lane: int = 0
    lanes: int = 1
    starts_before: bool = False
    ends_after: bool = False


def count_slots_per_day(slot_minutes: int = SLOT_MINUTES) -> int:
    """Count the rows a whole day has.

    Parameters
    ----------
    slot_minutes : int
        Minutes per row.

    Returns
    -------
    int
        Rows from 00:00 to 24:00.
    """
    return 24 * 60 // slot_minutes


def find_row_of_time(when: datetime, slot_minutes: int = SLOT_MINUTES) -> int:
    """Find the row a time of day falls in.

    Parameters
    ----------
    when : datetime
        The time (its date is ignored).
    slot_minutes : int
        Minutes per row.

    Returns
    -------
    int
        The row, 0 for 00:00 up to the slot before midnight.
    """
    return (when.hour * 60 + when.minute) // slot_minutes


def map_event_to_rows(
    event: EventSummary, day: date, slot_minutes: int = SLOT_MINUTES
) -> tuple[int, int, bool, bool] | None:
    """Find the rows a timed event covers on `day`.

    An event crossing midnight is clipped to the day (and is on both days);
    one shorter than a slot, or of no length, still gets a row.

    Parameters
    ----------
    event : EventSummary
        The event (naive local start and end).
    day : date
        The day whose column it's drawn in.
    slot_minutes : int
        Minutes per row.

    Returns
    -------
    tuple of (int, int, bool, bool) or None
        (first row, end row (exclusive), started on an earlier day, goes
        on past this day), or None if the event isn't on `day`.
    """
    day_start = datetime.combine(day, datetime.min.time())
    day_end = day_start + timedelta(days=1)
    if event.end <= event.start:  # no length: on the day it starts
        if not day_start <= event.start < day_end:
            return None
    elif event.end <= day_start or event.start >= day_end:
        return None
    start = max(event.start, day_start)
    end = min(max(event.end, event.start), day_end)
    first = int((start - day_start).total_seconds() // 60) // slot_minutes
    last = math.ceil((end - day_start).total_seconds() / 60 / slot_minutes)
    last = min(max(last, first + 1), count_slots_per_day(slot_minutes))
    return first, last, event.start < day_start, event.end > day_end


def assign_lanes(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Share a column between overlapping spans: each gets a lane, and
    every span in a group of (transitively) overlapping ones the same
    number of lanes, so they split the width evenly.

    Parameters
    ----------
    spans : list of (int, int)
        Half-open (first, end) rows, in any order; of those starting on
        the same row, the one given first gets the leftmost lane.

    Returns
    -------
    list of (int, int)
        (lane, lanes) for each span, in the order given.
    """
    out: list[tuple[int, int]] = [(0, 1)] * len(spans)
    order = sorted(
        range(len(spans)), key=lambda i: spans[i][0]
    )  # stable: ties keep the order given
    group: list[int] = []
    lane_of: dict[int, int] = {}
    lane_ends: list[int] = []
    group_end = -1

    def close_group() -> None:
        for i in group:
            out[i] = (lane_of[i], len(lane_ends))

    for i in order:
        first, end = spans[i]
        if group and first >= group_end:
            close_group()
            group, lane_ends = [], []
        lane = next((n for n, lane_end in enumerate(lane_ends) if lane_end <= first), None)
        if lane is None:
            lane = len(lane_ends)
            lane_ends.append(end)
        else:
            lane_ends[lane] = end
        lane_of[i] = lane
        group.append(i)
        group_end = max(group_end, end) if len(group) > 1 else end
    if group:
        close_group()
    return out


def layout_day(
    events: list[EventSummary], day: date, slot_minutes: int = SLOT_MINUTES
) -> list[EventBlock]:
    """Lay out a day's timed events (all-day ones go in the strip above).

    Parameters
    ----------
    events : list of EventSummary
        Events, any days; those not on `day` are left out.
    day : date
        The day.
    slot_minutes : int
        Minutes per row.

    Returns
    -------
    list of EventBlock
        The day's blocks, earliest first (then by lane).
    """
    placed: list[tuple[EventSummary, tuple[int, int, bool, bool]]] = []
    # Earliest start first, then the longest: the leftmost lane when they share a row.
    for event in sorted(events, key=lambda e: (e.start, e.start - e.end, e.subject)):
        if event.is_all_day:
            continue
        rows = map_event_to_rows(event, day, slot_minutes)
        if rows is not None:
            placed.append((event, rows))
    lanes = assign_lanes([(rows[0], rows[1]) for _, rows in placed])
    blocks = [
        EventBlock(event, first, end, lane, n, before, after)
        for (event, (first, end, before, after)), (lane, n) in zip(placed, lanes, strict=True)
    ]
    return sorted(blocks, key=lambda b: (b.first_row, b.lane, b.event.start, b.event.subject))


def list_all_day_events(events: list[EventSummary], day: date) -> list[EventSummary]:
    """Find the all-day events on `day` (one spanning several days is on
    each of them).

    Parameters
    ----------
    events : list of EventSummary
        Events, any days.
    day : date
        The day.

    Returns
    -------
    list of EventSummary
        The all-day events covering `day`, by start then subject.
    """
    found = []
    for event in events:
        if not event.is_all_day:
            continue
        last_day = (
            (event.end - timedelta(microseconds=1)).date()
            if event.end > event.start
            else event.start.date()
        )
        if event.start.date() <= day <= last_day:
            found.append(event)
    return sorted(found, key=lambda e: (e.start, e.subject))


def order_day_events(
    events: list[EventSummary], day: date, slot_minutes: int = SLOT_MINUTES
) -> list[EventSummary]:
    """Order a day's events the way j/k steps through them: the all-day
    ones first, then the timed ones by start time (left lane first).

    Parameters
    ----------
    events : list of EventSummary
        Events, any days.
    day : date
        The day.
    slot_minutes : int
        Minutes per row.

    Returns
    -------
    list of EventSummary
        The day's events in that order.
    """
    return list_all_day_events(events, day) + [
        b.event for b in layout_day(events, day, slot_minutes)
    ]


def choose_default_top_row(body_rows: int, slot_minutes: int = SLOT_MINUTES) -> int:
    """Choose the first row shown when the grid opens: the working day
    (from 08:00) with any room left over spent on the evening, not the
    small hours.

    Parameters
    ----------
    body_rows : int
        How many rows fit.
    slot_minutes : int
        Minutes per row.

    Returns
    -------
    int
        The top row.
    """
    work_start = WORK_START_HOUR * 60 // slot_minutes
    return max(0, min(work_start, count_slots_per_day(slot_minutes) - body_rows))


def scroll_to_show_rows(
    top: int, body_rows: int, first: int, end: int, slot_minutes: int = SLOT_MINUTES
) -> int:
    """Scroll the least needed to show rows [first, end) (as much of it as
    fits, from its start).

    Parameters
    ----------
    top : int
        The current top row.
    body_rows : int
        How many rows fit.
    first, end : int
        The rows to show, half-open.
    slot_minutes : int
        Minutes per row.

    Returns
    -------
    int
        The new top row.
    """
    if first < top:
        top = first
    elif end > top + body_rows:
        top = min(first, end - body_rows)
    return clamp_top_row(top, body_rows, slot_minutes)


def clamp_top_row(top: int, body_rows: int, slot_minutes: int = SLOT_MINUTES) -> int:
    """Keep the shown rows within the day.

    Parameters
    ----------
    top : int
        A top row, possibly out of range.
    body_rows : int
        How many rows fit.
    slot_minutes : int
        Minutes per row.

    Returns
    -------
    int
        The top row, between 0 and the last that still fills the view.
    """
    return max(0, min(top, count_slots_per_day(slot_minutes) - body_rows))


def count_hidden_blocks(blocks: list[EventBlock], top: int, body_rows: int) -> tuple[int, int]:
    """Count a day's events scrolled out of view.

    Parameters
    ----------
    blocks : list of EventBlock
        The day's timed events.
    top : int
        The top row shown.
    body_rows : int
        How many rows are shown.

    Returns
    -------
    tuple of (int, int)
        Events entirely above the view, and entirely below it.
    """
    above = sum(1 for b in blocks if b.end_row <= top)
    below = sum(1 for b in blocks if b.first_row >= top + body_rows)
    return above, below


def split_width(total: int, parts: int) -> list[tuple[int, int]]:
    """Split `total` columns into `parts` nearly equal pieces (the wider
    ones first).

    Parameters
    ----------
    total : int
        The width to split.
    parts : int
        How many pieces.

    Returns
    -------
    list of (int, int)
        (offset, width) of each piece.
    """
    parts = max(1, parts)
    base, extra = divmod(max(0, total), parts)
    out, x = [], 0
    for i in range(parts):
        width = base + (1 if i < extra else 0)
        out.append((x, width))
        x += width
    return out


def choose_visible_days(n_days: int, cursor: int, room: int, min_width: int = 12) -> range:
    """Choose which of the loaded days get a column when not all fit: as
    many as can be `min_width` wide, a run that includes the cursor day.

    Parameters
    ----------
    n_days : int
        Days loaded.
    cursor : int
        Index of the cursor day.
    room : int
        Width available for the day columns (separators included).
    min_width : int
        The narrowest a day column may be (its separator included).

    Returns
    -------
    range
        Indices of the days shown.
    """
    fits = max(1, min(n_days, room // min_width))
    first = max(0, min(cursor - fits // 2, n_days - fits))
    return range(first, first + fits)


def build_day_label(day: date, width: int) -> str:
    """Write a day's header as long as fits: "Mon 30 Nov", "Mon 30", "30".

    Parameters
    ----------
    day : date
        The day.
    width : int
        Columns available.

    Returns
    -------
    str
        The label (at most `width` long).
    """
    for label in (f"{day:%a %d %b}", f"{day:%a %d}", f"{day:%d}"):
        if len(label) <= width:
            return label
    return f"{day:%d}"[: max(0, width)]


def fit_text(text: str, width: int) -> str:
    """Cut `text` to `width` (with … if cut) and pad it to that width.

    Parameters
    ----------
    text : str
        The text.
    width : int
        Columns.

    Returns
    -------
    str
        Exactly `width` terminal cells wide: measured in cells, not
        characters, so wide characters (Chinese, Japanese, most emoji: two
        cells each) can't make the line longer than the column.
    """
    if width <= 0:
        return ""
    if cell_len(text) > width:
        return set_cell_size(text, width - 1) + "…"
    return set_cell_size(text, width)
