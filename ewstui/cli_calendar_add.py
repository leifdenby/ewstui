"""`ewstui calendar add`: create an event in your calendar from the command
line (e.g. for a script or an AI assistant).

Everything up to the Exchange call is pure: the options are checked and
turned into an `EventSpec` (``build_event_spec``), and that into the
fields of an exchangelib ``CalendarItem`` (``build_calendar_item_fields``),
so both can be tested without a server. Only ``save_event`` talks to the
calendar (``save_new_event``, on the live and the demo client alike).

Safe by default, like ``ewstui draft``: the event is only saved to your
calendar. Attendees are added to it, but invited only with
``send_invites``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from .ews_client import EventSummary

# Option value -> Exchange's spelling.
SENSITIVITIES = {
    "normal": "Normal",
    "personal": "Personal",
    "private": "Private",
    "confidential": "Confidential",
}
SHOW_AS = {"free": "Free", "tentative": "Tentative", "busy": "Busy", "oof": "OOF"}

_EMAIL = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+$")


class EventSpecError(Exception):
    """The options don't make an event that can be created."""


@dataclass
class EventSpec:
    """The event to create, checked and with its times resolved.

    ``start`` / ``end`` are tz-aware, in ``timezone``, and ``end`` is
    exclusive as Exchange has it: for an all-day event, midnight after
    its last day.
    """

    subject: str
    start: datetime
    end: datetime
    is_all_day: bool
    timezone: object  # exchangelib EWSTimeZone
    location: str = ""
    body: str = ""
    attendees: list[str] = field(default_factory=list)
    sensitivity: str = "Normal"
    show_as: str = "Busy"
    reminder_minutes: int | None = None
    categories: list[str] = field(default_factory=list)
    send_invites: bool = False


def parse_when(value: str, option: str) -> date | datetime:
    """Read an ISO 8601 date or date-time as given on the command line.

    Parameters
    ----------
    value : str
        ``YYYY-MM-DD`` (a day), or ``YYYY-MM-DDTHH:MM[:SS]`` (``T`` or a
        space), optionally with a UTC offset (``+02:00``, ``Z``).
    option : str
        The option's name (``--start``), for the error message.

    Returns
    -------
    date or datetime
        A `date` for a date-only value, else a `datetime` (naive unless
        an offset was given).

    Raises
    ------
    EventSpecError
        If it is neither.
    """
    text = value.strip()
    try:
        if len(text) == 10:
            return date.fromisoformat(text)
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        return datetime.fromisoformat(text)
    except ValueError:
        raise EventSpecError(
            f"{option}: expected a date (YYYY-MM-DD) or date-time (YYYY-MM-DDTHH:MM), not {value!r}"
        ) from None


def resolve_timezone(name: str | None) -> object:
    """Look up the timezone the event's times are in.

    Parameters
    ----------
    name : str or None
        An IANA name such as ``Europe/Copenhagen``; None (or "") for this
        computer's own timezone.

    Returns
    -------
    exchangelib.EWSTimeZone
        The timezone, which Exchange also knows by its Windows name.

    Raises
    ------
    EventSpecError
        If the name is unknown (to the system or to Exchange).
    """
    from exchangelib import EWSTimeZone

    if not name:
        return EWSTimeZone.localzone()
    try:
        return EWSTimeZone(name)
    except Exception:  # noqa: BLE001 - zoneinfo's and exchangelib's "unknown" errors alike
        raise EventSpecError(
            f"--timezone: unknown timezone {name!r} (use an IANA name, e.g. Europe/Copenhagen)"
        ) from None


def check_email_address(address: str) -> str:
    """Check that an attendee's address looks like an email address.

    Parameters
    ----------
    address : str
        As given to ``--attendee``.

    Returns
    -------
    str
        The address without surrounding spaces.

    Raises
    ------
    EventSpecError
        If it isn't ``name@domain.tld``.
    """
    address = address.strip()
    if not _EMAIL.match(address):
        raise EventSpecError(f"--attendee: {address!r} is not an email address")
    return address


def build_event_spec(
    subject: str,
    start: str,
    end: str | None = None,
    all_day: bool = False,
    timezone_name: str | None = None,
    location: str = "",
    body: str = "",
    attendees: list[str] | None = None,
    sensitivity: str = "normal",
    show_as: str = "busy",
    reminder_minutes: int | None = None,
    categories: list[str] | None = None,
    send_invites: bool = False,
) -> EventSpec:
    """Check the ``calendar add`` options and resolve the event's times.

    A date-only `start` makes an all-day event (as does `all_day`, which
    then needs dates); its `end` is the last day, inclusive, and defaults
    to `start`'s day. A timed event's `end` defaults to an hour after
    `start`. Times without an offset are taken to be in the timezone;
    times with one are converted to it.

    Parameters
    ----------
    subject : str
        The event's title.
    start, end : str
        ISO 8601 dates or date-times, both of the same kind.
    all_day : bool
        Make it an all-day event (implied by date-only values).
    timezone_name : str or None
        IANA timezone name; None for this computer's.
    location, body : str
        Where, and the event's notes (Markdown).
    attendees : list[str] or None
        Addresses to add to the event.
    sensitivity : str
        A key of ``SENSITIVITIES``.
    show_as : str
        A key of ``SHOW_AS``.
    reminder_minutes : int or None
        Remind this many minutes before; None for no reminder.
    categories : list[str] or None
        Outlook categories.
    send_invites : bool
        Send the attendees invitations (needs attendees).

    Returns
    -------
    EventSpec

    Raises
    ------
    EventSpecError
        On anything that can't make a sensible event.
    """
    subject = " ".join(subject.split())
    if not subject:
        raise EventSpecError("--subject: the event needs a subject")
    tz = resolve_timezone(timezone_name)
    first = parse_when(start, "--start")
    last = parse_when(end, "--end") if end is not None else None
    if last is not None and isinstance(first, datetime) != isinstance(last, datetime):
        raise EventSpecError("--start and --end must both be dates or both be date-times")
    is_all_day = all_day or not isinstance(first, datetime)
    if is_all_day:
        if isinstance(first, datetime):
            raise EventSpecError("--all-day takes dates (YYYY-MM-DD), not date-times")
        last = first if last is None else last
        if last < first:
            raise EventSpecError(f"--end ({last}) is before --start ({first})")
        start_at = datetime.combine(first, time.min).replace(tzinfo=tz)
        end_at = datetime.combine(last + timedelta(days=1), time.min).replace(tzinfo=tz)
    else:
        start_at = _put_in_timezone(first, tz)
        end_at = _put_in_timezone(last, tz) if last is not None else start_at + timedelta(hours=1)
        if end_at <= start_at:
            raise EventSpecError(f"--end ({end}) is not after --start ({start})")
    if sensitivity not in SENSITIVITIES:
        raise EventSpecError(f"--sensitivity: expected one of {', '.join(SENSITIVITIES)}")
    if show_as not in SHOW_AS:
        raise EventSpecError(f"--show-as: expected one of {', '.join(SHOW_AS)}")
    if reminder_minutes is not None and reminder_minutes < 0:
        raise EventSpecError("--reminder-minutes can't be negative")
    addresses = [check_email_address(a) for a in attendees or []]
    if send_invites and not addresses:
        raise EventSpecError("--send-invites goes with --attendee (nobody to invite)")
    return EventSpec(
        subject=subject,
        start=start_at,
        end=end_at,
        is_all_day=is_all_day,
        timezone=tz,
        location=location.strip(),
        body=body.strip("\n").rstrip(),
        attendees=list(dict.fromkeys(addresses)),
        sensitivity=SENSITIVITIES[sensitivity],
        show_as=SHOW_AS[show_as],
        reminder_minutes=reminder_minutes,
        categories=[c.strip() for c in categories or [] if c.strip()],
        send_invites=send_invites,
    )


def _put_in_timezone(when: datetime, tz: object) -> datetime:
    """Return a date-time in `tz`: naive ones are taken as wall-clock time
    there, aware ones converted.

    Parameters
    ----------
    when : datetime
        As parsed from the command line.
    tz : exchangelib.EWSTimeZone
        The event's timezone.

    Returns
    -------
    datetime
        Tz-aware, in `tz`.
    """
    return when.replace(tzinfo=tz) if when.tzinfo is None else when.astimezone(tz)


def compute_last_day(spec: EventSpec) -> date:
    """Return the last day of an all-day event (its end is exclusive).

    Parameters
    ----------
    spec : EventSpec
        An all-day event.

    Returns
    -------
    date
        The day before the end's.
    """
    return (spec.end - timedelta(days=1)).date()


def build_calendar_item_fields(spec: EventSpec) -> dict:
    """Build the fields of the exchangelib ``CalendarItem`` to save.

    Start and end are always given as date-times in the event's
    timezone (midnight to midnight for an all-day event, the end
    exclusive), so exchangelib's own date handling doesn't shift them.

    Parameters
    ----------
    spec : EventSpec
        From ``build_event_spec``.

    Returns
    -------
    dict
        Keyword arguments for ``CalendarItem`` (without account and
        folder).
    """
    from exchangelib import Attendee, EWSDateTime, Mailbox

    from .ews_client import build_html_body

    fields = {
        "subject": spec.subject,
        "start": EWSDateTime.from_datetime(spec.start),
        "end": EWSDateTime.from_datetime(spec.end),
        "is_all_day": spec.is_all_day,
        "location": spec.location or None,
        "sensitivity": spec.sensitivity,
        "legacy_free_busy_status": spec.show_as,
        "reminder_is_set": spec.reminder_minutes is not None,
        "reminder_minutes_before_start": spec.reminder_minutes or 0,
    }
    if spec.body:
        fields["body"] = build_html_body(spec.body)
    if spec.categories:
        fields["categories"] = list(spec.categories)
    if spec.attendees:
        fields["required_attendees"] = [
            Attendee(mailbox=Mailbox(email_address=email), response_type="Unknown")
            for email in spec.attendees
        ]
    return fields


def format_when(spec: EventSpec) -> str:
    """Describe when the event is, for the terminal.

    Parameters
    ----------
    spec : EventSpec
        The event.

    Returns
    -------
    str
        ``2027-04-08 - 2027-04-14 (all day)`` (both days included), or
        ``2027-04-08 09:00 - 10:30 (Europe/Copenhagen)``.
    """
    if spec.is_all_day:
        first, last = spec.start.date(), compute_last_day(spec)
        days = f"{first}" if first == last else f"{first} - {last}"
        return f"{days} (all day)"
    end_format = "%H:%M" if spec.end.date() == spec.start.date() else "%Y-%m-%d %H:%M"
    return f"{spec.start:%Y-%m-%d %H:%M} - {spec.end.strftime(end_format)} ({spec.timezone.key})"


def format_event_spec_lines(spec: EventSpec) -> list[str]:
    """Describe the event, one detail per line (for ``--dry-run`` and the
    confirmation).

    Parameters
    ----------
    spec : EventSpec
        The event.

    Returns
    -------
    list[str]
        Subject first, then when, and the details that were given.
    """
    lines = [spec.subject, f"  When: {format_when(spec)}"]
    if spec.location:
        lines.append(f"  Where: {spec.location}")
    lines.append(f"  Show as: {spec.show_as}, sensitivity: {spec.sensitivity}")
    if spec.reminder_minutes is not None:
        lines.append(f"  Reminder: {spec.reminder_minutes} minutes before")
    if spec.categories:
        lines.append(f"  Categories: {', '.join(spec.categories)}")
    if spec.attendees:
        sent = "invitations sent" if spec.send_invites else "no invitations sent"
        lines.append(f"  Attendees ({sent}): {', '.join(spec.attendees)}")
    if spec.body:
        first_line = spec.body.splitlines()[0]
        more = " ..." if len(spec.body.splitlines()) > 1 else ""
        lines.append(f"  Notes: {first_line}{more}")
    return lines


def build_created_record(spec: EventSpec, item_id: str | None, organizer: str = "") -> dict:
    """Build the ``--json`` record of the created event.

    The same fields as a ``calendar --json`` listing (an all-day event's
    end is its last day, as there), plus its EWS item id.

    Parameters
    ----------
    spec : EventSpec
        The event.
    item_id : str or None
        Its EWS id (None for ``--dry-run``).
    organizer : str
        Your address, where known.

    Returns
    -------
    dict
    """
    from .cli_calendar import build_event_record

    if spec.is_all_day:
        start = datetime.combine(spec.start.date(), time.min)
        end = datetime.combine(spec.end.date(), time.min)  # exclusive, as listed by ewstui
    else:
        start, end = spec.start, spec.end
    summary = EventSummary(
        id=item_id or "",
        changekey="",
        subject=spec.subject,
        start=start,
        end=end,
        location=spec.location,
        organizer=organizer,
        is_all_day=spec.is_all_day,
        show_as=spec.show_as,
    )
    return {**build_event_record(summary), "id": item_id}


def find_matching_events(client: object, spec: EventSpec) -> list[EventSummary]:
    """Find events already in the calendar with the same subject and start.

    Parameters
    ----------
    client : CalendarClient or DemoCalendarClient
        The calendar.
    spec : EventSpec
        The event about to be created.

    Returns
    -------
    list[EventSummary]
        Those with the same subject (any case) starting at the same time
        (on the same day, for all-day events).
    """
    local_start = _to_naive_local(spec.start)
    day = datetime.combine(local_start.date(), time.min)
    wanted = spec.subject.casefold()
    matches = []
    for event in client.list_events(day, day + timedelta(days=1)):
        if " ".join(event.subject.split()).casefold() != wanted:
            continue
        if event.is_all_day != spec.is_all_day:
            continue
        start = _to_naive_local(event.start)
        if (start.date() == spec.start.date()) if spec.is_all_day else (start == local_start):
            matches.append(event)
    return matches


def _to_naive_local(when: datetime) -> datetime:
    """Return a date-time as naive wall-clock time on this computer.

    Parameters
    ----------
    when : datetime
        Aware, or naive (taken to be local already).

    Returns
    -------
    datetime
    """
    if when.tzinfo is None:
        return when
    return datetime.fromtimestamp(when.timestamp())


def save_event(client: object, spec: EventSpec) -> str:
    """Create the event in the calendar (the one network call).

    Parameters
    ----------
    client : CalendarClient or DemoCalendarClient
        The calendar.
    spec : EventSpec
        From ``build_event_spec``.

    Returns
    -------
    str
        The new event's EWS item id.
    """
    return client.save_new_event(
        build_calendar_item_fields(spec), send_invitations=spec.send_invites
    )
