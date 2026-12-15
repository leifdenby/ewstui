"""`ewstui calendar invite`: add people and rooms to an event already in
your calendar, or to its whole series, e.g. after Outlook made it a Teams
meeting (which ewstui itself can't).

As in ``calendar add``, everything up to the Exchange calls is pure: the
options are checked into an `InviteSpec` (``build_invite_spec``), the
event is found by subject and start (``find_target_event``), and what to
add is worked out against who is on it already (``plan_invite``). Only
``CalendarClient.get_invite_target`` / ``add_to_event`` (and the room
search) talk to Exchange.

Safe by default: the people and rooms are only added to the event. They
are sent the invitation (and a room is only booked) with
``send_invites``; then only those added get it, not everyone already
invited.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from .cli_calendar_add import (
    EventSpecError,
    _put_in_timezone,
    _to_naive_local,
    check_email_address,
    parse_when,
    resolve_timezone,
)
from .ews_client import EventSummary, InviteTarget, Room


@dataclass
class InviteSpec:
    """What to add to which event, checked.

    ``start`` is tz-aware for a timed event; a `date` for an all-day one.
    ``rooms`` are as given: addresses or (parts of) room names.
    """

    subject: str
    start: datetime | date
    required: list[str] = field(default_factory=list)
    optional: list[str] = field(default_factory=list)
    rooms: list[str] = field(default_factory=list)
    location: str | None = None
    send_invites: bool = False


@dataclass
class InvitePlan:
    """What ``calendar invite`` will change on the event."""

    required: list[str] = field(default_factory=list)  # new required attendees
    optional: list[str] = field(default_factory=list)  # new optional attendees
    rooms: list[Room] = field(default_factory=list)  # new rooms
    already: list[str] = field(default_factory=list)  # given, but on the event already
    location: str | None = None  # new location; None: unchanged

    @property
    def is_empty(self) -> bool:
        """True when there is nothing to change."""
        return not (self.required or self.optional or self.rooms or self.location is not None)


def build_invite_spec(
    subject: str,
    start: str,
    timezone_name: str | None = None,
    attendees: list[str] | None = None,
    optional_attendees: list[str] | None = None,
    rooms: list[str] | None = None,
    location: str | None = None,
    send_invites: bool = False,
) -> InviteSpec:
    """Check the ``calendar invite`` options.

    Parameters
    ----------
    subject : str
        The event's title (any case).
    start : str
        Its start as ``calendar add`` takes it: a date-time, or a date
        for an all-day event. For a series, the start of any occurrence
        (e.g. the first).
    timezone_name : str or None
        IANA timezone of `start`; None for this computer's.
    attendees, optional_attendees : list[str] or None
        Addresses to add as required / optional attendees.
    rooms : list[str] or None
        Rooms to add: addresses or names to search for.
    location : str or None
        A new location for the event.
    send_invites : bool
        Send those added the invitation.

    Returns
    -------
    InviteSpec

    Raises
    ------
    EventSpecError
        On anything that can't be done.
    """
    subject = " ".join(subject.split())
    if not subject:
        raise EventSpecError("--subject: give the event's subject")
    tz = resolve_timezone(timezone_name)
    when = parse_when(start, "--start")
    if isinstance(when, datetime):
        when = _put_in_timezone(when, tz)
    required = list(dict.fromkeys(check_email_address(a) for a in attendees or []))
    optional = list(dict.fromkeys(check_email_address(a) for a in optional_attendees or []))
    both = {a.casefold() for a in required} & {a.casefold() for a in optional}
    if both:
        raise EventSpecError(
            f"{', '.join(sorted(both))}: both --attendee and --optional-attendee; pick one"
        )
    room_names = list(dict.fromkeys(r.strip() for r in rooms or [] if r.strip()))
    if location is not None:
        location = location.strip()
    if not (required or optional or room_names or location is not None):
        raise EventSpecError(
            "nothing to add: give --attendee, --optional-attendee, --room or --location"
        )
    if send_invites and not (required or optional or room_names):
        raise EventSpecError("--send-invites goes with --attendee, --optional-attendee or --room")
    return InviteSpec(
        subject=subject,
        start=when,
        required=required,
        optional=optional,
        rooms=room_names,
        location=location,
        send_invites=send_invites,
    )


def find_target_event(client: object, spec: InviteSpec) -> EventSummary:
    """Find the event to change: the one with the spec's subject and start.

    Parameters
    ----------
    client : CalendarClient or DemoCalendarClient
        The calendar.
    spec : InviteSpec
        From ``build_invite_spec``.

    Returns
    -------
    EventSummary
        The event (for a series, the occurrence at that start).

    Raises
    ------
    EventSpecError
        If there is none, or more than one.
    """
    if isinstance(spec.start, datetime):
        local_start = _to_naive_local(spec.start)
        day = datetime.combine(local_start.date(), time.min)
    else:
        local_start = None
        day = datetime.combine(spec.start, time.min)
    wanted = spec.subject.casefold()
    matches = []
    for event in client.list_events(day, day + timedelta(days=1)):
        if " ".join(event.subject.split()).casefold() != wanted:
            continue
        start = _to_naive_local(event.start)
        if local_start is None:
            if event.is_all_day and start.date() == spec.start:
                matches.append(event)
        elif not event.is_all_day and start == local_start:
            matches.append(event)
    if not matches:
        raise EventSpecError(
            f"no event called {spec.subject!r} starting {format_start(spec.start)} in your calendar"
        )
    if len(matches) > 1:
        raise EventSpecError(
            f"{len(matches)} events called {spec.subject!r} start {format_start(spec.start)}; "
            "can't tell which to change"
        )
    return matches[0]


def format_start(start: datetime | date) -> str:
    """Show an event's start, for messages.

    Parameters
    ----------
    start : datetime or date
        Tz-aware date-time, or a day.

    Returns
    -------
    str
    """
    if isinstance(start, datetime):
        return f"{start:%Y-%m-%d %H:%M}"
    return f"{start} (all day)"


def resolve_rooms(client: object, rooms: list[str]) -> list[Room]:
    """Look up the rooms given to ``--room``.

    An address is taken as it is (with its name if the room search knows
    it); a name must match exactly one room in the organisation's room
    lists (or, if there are none, one directory entry).

    Parameters
    ----------
    client : CalendarClient or DemoCalendarClient
        Has ``search_rooms``.
    rooms : list[str]
        As given.

    Returns
    -------
    list[Room]

    Raises
    ------
    EventSpecError
        If a name matches no room, or several.
    """
    found = []
    for value in rooms:
        matches = client.search_rooms(value)
        if "@" in value:
            address = check_email_address(value)
            same = [m.room for m in matches if m.room.email.casefold() == address.casefold()]
            found.append(same[0] if same else Room(name=address, email=address))
            continue
        listed = [m.room for m in matches if m.source == "room list"]
        candidates = listed or [m.room for m in matches]
        exact = [r for r in candidates if r.name.casefold() == value.casefold()]
        if len(exact) == 1:
            candidates = exact
        if not candidates:
            raise EventSpecError(f"--room: no room matches {value!r}")
        if len(candidates) > 1:
            names = "; ".join(f"{r.name} <{r.email}>" for r in candidates[:8])
            raise EventSpecError(
                f"--room: {value!r} matches {len(candidates)} rooms ({names}); "
                "give more of the name, or the address"
            )
        found.append(candidates[0])
    return found


def plan_invite(target: InviteTarget, spec: InviteSpec, rooms: list[Room]) -> InvitePlan:
    """Work out what to add: those given who aren't on the event already.

    The location is set when ``--location`` is given, or, when rooms are
    added to an event without a location, to the rooms' names.

    Parameters
    ----------
    target : InviteTarget
        The event (or series) as it is.
    spec : InviteSpec
        What was asked for.
    rooms : list[Room]
        The rooms, from ``resolve_rooms``.

    Returns
    -------
    InvitePlan
    """
    on_event = {a.casefold() for a in [*target.required, *target.optional, *target.resources]}
    plan = InvitePlan()
    for address in [*spec.required, *spec.optional, *(r.email for r in rooms)]:
        if address.casefold() in on_event:
            plan.already.append(address)
    plan.required = [a for a in spec.required if a.casefold() not in on_event]
    plan.optional = [a for a in spec.optional if a.casefold() not in on_event]
    seen = set()
    for room in rooms:
        key = room.email.casefold()
        if key not in on_event and key not in seen:
            plan.rooms.append(room)
            seen.add(key)
    if spec.location is not None:
        if spec.location != target.location:
            plan.location = spec.location
    elif plan.rooms and not target.location.strip():
        plan.location = "; ".join(r.name for r in plan.rooms)
    return plan


def format_plan_lines(target: InviteTarget, plan: InvitePlan, send_invites: bool) -> list[str]:
    """Describe the change, one detail per line (for ``--dry-run`` and the
    confirmation).

    Parameters
    ----------
    target : InviteTarget
        The event (or series).
    plan : InvitePlan
        What is added.
    send_invites : bool
        Whether those added get the invitation.

    Returns
    -------
    list[str]
    """
    kind = "series starting" if target.is_series else "event at"
    teams = ", Teams meeting" if target.is_online_meeting else ""
    lines = [f"{target.subject} ({kind} {target.start:%Y-%m-%d %H:%M}{teams})"]
    on_now = len(target.required) + len(target.optional)
    lines.append(
        f"  On it now: {on_now} attendee(s), {len(target.resources)} room(s)"
        + (f", location {target.location!r}" if target.location else "")
    )
    if plan.required:
        lines.append(f"  Add required ({len(plan.required)}): {', '.join(plan.required)}")
    if plan.optional:
        lines.append(f"  Add optional ({len(plan.optional)}): {', '.join(plan.optional)}")
    if plan.rooms:
        rooms = ", ".join(f"{r.name} <{r.email}>" for r in plan.rooms)
        lines.append(f"  Add room(s): {rooms}")
    if plan.location is not None:
        lines.append(f"  Location: {target.location!r} -> {plan.location!r}")
    if plan.already:
        lines.append(f"  Already on it (left as is): {', '.join(plan.already)}")
    if plan.required or plan.optional or plan.rooms:
        if send_invites:
            lines.append(
                "  Invitations: sent to those added only (rooms answer by accepting or declining)"
            )
        else:
            lines.append(
                "  Invitations: not sent (--send-invites to send; a room is only booked once it gets one)"
            )
    if plan.location is not None and send_invites and on_now:
        lines.append("  Note: the new location also sends an update to those already invited")
    return lines


def apply_invite(client: object, event_id: str, plan: InvitePlan, send_invites: bool) -> None:
    """Make the change (the one network call that writes).

    Parameters
    ----------
    client : CalendarClient or DemoCalendarClient
        The calendar.
    event_id : str
        The event, from ``find_target_event``.
    plan : InvitePlan
        From ``plan_invite``.
    send_invites : bool
        Send those added the invitation.
    """
    client.add_to_event(
        event_id,
        required=plan.required,
        optional=plan.optional,
        resources=[r.email for r in plan.rooms],
        location=plan.location,
        send_invitations=send_invites,
    )


def build_plan_record(target: InviteTarget, plan: InvitePlan, event_id: str, done: bool) -> dict:
    """Build the ``--json`` record of the change.

    Parameters
    ----------
    target : InviteTarget
        The event (or series).
    plan : InvitePlan
        What is (or would be) added.
    event_id : str
        The event's id.
    done : bool
        False for ``--dry-run``.

    Returns
    -------
    dict
    """
    return {
        "id": event_id,
        "subject": target.subject,
        "start": target.start.isoformat(),
        "is_series": target.is_series,
        "is_online_meeting": target.is_online_meeting,
        "added_required": plan.required,
        "added_optional": plan.optional,
        "added_rooms": [{"name": r.name, "email": r.email} for r in plan.rooms],
        "already_on_event": plan.already,
        "location": plan.location,
        "done": done,
    }
