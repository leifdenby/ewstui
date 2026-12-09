"""Meeting invites in the mail view: the card shown above an invite's text
(when, where, your response, what it clashes with, and your day as a strip
of half-hour cells) and the pieces the respond popup (`i`) reuses.

All pure functions over MeetingInfo / EventSummary, so they're easy to
test; the calendar lookup itself happens in the app.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from textual.content import Content

from .ews_client import DEFAULT_WORK_HOURS, EventSummary, MeetingInfo
from .room_grid import day_slots
from .widgets.message_header import DEFAULT_COLORS, LABEL_WIDTH

SLOT = timedelta(minutes=30)
COLORS = {**DEFAULT_COLORS, "error": "#e07a7a", "warning": "#d4b06a", "success": "#7aa67a"}

RESPONSES = {
    "Accept": ("Accepted ✓", "success"),
    "Tentative": ("Tentatively accepted", "warning"),
    "Decline": ("Declined", "error"),
    "Organizer": ("You're the organizer", "foreground"),
}


def find_clashing_events(
    events: list[EventSummary], start: datetime, end: datetime
) -> list[EventSummary]:
    """Every event overlapping [start, end), all-day ones included, once
    each (an event spanning several looked-up days comes back once per
    day), earliest first.

    Parameters
    ----------
    events : list[EventSummary]
        Your calendar on the days the event covers.
    start, end : datetime
        The event to check (for an all-day one: midnight to midnight after
        its last day).

    Returns
    -------
    list[EventSummary]
        The clashing events, all-day ones first on each day.
    """
    seen: dict[str, EventSummary] = {}
    for e in events:
        if e.start < end and e.end > start:
            seen.setdefault(e.id, e)
    return sorted(seen.values(), key=lambda e: (e.start.date(), not e.is_all_day, e.start))


def format_clash(event: EventSummary, with_day: bool) -> str:
    """ "10:00–11:00 Standup", "all day Offsite", or with the day in front
    ("Tue 14 Oct 10:00–11:00 Standup") when the event checked spans several days.

    Parameters
    ----------
    event : EventSummary
        The clashing event.
    with_day : bool
        Put the event's (first) day in front.

    Returns
    -------
    str
        One line describing the event.
    """
    if event.is_all_day:
        last = (event.end - timedelta(days=1)).date()
        when = "all day" if last <= event.start.date() else f"all day until {last:%a %d %b}"
    elif event.end.date() != event.start.date():
        when = f"{event.start:%H:%M}–{event.end:%a %d %b %H:%M}"
    else:
        when = f"{event.start:%H:%M}–{event.end:%H:%M}"
    day = f"{event.start:%a %d %b} " if with_day else ""
    return f"{day}{when} {event.subject}"


def conflicts(events: list[EventSummary], info: MeetingInfo) -> list[EventSummary]:
    """Your events overlapping the meeting, all-day ones included, each once,
    earliest first (all-day ones first on each day). The meeting's own entry
    (Exchange adds an invite to your calendar as tentative) isn't a conflict.

    Parameters
    ----------
    events : list[EventSummary]
        Your calendar on the meeting's day(s).
    info : MeetingInfo
        The meeting (for an all-day one, start and end run from midnight to
        midnight after its last day).

    Returns
    -------
    list[EventSummary]
        The clashing events; empty if the meeting has no time.
    """
    if info.start is None or info.end is None:
        return []
    others = [e for e in events if e.id != info.calendar_item_id]
    return find_clashing_events(others, info.start, info.end)


def _duration(start: datetime, end: datetime) -> str:
    minutes = int((end - start).total_seconds() // 60)
    hours, minutes = divmod(minutes, 60)
    return " ".join(
        part
        for part in (f"{hours} h" if hours else "", f"{minutes} min" if minutes else "")
        if part
    )


def when_text(info: MeetingInfo) -> str:
    """ "Tue 29 Sep 2026 10:00–11:00 (1 h)", or "… all day"."""
    if info.start is None:
        return "(no time given)"
    if info.is_all_day:
        last = (info.end - timedelta(days=1)) if info.end else info.start
        days = f"{info.start:%a %d %b %Y}" + (
            f" – {last:%a %d %b}" if last.date() > info.start.date() else ""
        )
        return f"{days}, all day"
    end = info.end or info.start
    end_text = f"{end:%H:%M}" if end.date() == info.start.date() else f"{end:%a %d %b %H:%M}"
    return f"{info.start:%a %d %b %Y %H:%M}–{end_text} ({_duration(info.start, end)})"


def parse_new_time(text: str, info: MeetingInfo, today: date) -> tuple[datetime, datetime] | None:
    """What you type to propose a new time for a meeting: an optional day
    (anything parse_date reads) then a start time, or a range — "14",
    "thu 10:30", "tomorrow 9-10:30", "2026-11-03 13". Without a day it's
    the meeting's day; without an end it keeps the meeting's length."""
    from .dates import parse_date
    from .event_panel import parse_time

    words = text.split()
    if not words or info.start is None:
        return None
    *day_words, times = words
    day = parse_date(" ".join(day_words), today) if day_words else info.start.date()
    first, sep, last = times.replace("–", "-").partition("-")
    start_time, end_time = parse_time(first), parse_time(last) if sep else None
    if day is None or start_time is None or (sep and end_time is None):
        return None
    start = datetime.combine(day, start_time)
    if end_time is not None:
        end = datetime.combine(day, end_time)
        return (start, end) if end > start else None
    length = (info.end - info.start) if info.end and not info.is_all_day else timedelta(hours=1)
    return start, start + length


def strip_hours(
    info: MeetingInfo, hours: tuple[time, time] = DEFAULT_WORK_HOURS
) -> tuple[time, time]:
    """Your working day, widened to whole hours around the meeting."""
    start, end = hours
    if info.start and info.start.time() < start:
        start = time(info.start.hour)
    if info.end and info.start and info.end.date() == info.start.date() and info.end.time() > end:
        up = info.end.hour + (1 if info.end.minute else 0)
        end = time(up) if up < 24 else time(23, 59)
    return start, end


def day_strip(
    events: list[EventSummary],
    info: MeetingInfo,
    width: int,
    hours: tuple[time, time] = DEFAULT_WORK_HOURS,
    colors: dict | None = None,
) -> list[Content]:
    """Two lines: hour labels, then one cell per half hour of the day —
    · free, █ busy, ▒ the meeting, × the meeting clashing with something."""
    c = {**COLORS, **(colors or {})}
    if info.start is None or info.end is None or info.is_all_day:
        return []
    slots = day_slots(info.start.date(), strip_hours(info, hours))
    cell = 3 if len(slots) * 3 <= width else 2 if len(slots) * 2 <= width else 1
    busy = [e for e in events if not e.is_all_day and e.id != info.calendar_item_id]
    labels, cells = Content(""), Content("")
    for slot in slots:
        end = slot + SLOT
        label = f"{slot:%H}" if slot.minute == 0 else ""
        labels += Content.from_markup(f"[{c['tux-dim']}]$l[/]", l=label.ljust(cell)[:cell])
        taken = any(e.start < end and e.end > slot for e in busy)
        mine = info.start < end and info.end > slot
        if mine and taken:
            text, color = "×" * cell, c["warning"]
        elif mine:
            text, color = "▒" * cell, c["accent"]
        elif taken:
            text, color = "█" * cell, c["error"]
        else:
            text, color = "·".center(cell), c["tux-dim"]
        cells += Content.from_markup(f"[{color}]$t[/]", t=text)
    return [labels, cells]


def _label(text: str, c: dict) -> Content:
    return Content.from_markup(f"[{c['tux-dim']}]$label[/]", label=f"{text:<{LABEL_WIDTH}}")


def availability_lines(
    info: MeetingInfo,
    events: list[EventSummary] | None,
    width: int,
    hours: tuple[time, time] = DEFAULT_WORK_HOURS,
    colors: dict | None = None,
) -> list[Content]:
    """ "Clash" (everything it overlaps in your calendar, all-day events
    too, one per line) and the day strip, or a "checking your calendar…"
    line while `events` is still None.

    Parameters
    ----------
    info : MeetingInfo
        The meeting.
    events : list[EventSummary] or None
        Your calendar on the meeting's day(s), or None while it's looked up.
    width : int
        The width to draw in.
    hours : tuple[time, time]
        Your working day, for the day strip.
    colors : dict or None
        Theme colours overriding the defaults.

    Returns
    -------
    list[Content]
        The lines; empty if the meeting has no time.
    """
    c = {**COLORS, **(colors or {})}
    if info.start is None:
        return []
    if events is None:
        return [
            _label("Clash", c) + Content.from_markup(f"[{c['tux-dim']}]checking your calendar…[/]")
        ]
    indent = Content(" " * LABEL_WIDTH)
    clashing = conflicts(events, info)
    with_day = info.end is not None and info.end - info.start > timedelta(days=1)
    lines = [
        (_label("Clash", c) if i == 0 else indent)
        + Content.from_markup(f"[{c['warning']}]$t[/]", t=format_clash(e, with_day))
        for i, e in enumerate(clashing)
    ] or [_label("Clash", c) + Content.from_markup(f"[{c['success']}]none — you're free[/]")]
    strip = day_strip(events, info, max(10, width - LABEL_WIDTH), hours, c)
    return lines + [indent + part for part in strip]


def response_line(info: MeetingInfo, colors: dict | None = None) -> Content:
    c = {**COLORS, **(colors or {})}
    if info.kind == "cancellation":
        hint = (
            "i removes it from your calendar"
            if info.calendar_item_id
            else "already gone from your calendar"
        )
        return _label("You", c) + Content.from_markup(
            f"[b {c['error']}]Cancelled[/] [{c['tux-dim']}]· $h[/]", h=hint
        )
    text, role = RESPONSES.get(info.my_response, ("Not answered yet", "accent"))
    line = _label("You", c) + Content.from_markup(f"[b {c[role]}]$t[/]", t=text)
    if info.my_response != "Organizer":
        line += Content.from_markup(f" [{c['tux-dim']}]· i to respond[/]")
    if info.is_out_of_date:
        line += Content.from_markup(
            f"  [{c['warning']}](out of date: there's a newer version of this invite)[/]"
        )
    return line


def render_invite_card(
    info: MeetingInfo, events: list[EventSummary] | None, width: int, colors: dict | None = None
) -> Content:
    """The block between an invite's header and its text: When, Where,
    You (your response), then your availability; ends with a rule."""
    c = {**COLORS, **(colors or {})}
    lines = []
    if (
        info.start is not None
    ):  # a cancellation of a meeting that's no longer in your calendar has none
        when = when_text(info) + (" · recurring" if info.is_recurring else "")
        lines.append(_label("When", c) + Content.from_markup(f"[b {c['foreground']}]$w[/]", w=when))
    if info.location:
        lines.append(_label("Where", c) + Content(info.location))
    lines.append(response_line(info, c))
    if info.kind == "invite":
        lines += availability_lines(info, events, width, colors=c)
    lines.append(Content.from_markup(f"[{c['tux-dim']}]$rule[/]", rule="─" * max(10, width)))
    return Content("\n").join(lines) + Content("\n\n")
