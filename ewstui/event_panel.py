"""`c`: make a calendar event from the email you're reading — for a
save-the-date that came as plain text, without an invite.

A panel docked on the right, so the email stays readable next to it (Tab
goes between the panel's fields and the reading pane). It starts from the
email: its subject (minus "Save the date:" and the like), the first
upcoming date the text mentions (all of them are marked in the calendar;
`n` in the calendar jumps to the next), and a time range if the text has
one (otherwise all day). Below, everything in your calendar the new event
clashes with, on every day it covers (all-day events too), and for a timed
event on one day, that day as a strip of half-hour cells, as on invites.
Ctrl+S creates the event (in your calendar only, no invitations).
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.message import Message
from textual.widgets import Checkbox, Input, Label, Static

from .dates import find_date_ranges, find_dates, find_time_range, parse_date
from .ews_client import EventSummary, MeetingInfo
from .invites import COLORS, day_strip
from .widgets.date_picker import DatePicker
from .widgets.message_header import LABEL_WIDTH

_REPLY_PREFIXES = r"(?:re|fw|fwd|sv|vs|aw|wg)\s*:\s*|\[[^\]]*\]\s*"
_PREFIXES = re.compile(rf"^\s*(?:{_REPLY_PREFIXES}|save[\s-]+the[\s-]+date\s*[:!–—-]*\s*)+", re.I)


def event_subject(email_subject: str) -> str:
    """ "Fwd: SAVE THE DATE: Autumn workshop" -> "Autumn workshop" (and a
    bare "Re: Save the date" -> "Save the date")."""
    cleaned = _PREFIXES.sub("", email_subject).strip(" -–—:!")
    return (
        cleaned
        or re.sub(rf"^\s*(?:{_REPLY_PREFIXES})+", "", email_subject, flags=re.I).strip()
        or email_subject.strip()
    )


def find_clashing_events(
    events: list[EventSummary], start: datetime, end: datetime
) -> list[EventSummary]:
    """Every event overlapping [start, end), all-day ones included, once
    each (an event spanning several looked-up days comes back once per
    day), earliest first.

    Parameters
    ----------
    events : list[EventSummary]
        Your calendar on the days the new event covers.
    start, end : datetime
        The new event (for an all-day one: midnight to midnight after its
        last day).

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
    ("Tue 14 Oct 10:00–11:00 Standup") when the new event spans several days.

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


def parse_time(text: str) -> time | None:
    """9 / 9:30 / 09.30 / 0930 -> a time."""
    s = text.strip().replace(".", ":")
    m = re.fullmatch(r"(\d{1,2})(?::?(\d{2}))?", s)
    if not m:
        return None
    try:
        return time(int(m[1]), int(m[2] or 0))
    except ValueError:
        return None


class EventFromEmailPanel(Vertical):
    BINDINGS = [
        Binding("ctrl+s", "create", "Create event"),
        Binding("ctrl+t", "teams", "Schedule in Teams"),
        Binding("escape", "close", "Close"),
    ]

    DEFAULT_CSS = """
    EventFromEmailPanel {
        dock: right;
        width: 54;
        height: 1fr;
        border: round $accent;
        border-title-align: left;
        border-subtitle-align: right;
        border-subtitle-color: $tux-dim;
        background: $surface;
        padding: 0 1;
    }
    EventFromEmailPanel Input {
        margin: 0;
        border-title-color: $tux-dim;
    }
    #ev-when {
        height: auto;
        margin-top: 1;
    }
    #ev-date-side {
        width: 1fr;
        height: auto;
        padding-left: 1;
    }
    #ev-keys {
        color: $text-muted;
        margin-top: 1;
    }
    #ev-found {
        color: $tux-key;
        margin-bottom: 1;
    }
    #ev-times {
        height: auto;
    }
    #ev-times Input {
        width: 11;
    }
    #ev-day {
        margin-top: 1;
        height: auto;
    }
    """

    class Submitted(Message):
        def __init__(self, values: dict) -> None:
            self.values = values
            super().__init__()

    class Closed(Message):
        pass

    class TeamsRequested(Message):
        """Ctrl+T: schedule it as a Teams meeting instead (in Teams)."""

        def __init__(self, values: dict) -> None:
            self.values = values
            super().__init__()

    class DayChanged(Message):
        """The chosen days changed: the app looks up your calendar for them."""

        def __init__(self, first: date, last: date) -> None:
            self.first = first
            self.last = last
            super().__init__()

    def __init__(self, detail, today: date | None = None, **kwargs) -> None:
        super().__init__(id="event-panel", **kwargs)
        self.detail = detail
        self.today = today or date.today()
        text = f"{detail.subject}\n{detail.body_text or ''}"
        ranges = find_date_ranges(text, self.today)
        self.found = find_dates(text, self.today)
        for first, last in ranges:  # every day of a range counts as mentioned
            days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
            self.found += [d for d in days if d not in self.found]
        upcoming = [d for d in self.found if d >= self.today]
        self._start_day = (upcoming or self.found or [self.today])[0]
        self._anchor = None
        upcoming_ranges = [r for r in ranges if r[1] >= self.today]
        if upcoming_ranges:  # "14–16 October": start with those days selected
            self._anchor, self._start_day = upcoming_ranges[0]
        self._times = find_time_range(text)
        self._events: dict[date, list] = {}  # your calendar, by day, once looked up

    def compose(self) -> ComposeResult:
        self.border_title = "New event from this email"
        self.border_subtitle = "Ctrl+S create · Ctrl+T in Teams · Esc close"
        yield self._titled(
            Input(value=event_subject(self.detail.subject), placeholder="Title", id="ev-subject"),
            "title",
        )
        with Horizontal(id="ev-when"):
            yield DatePicker(
                value=self._start_day,
                marked=self.found,
                today=self.today,
                anchor=self._anchor,
                id="ev-date",
            )
            with Vertical(id="ev-date-side"):
                yield self._titled(
                    Input(placeholder="fri, +3d, 14 oct", id="ev-date-text"), "type a date"
                )
                yield Label(
                    "h/l j/k move · [ ] month\nv select days · t today"
                    + ("\nn next date" if self.found else ""),
                    id="ev-keys",
                    markup=False,
                )
        yield Label(self._found_text(), id="ev-found", markup=False)
        with Horizontal(id="ev-times"):
            start, end = self._times or (time(9), time(10))
            yield self._titled(Input(value=f"{start:%H:%M}", id="ev-start"), "start")
            yield self._titled(Input(value=f"{end:%H:%M}", id="ev-end"), "end")
            yield Checkbox(
                "All day", value=self._times is None or self._anchor is not None, id="ev-allday"
            )
        yield self._titled(Input(placeholder="optional", id="ev-location"), "location")
        yield Static(id="ev-day")

    @staticmethod
    def _titled(widget, title: str):
        widget.border_title = title
        return widget

    def _found_text(self) -> str:
        if not self.found:
            return "No dates found in the email."
        days = ", ".join(f"{d:%a %d %b}" for d in self.found[:4]) + (
            " …" if len(self.found) > 4 else ""
        )
        return f"In the email: {days}"

    def on_mount(self) -> None:
        self._update_times_enabled()
        self.query_one(DatePicker).focus()
        self.post_message(self.DayChanged(*self.query_one(DatePicker).days))
        self._draw_day()

    # -- keeping the fields in step --------------------------------------------

    def on_date_picker_changed(self, event: DatePicker.Changed) -> None:
        event.stop()
        self.post_message(self.DayChanged(*self.query_one(DatePicker).days))
        self._draw_day()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        if event.input.id == "ev-date-text":
            day = parse_date(event.value, self.today)
            if day is None:
                self.app.bell()
                self.app.notify(f"Couldn't read {event.value!r} as a date", severity="warning")
                return
            event.input.value = ""
            picker = self.query_one(DatePicker)
            picker.value = day
            picker.focus()
        else:
            self.screen.focus_next()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id in ("ev-start", "ev-end"):
            self._draw_day()

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        event.stop()
        self._update_times_enabled()
        self._draw_day()

    def _update_times_enabled(self) -> None:
        all_day = self.query_one("#ev-allday", Checkbox).value
        self.query_one("#ev-start").disabled = all_day
        self.query_one("#ev-end").disabled = all_day

    def set_day_events(self, day: date, events: list) -> None:
        """Your calendar for `day`, looked up by the app."""
        self._events[day] = events
        self._draw_day()

    def _draw_day(self) -> None:
        """Your calendar under the fields: every event the new one clashes
        with (on all its days, all-day events too) and, for a timed event
        on one day, that day as a strip of half-hour cells.

        Returns
        -------
        None
        """
        try:
            values = self.values()
        except ValueError:
            values = None
        first, last = self.query_one(DatePicker).days
        start = values["start"] if values else datetime.combine(first, time(9))
        end = values["end"] if values else start + timedelta(hours=1)
        is_all_day = bool(values and values["is_all_day"])
        n = (last - first).days + 1
        if first == last:
            title = f"{first:%A %d %B %Y}"
        else:
            title = f"{first:%a %d %b} – {last:%a %d %b %Y} ({n} days)"
        c = {**COLORS, **self.app.theme_variables}
        label = Content.from_markup(f"[{c['tux-dim']}]$l[/]", l=f"{'Clash':<{LABEL_WIDTH}}")
        indent = Content(" " * LABEL_WIDTH)
        lines = [Content.from_markup("[b]$d[/]", d=title)]
        days = [first + timedelta(days=i) for i in range(n)]
        if any(d not in self._events for d in days):
            lines.append(label + Content.from_markup(f"[{c['tux-dim']}]checking your calendar…[/]"))
            self.query_one("#ev-day", Static).update(Content("\n").join(lines))
            return
        events = [e for d in days for e in self._events[d]]
        clashing = find_clashing_events(events, start, end)
        if not clashing:
            lines.append(label + Content.from_markup(f"[{c['success']}]none — you're free[/]"))
        for i, e in enumerate(clashing):
            lines.append(
                (label if i == 0 else indent)
                + Content.from_markup(f"[{c['warning']}]$t[/]", t=format_clash(e, n > 1))
            )
        if not is_all_day and first == last:
            info = MeetingInfo(kind="invite", start=start, end=end, is_all_day=False)
            width = self.query_one("#ev-day").size.width or 50
            strip = day_strip(events, info, max(10, width - LABEL_WIDTH), colors=c)
            lines += [indent + part for part in strip]
        self.query_one("#ev-day", Static).update(Content("\n").join(lines))

    # -- the result --------------------------------------------------------------

    def values(self) -> dict:
        """The event as entered; ValueError (with what's wrong) if it can't be made."""
        first, last = self.query_one(DatePicker).days  # several days if selected with v
        subject = self.query_one("#ev-subject", Input).value.strip() or event_subject(
            self.detail.subject
        )
        location = self.query_one("#ev-location", Input).value.strip()
        if self.query_one("#ev-allday", Checkbox).value:
            return {
                "subject": subject,
                "start": datetime.combine(first, time.min),
                "end": datetime.combine(last + timedelta(days=1), time.min),
                "location": location,
                "is_all_day": True,
            }
        start_t = parse_time(self.query_one("#ev-start", Input).value)
        end_t = parse_time(self.query_one("#ev-end", Input).value)
        if start_t is None or end_t is None:
            raise ValueError("times are like 9:30 or 14")
        # Over several days: from the start time on the first to the end time on the last.
        start, end = datetime.combine(first, start_t), datetime.combine(last, end_t)
        if end <= start:
            raise ValueError("the end must be after the start")
        return {
            "subject": subject,
            "start": start,
            "end": end,
            "location": location,
            "is_all_day": False,
        }

    def action_create(self, teams: bool = False) -> None:
        try:
            values = self.values()
        except ValueError as e:
            self.app.bell()
            self.app.notify(f"Can't create the event: {e}", severity="warning")
            return
        self.post_message(self.TeamsRequested(values) if teams else self.Submitted(values))

    def action_teams(self) -> None:
        self.action_create(teams=True)

    def action_close(self) -> None:
        if self.query_one(DatePicker).clear_range():  # Esc first ends a selection of days
            return
        self.post_message(self.Closed())
