"""
A calendar event in full (Enter / o in the calendar): when and where, who
organised it, who's invited and how they answered, the rooms, and the
description. Opens at once with what the agenda already knows; the rest
is fetched in the background and filled in.
"""

from __future__ import annotations

from datetime import timedelta

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Static

from . import teams
from .ews_client import EventDetail, EventSummary, MeetingInfo
from .links import LinkPickerScreen, extract_links, open_link

# Exchange's response types -> (mark, word, theme colour variable)
RESPONSES = {
    "Accept": ("✓", "accepted", "success"),
    "Organizer": ("★", "organizer", "accent"),
    "Tentative": ("~", "tentative", "warning"),
    "Decline": ("✗", "declined", "error"),
    "NoResponseReceived": ("?", "no answer", "tux-dim"),
    "Unknown": ("?", "no answer", "tux-dim"),
}
LABEL_WIDTH = 11
# A list of attendees (or rooms) longer than this is folded to its first
# PEOPLE_FOLDED until `a`; a little slack, so it never hides just one or two.
FOLD_PEOPLE_ABOVE = 8
PEOPLE_FOLDED = 6


def format_duration(delta: timedelta) -> str:
    """Write a length of time the way people say it.

    Parameters
    ----------
    delta : timedelta
        The length of time.

    Returns
    -------
    str
        E.g. "15 min", "1 h", "1 h 30 min", "2 days".
    """
    minutes = int(delta.total_seconds() // 60)
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    parts = []
    if days:
        parts.append(f"{days} day{'s' if days != 1 else ''}")
    if hours:
        parts.append(f"{hours} h")
    if minutes:
        parts.append(f"{minutes} min")
    return " ".join(parts) or "0 min"


def format_event_when(ev: EventSummary) -> str:
    """Describe when an event is, with its length.

    Parameters
    ----------
    ev : EventSummary
        The event (local, naive datetimes).

    Returns
    -------
    str
        E.g. "Fri 2026-11-28 · 15:00–16:00 (1 h)", "Mon 2026-09-28 · all day",
        "Mon 2026-09-28 – Tue 2026-09-29 · all day (2 days)".
    """
    day = "%a %Y-%m-%d"
    if ev.is_all_day:
        last = ev.end - timedelta(days=1)  # Exchange's all-day end is the next midnight
        if last.date() <= ev.start.date():
            return f"{ev.start:{day}} · all day"
        return f"{ev.start:{day}} – {last:{day}} · all day ({format_duration(ev.end - ev.start)})"
    length = format_duration(ev.end - ev.start)
    if ev.end.date() == ev.start.date():
        return f"{ev.start:{day}} · {ev.start:%H:%M}–{ev.end:%H:%M} ({length})"
    return f"{ev.start:{day} %H:%M} – {ev.end:{day} %H:%M} ({length})"


def format_person(address: str, names: dict[str, str]) -> str:
    """Return "Name <address>" when the name is known, else the address.

    Parameters
    ----------
    address : str
        The email address.
    names : dict[str, str]
        Address -> display name.

    Returns
    -------
    str
        How to show the person.
    """
    name = names.get(address)
    return f"{name} <{address}>" if name else address


def summarize_responses(addresses: list[str], responses: dict[str, str]) -> str:
    """Count the answers, e.g. "2 accepted · 1 declined · 1 no answer".

    Parameters
    ----------
    addresses : list[str]
        The people to count.
    responses : dict[str, str]
        Address -> Exchange's response type.

    Returns
    -------
    str
        The counts in a fixed order, the ones that are zero left out.
    """
    counts: dict[str, int] = {}
    for address in addresses:
        word = RESPONSES.get(responses.get(address, "Unknown"), RESPONSES["Unknown"])[1]
        counts[word] = counts.get(word, 0) + 1
    order = ["organizer", "accepted", "tentative", "declined", "no answer"]
    return " · ".join(f"{counts[w]} {w}" for w in order if counts.get(w))


def can_answer(detail: EventDetail) -> bool:
    """Tell whether you can accept / decline an event: a meeting someone
    else organised (not your own, not a plain appointment).

    Parameters
    ----------
    detail : EventDetail
        The event in full.

    Returns
    -------
    bool
        True if `i` can answer it.
    """
    return detail.is_meeting and detail.my_response != "Organizer"


def build_meeting_info(detail: EventDetail) -> MeetingInfo:
    """Describe the event the way an invite in the mail is described, for
    the answer screen.

    Parameters
    ----------
    detail : EventDetail
        The event in full.

    Returns
    -------
    MeetingInfo
        The meeting, with your current answer.
    """
    return MeetingInfo(
        kind="invite",
        start=detail.start,
        end=detail.end,
        is_all_day=detail.is_all_day,
        location=detail.location,
        organizer=detail.organizer,
        my_response=detail.my_response or "Unknown",
        calendar_item_id=detail.id,
        allows_new_time=detail.allows_new_time,
    )


def render_event_detail(
    ev: EventSummary,
    colors: dict[str, str],
    *,
    loading: bool = False,
    error: str = "",
    all_people: bool = False,
) -> Text:
    """Lay out an event for the details popup.

    Parameters
    ----------
    ev : EventSummary
        The event; an EventDetail adds people, rooms and the description.
    colors : dict[str, str]
        The theme's colour variables.
    loading : bool
        True while the rest of the event is being fetched.
    error : str
        Why fetching the rest failed, if it did.
    all_people : bool
        Whether long attendee / room lists are shown in full; otherwise
        a list of more than FOLD_PEOPLE_ABOVE shows its first
        PEOPLE_FOLDED and how many more (`a` shows them all).

    Returns
    -------
    Text
        The popup's content.
    """
    dim, fg = colors.get("tux-dim", "grey50"), colors.get("foreground", "white")
    out = Text()
    out.append(f"{ev.subject}\n", style=f"bold {colors.get('accent', 'cyan')}")
    out.append(f"{format_event_when(ev)}\n\n", style=fg)

    def field_line(label: str, value: str, style: str = fg) -> None:
        out.append(f"{label:<{LABEL_WIDTH}}", style=dim)
        out.append(f"{value}\n", style=style)

    detail = ev if isinstance(ev, EventDetail) else None
    if ev.location:
        field_line("Where", ev.location)
    if ev.organizer:
        organizer = format_person(ev.organizer, detail.names) if detail else ev.organizer
        field_line("Organizer", organizer)
    field_line("Show as", ev.show_as)
    if detail and can_answer(detail):
        mark, word, color = RESPONSES.get(detail.my_response, RESPONSES["Unknown"])
        out.append(f"{'You':<{LABEL_WIDTH}}", style=dim)
        out.append(f"{mark} {word}", style=colors.get(color, fg))
        out.append(
            "  i to change\n"
            if detail.my_response not in ("Unknown", "NoResponseReceived", "")
            else "  i to answer\n",
            style=dim,
        )
    if detail and teams.find_join_link(f"{detail.body_text}\n{detail.location}"):
        field_line("Teams", "T joins the meeting", colors.get("accent", fg))

    if error:
        out.append(
            f"\nCouldn't load the rest of the event: {error}\n", style=colors.get("error", "red")
        )
        return out
    if detail is None:
        if loading:
            out.append("\nLoading attendees and description…\n", style=dim)
        return out

    def people(title: str, addresses: list[str]) -> None:
        if not addresses:
            return
        out.append(f"\n{title} ({len(addresses)})", style=f"bold {fg}")
        out.append(f"  {summarize_responses(addresses, detail.responses)}\n", style=dim)
        foldable = len(addresses) > FOLD_PEOPLE_ABOVE
        shown = addresses if all_people or not foldable else addresses[:PEOPLE_FOLDED]
        for address in shown:
            mark, word, color = RESPONSES.get(
                detail.responses.get(address, "Unknown"), RESPONSES["Unknown"]
            )
            out.append(f"  {mark} ", style=colors.get(color, fg))
            out.append(format_person(address, detail.names), style=fg)
            if address in detail.optional_attendees:
                out.append("  optional", style=dim)
            out.append("\n")
        if len(shown) < len(addresses):
            out.append(f"  … {len(addresses) - len(shown)} more · a shows all\n", style=dim)
        elif foldable:
            out.append("  a shows fewer\n", style=dim)

    people("Attendees", detail.attendees)
    people("Rooms", detail.resources)
    out.append("\nDescription\n", style=f"bold {fg}")
    body = detail.body_text.strip()
    out.append(f"{body}\n" if body else "(none)\n", style=fg if body else dim)
    return out


class EventDetailScreen(ModalScreen[tuple[str, EventSummary] | None]):
    """The event in a popup. j/k, Ctrl+d/u scroll; U picks a link from the
    description to open; Y copies the description; a shows a long
    attendee list in full (or folds it again); i answers the meeting
    (accept / tentative / decline; the app does it and refreshes the
    popup); T and d close it to join in Teams / delete (the app does
    those: dismisses with ("teams" | "delete", the event)); Esc, q or h
    close.
    """

    class AnswerRequested(Message):
        """i: answer (or change your answer to) the meeting shown."""

        def __init__(self, popup: EventDetailScreen, detail: EventDetail) -> None:
            self.popup = popup
            self.detail = detail
            super().__init__()

    BINDINGS = [
        Binding("escape,q,h", "close", "Close"),
        Binding("j,down", "scroll(1)", show=False),
        Binding("k,up", "scroll(-1)", show=False),
        Binding("ctrl+d,space", "scroll(10)", show=False),
        Binding("ctrl+u", "scroll(-10)", show=False),
        Binding("g", "scroll_home", show=False),
        Binding("G", "scroll_end", show=False),
        Binding("T", "finish('teams')", "Teams"),
        Binding("d", "finish('delete')", "Delete"),
        Binding("U", "links", "Links"),
        Binding("i", "answer", "Answer"),
        Binding("Y", "copy_description", "Copy description"),
        Binding("a", "toggle_people", "All attendees"),
    ]

    DEFAULT_CSS = """
    EventDetailScreen {
        align: center middle;
    }
    #event-box {
        width: 90%;
        max-width: 110;
        height: auto;
        max-height: 90%;
        border: round $border;
        border-title-align: left;
        border-subtitle-align: right;
        border-subtitle-color: $tux-dim;
        background: $panel;
        padding: 0 1;
    }
    #event-scroll {
        height: auto;
        max-height: 100%;
    }
    #event-text {
        height: auto;
    }
    """

    def __init__(self, event: EventSummary) -> None:
        super().__init__()
        self.event = event
        self._loading = not isinstance(event, EventDetail)
        self._error = ""
        self.all_people = False  # a: long attendee lists in full

    def compose(self) -> ComposeResult:
        with Vertical(id="event-box"):
            with VerticalScroll(id="event-scroll"):
                yield Static(id="event-text")

    def on_mount(self) -> None:
        box = self.query_one("#event-box")
        box.border_title = " Event "
        box.border_subtitle = (
            " Esc close · j/k scroll · i answer · T Teams · U links · Y copy · d delete "
        )
        self._render_event()

    def _render_event(self) -> None:
        text = render_event_detail(
            self.event,
            self.app.get_css_variables(),
            loading=self._loading,
            error=self._error,
            all_people=self.all_people,
        )
        self.query_one("#event-text", Static).update(text)

    def action_toggle_people(self) -> None:
        """a: show a long attendee list in full, or fold it again."""
        self.all_people = not self.all_people
        self._render_event()

    def set_detail(self, detail: EventDetail) -> None:
        """The rest of the event is back: show it (if still open).

        Parameters
        ----------
        detail : EventDetail
            The event in full.
        """
        if not self.is_attached or detail.id != self.event.id:
            return
        self.event, self._loading = detail, False
        self._render_event()

    def set_error(self, message: str) -> None:
        """Fetching the rest of the event failed: say so (if still open).

        Parameters
        ----------
        message : str
            What went wrong.
        """
        if not self.is_attached:
            return
        self._loading, self._error = False, message
        self._render_event()

    def action_scroll(self, lines: int) -> None:
        self.query_one("#event-scroll", VerticalScroll).scroll_relative(y=lines, animate=False)

    def action_scroll_home(self) -> None:
        self.query_one("#event-scroll", VerticalScroll).scroll_home(animate=False)

    def action_scroll_end(self) -> None:
        self.query_one("#event-scroll", VerticalScroll).scroll_end(animate=False)

    def action_close(self) -> None:
        self.dismiss(None)

    def action_finish(self, what: str) -> None:
        self.dismiss((what, self.event))

    def _description(self) -> str | None:
        """The description, or None (with a notice) while it's still loading."""
        if not isinstance(self.event, EventDetail):
            self.notify("Still loading the event", severity="warning", timeout=2)
            return None
        return self.event.body_text

    def action_answer(self) -> None:
        if not isinstance(self.event, EventDetail):
            self.notify("Still loading the event", severity="warning", timeout=2)
            return
        if self.event.my_response == "Organizer":
            self.notify("This is your own meeting: there's nothing to answer")
            return
        if not can_answer(self.event):
            self.notify("Not a meeting (no one is invited): there's nothing to answer")
            return
        self.post_message(self.AnswerRequested(self, self.event))

    def set_loading(self) -> None:
        """Show that the event is being fetched again (after answering it)."""
        if not self.is_attached:
            return
        self._loading = True
        self._render_event()

    def action_links(self) -> None:
        text = self._description()
        if text is None:
            return
        links = extract_links(f"{text}\n{self.event.location}")
        if not links:
            self.notify("No links in this event")
            return

        def _open(url: str | None) -> None:
            if url is None:
                return
            try:
                open_link(url)
            except Exception as e:  # noqa: BLE001
                self.notify(f"Couldn't open the link: {e}", severity="error", timeout=10)
                return
            self.notify(f"Opening {url}", timeout=3)

        self.app.push_screen(LinkPickerScreen(self.event.subject, links), _open)

    def action_copy_description(self) -> None:
        text = self._description()
        if text is None:
            return
        if not text.strip():
            self.notify("This event has no description", timeout=2)
            return
        self.app.copy_to_clipboard(text)
        self.notify(f"Copied {len(text)} character{'' if len(text) == 1 else 's'}", timeout=1.5)
