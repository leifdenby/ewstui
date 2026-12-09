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
Everyone on the email (its sender, To and Cc, without you) is in the
invite field to start with: Ctrl+S then makes it a meeting and sends them
invitations. Empty the field for an event in your calendar only. Ctrl+R
opens the room finder for the chosen day, with them as attendees; the room
(and time) picked there is booked with the meeting.

The event's notes (the invite's text): for a meeting a short "Re: <the
email's subject>", for an event in your calendar only the whole email.
Ctrl+E edits them (a vim text box, as for writing an email); once edited,
your text is used either way.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Checkbox, Input, Label, Static

from .dates import find_date_ranges, find_dates, find_time_range, parse_date
from .ews_client import MeetingInfo
from .invites import COLORS, day_strip, find_clashing_events, format_clash
from .recipients import parse_recipients, reply_recipients
from .widgets.date_picker import DatePicker
from .widgets.message_header import LABEL_WIDTH
from .widgets.vim_text_area import VimTextArea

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


def meeting_notes(email_subject: str) -> str:
    """The notes a meeting made from an email starts with: "Re: <subject>"
    (one Re:, whatever the email's subject already had)."""
    subject = re.sub(rf"^\s*(?:{_REPLY_PREFIXES})+", "", email_subject, flags=re.I).strip()
    return f"Re: {subject or email_subject.strip()}"


class NotesEditor(ModalScreen[str | None]):
    """Ctrl+E in the event panel: the event's notes in a vim text box (as
    the body of an email). Dismisses with the text (Ctrl+S, :wq, :x) or
    None (:q!, or :q with nothing changed)."""

    BINDINGS = [Binding("ctrl+s", "save", "Save notes")]

    DEFAULT_CSS = """
    NotesEditor {
        align: center middle;
    }
    NotesEditor VimTextArea {
        width: 80%;
        height: 60%;
        border: round $accent;
        border-title-align: left;
        border-subtitle-align: right;
    }
    """

    def __init__(self, text: str) -> None:
        super().__init__()
        self._text = text

    def compose(self) -> ComposeResult:
        area = VimTextArea(self._text, id="notes-text")
        area.border_title = "Event notes (the invite's text)"
        area.border_subtitle = "Ctrl+S / :wq keep · :q! discard"
        yield area

    def on_mount(self) -> None:
        self.query_one(VimTextArea).focus()

    def action_save(self) -> None:
        self.dismiss(self.query_one(VimTextArea).text)

    def on_vim_text_area_command(self, event: VimTextArea.Command) -> None:
        if event.command in ("wq", "x", "wq!", "x!", "w"):
            self.action_save()
        elif event.command == "q!" or (
            event.command == "q" and self.query_one(VimTextArea).text == self._text
        ):
            self.dismiss(None)
        elif event.command == "q":
            self.app.notify("Changed — :wq keeps it, :q! throws it away", severity="warning")
        else:
            self.app.notify(f"Not a command here: :{event.command} (:wq, :q!)", severity="warning")


def chain_attendees(detail, me: str) -> list[str]:
    """Everyone on the email: its sender, To and Cc, without you, each once
    (who a reply-all would go to).

    Parameters
    ----------
    detail : MessageDetail
        The email.
    me : str
        Your address ("" if not known).

    Returns
    -------
    list of str
        The addresses, in order.
    """
    to, cc = reply_recipients(detail, reply_all=True, me=me)
    mine = me.casefold()
    return [a for a in [*to, *cc] if "@" in a and (not mine or a.casefold() != mine)]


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
        Binding("ctrl+r", "find_room", "Find a room"),
        # priority: an Input's own Ctrl+E (end of line) would take it otherwise
        Binding("ctrl+e", "edit_notes", "Edit the notes", priority=True),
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
    #ev-notes {
        color: $text-muted;
        max-height: 4;
        border: round $tux-dim;
        border-title-color: $tux-dim;
        padding: 0 1;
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

    class RoomRequested(Message):
        """Ctrl+R: open the room finder on `day`, for a meeting `duration`
        long with `attendees`; the app hands the pick back (set_room)."""

        def __init__(self, day: date, duration: timedelta, attendees: list[str]) -> None:
            self.day = day
            self.duration = duration
            self.attendees = attendees
            super().__init__()

    class DayChanged(Message):
        """The chosen days changed: the app looks up your calendar for them."""

        def __init__(self, first: date, last: date) -> None:
            self.first = first
            self.last = last
            super().__init__()

    def __init__(self, detail, today: date | None = None, me: str = "", **kwargs) -> None:
        super().__init__(id="event-panel", **kwargs)
        self.detail = detail
        self.attendees = chain_attendees(detail, me)  # invited to start with
        self.rooms: list = []  # picked with Ctrl+R: booked with the meeting
        self._room_text = ""  # the location the room pick filled in
        self._notes: str | None = None  # edited with Ctrl+E; None: the default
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
        self._update_keys()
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
        yield self._titled(
            Input(placeholder="optional · Ctrl+R find a room", id="ev-location"), "location"
        )
        yield self._titled(
            Input(
                value=", ".join(self.attendees),
                placeholder="addresses, comma-separated (empty: no invitations)",
                id="ev-attendees",
            ),
            "invite",
        )
        yield self._titled(Static(id="ev-notes", markup=False), "notes · Ctrl+E edit")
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
        self._show_notes()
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
        elif event.input.id == "ev-attendees":
            self._update_keys()
            self._show_notes()
        elif event.input.id == "ev-location" and self.rooms and event.value != self._room_text:
            self.rooms, self._room_text = [], ""  # typed over the room: not booked any more

    def _invitees(self) -> list[str]:
        return parse_recipients(self.query_one("#ev-attendees", Input).value)

    def _update_keys(self) -> None:
        """The keys under the panel; Ctrl+S says whether it sends invitations."""
        n = len(self._invitees()) if self.is_mounted else len(self.attendees)
        create = f"Ctrl+S invite {n}" if n else "Ctrl+S create"
        self.border_subtitle = f"{create} · Ctrl+R room · Ctrl+E notes · Esc close"

    def notes(self) -> str | None:
        """The event's notes: yours once edited; otherwise "Re: <subject>"
        for a meeting, and None (the app puts in the whole email) for an
        event in your calendar only."""
        if self._notes is not None:
            return self._notes
        if self._invitees() or self.rooms:
            return meeting_notes(self.detail.subject)
        return None

    def _show_notes(self) -> None:
        if not self.is_mounted:
            return
        notes = self.notes()
        self.query_one("#ev-notes", Static).update(
            "(the email's text — your calendar only)" if notes is None else notes or "(none)"
        )

    def action_edit_notes(self) -> None:
        notes = self.notes()
        start = notes if notes is not None else (self.detail.body_text or "")

        def _edited(text: str | None) -> None:
            if text is not None:
                self._notes = text.strip()
                self._show_notes()

        self.app.push_screen(NotesEditor(start), _edited)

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
        attendees = self._invitees()
        bad = [a for a in attendees if "@" not in a]
        if bad:
            raise ValueError(f"{bad[0]!r} isn't an email address")
        people = {"attendees": attendees, "rooms": list(self.rooms), "notes": self.notes()}
        if self.query_one("#ev-allday", Checkbox).value:
            return {
                "subject": subject,
                "start": datetime.combine(first, time.min),
                "end": datetime.combine(last + timedelta(days=1), time.min),
                "location": location,
                "is_all_day": True,
                **people,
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
            **people,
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

    def action_find_room(self) -> None:
        try:
            values = self.values()
        except ValueError:
            values = None
        timed = values is not None and not values["is_all_day"]
        day = values["start"].date() if timed else self.query_one(DatePicker).days[0]
        duration = values["end"] - values["start"] if timed else timedelta(hours=1)
        if duration > timedelta(hours=8):  # over several days: one day's worth
            duration = timedelta(hours=1)
        self.post_message(self.RoomRequested(day, duration, self._invitees()))

    def set_room(self, rooms: list, start: datetime, end: datetime, attendees: list[str]) -> None:
        """The room finder's pick: the room(s) go in the location (and are
        booked with the meeting), its day and times replace the panel's,
        and its attendees (perhaps added to or taken off there) the invite
        field.

        Parameters
        ----------
        rooms : list of Room
            The room(s) picked.
        start, end : datetime
            The slot picked.
        attendees : list of str
            The attendees in the room finder, without you.
        """
        picker = self.query_one(DatePicker)
        picker.clear_range()
        picker.value = start.date()
        self.query_one("#ev-allday", Checkbox).value = False
        self.query_one("#ev-start", Input).value = f"{start:%H:%M}"
        self.query_one("#ev-end", Input).value = f"{end:%H:%M}"
        self.rooms = list(rooms)
        self._room_text = ", ".join(r.name for r in rooms)
        self.query_one("#ev-location", Input).value = self._room_text
        self.query_one("#ev-attendees", Input).value = ", ".join(attendees)
        self._update_times_enabled()
        self._show_notes()
        self._draw_day()

    def action_close(self) -> None:
        if self.query_one(DatePicker).clear_range():  # Esc first ends a selection of days
            return
        self.post_message(self.Closed())
