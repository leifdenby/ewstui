"""`ewstui calendar invite`: add people and rooms to an event (or series)."""

from __future__ import annotations

import json
from datetime import date, datetime

import pytest
from exchangelib.items import SEND_TO_CHANGED_AND_SAVE_COPY, SEND_TO_NONE

from ewstui import cli_calendar_add as add
from ewstui import cli_calendar_invite as inv
from ewstui.__main__ import main
from ewstui.demo_backend import DemoCalendarClient
from ewstui.ews_client import CalendarClient, InviteTarget, Room

CPH = "Europe/Copenhagen"


def build_spec(**kwargs: object) -> inv.InviteSpec:
    """Build an invite spec for "Meeting" at 2027-01-04 09:00 Copenhagen.

    Parameters
    ----------
    **kwargs
        Passed on to ``build_invite_spec``, over the defaults.

    Returns
    -------
    inv.InviteSpec
    """
    defaults = {"subject": "Meeting", "start": "2027-01-04T09:00", "timezone_name": CPH}
    return inv.build_invite_spec(**{**defaults, **kwargs})


def target(**kwargs: object) -> InviteTarget:
    """Build an invite target (an event as it is now).

    Parameters
    ----------
    **kwargs
        Fields over the defaults.

    Returns
    -------
    InviteTarget
    """
    defaults = {
        "subject": "Meeting",
        "start": datetime(2027, 1, 4, 9),
        "is_series": True,
        "location": "",
        "is_online_meeting": True,
    }
    return InviteTarget(**{**defaults, **kwargs})


# --- options -------------------------------------------------------------


def test_spec_deduplicates_and_keeps_rooms_as_given() -> None:
    spec = build_spec(
        attendees=["a@corp.example", " a@corp.example"],
        optional_attendees=["b@corp.example"],
        rooms=["Room 4B", " ", "Room 4B"],
    )
    assert spec.required == ["a@corp.example"] and spec.optional == ["b@corp.example"]
    assert spec.rooms == ["Room 4B"]
    assert spec.start.hour == 9 and spec.start.utcoffset().total_seconds() == 3600


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({}, "nothing to add"),
        ({"subject": " "}, "subject"),
        ({"attendees": ["nope"]}, "not an email address"),
        (
            {"attendees": ["a@corp.example"], "optional_attendees": ["A@corp.example"]},
            "both --attendee and --optional-attendee",
        ),
        ({"location": "Here", "send_invites": True}, "--send-invites goes with"),
    ],
)
def test_invalid_options_are_refused(kwargs: dict, message: str) -> None:
    with pytest.raises(add.EventSpecError, match=message):
        build_spec(**kwargs)


# --- planning -----------------------------------------------------------


def test_plan_skips_those_already_on_the_event_and_names_the_location() -> None:
    now = target(required=["a@corp.example"], resources=["room-4b@corp.example"])
    spec = build_spec(
        attendees=["A@corp.example", "c@corp.example"],
        optional_attendees=["d@corp.example"],
        rooms=["x"],
    )
    rooms = [Room("Room 4B", "room-4b@corp.example"), Room("Aquarium", "aquarium@corp.example")]
    plan = inv.plan_invite(now, spec, rooms)
    assert plan.required == ["c@corp.example"] and plan.optional == ["d@corp.example"]
    assert [r.email for r in plan.rooms] == ["aquarium@corp.example"]
    assert plan.already == ["A@corp.example", "room-4b@corp.example"]
    assert plan.location == "Aquarium"  # no location yet: the new room's name


def test_plan_keeps_an_existing_location_unless_given() -> None:
    now = target(location="Microsoft Teams Meeting")
    rooms = [Room("Aquarium", "aquarium@corp.example")]
    assert inv.plan_invite(now, build_spec(rooms=["x"]), rooms).location is None
    spec = build_spec(rooms=["x"], location="Aquarium; Microsoft Teams Meeting")
    assert inv.plan_invite(now, spec, rooms).location == "Aquarium; Microsoft Teams Meeting"


def test_plan_lines_say_whether_invitations_go_out() -> None:
    plan = inv.plan_invite(target(), build_spec(attendees=["c@corp.example"]), [])
    held = "\n".join(inv.format_plan_lines(target(), plan, send_invites=False))
    assert "Meeting (series starting 2027-01-04 09:00, Teams meeting)" in held
    assert "Add required (1): c@corp.example" in held and "not sent" in held
    sent = "\n".join(inv.format_plan_lines(target(), plan, send_invites=True))
    assert "sent to those added only" in sent


# --- rooms ---------------------------------------------------------------


def test_room_names_and_addresses_are_resolved() -> None:
    client = DemoCalendarClient()
    rooms = inv.resolve_rooms(client, ["Havgus", "aquarium@corp.example", "new@corp.example"])
    # "Havgus" also matches a person in the directory; the room list wins.
    assert rooms[0] == Room("Havgus (8 pers)", "havgus@corp.example")
    assert rooms[1] == Room("Aquarium (4 pers)", "aquarium@corp.example")
    assert rooms[2] == Room("new@corp.example", "new@corp.example")


@pytest.mark.parametrize("value, message", [("Nowhere", "no room matches"), ("r", "matches")])
def test_unclear_room_names_are_refused(value: str, message: str) -> None:
    with pytest.raises(add.EventSpecError, match=message):
        inv.resolve_rooms(DemoCalendarClient(), [value])


# --- finding the event -----------------------------------------------------


def _demo_with_series() -> tuple[DemoCalendarClient, str]:
    """A demo calendar with a weekly "Meeting" series from 2027-01-04 09:00.

    Returns
    -------
    tuple[DemoCalendarClient, str]
        The client and the series' id.
    """
    client = DemoCalendarClient()
    spec = add.build_event_spec(
        subject="Meeting",
        start="2027-01-04T09:00",
        repeat="weekly",
        count=4,
        timezone_name=None,
    )
    return client, add.save_event(client, spec)


def test_target_event_is_found_by_subject_and_start_of_any_occurrence() -> None:
    client, series_id = _demo_with_series()
    for start in ("2027-01-04T09:00", "2027-01-18T09:00"):
        spec = inv.build_invite_spec(subject="meeting", start=start, attendees=["a@corp.example"])
        assert inv.find_target_event(client, spec).id == series_id


@pytest.mark.parametrize("start", ["2027-01-04T10:00", "2027-01-05T09:00", "2027-01-04"])
def test_no_matching_event(start: str) -> None:
    client, _ = _demo_with_series()
    spec = inv.build_invite_spec(subject="Meeting", start=start, attendees=["a@corp.example"])
    with pytest.raises(add.EventSpecError, match="no event called"):
        inv.find_target_event(client, spec)


def test_two_matching_events_are_refused() -> None:
    client, _ = _demo_with_series()
    add.save_event(
        client,
        add.build_event_spec(subject="Meeting", start="2027-01-04T09:00", timezone_name=None),
    )
    spec = inv.build_invite_spec(
        subject="Meeting", start="2027-01-04T09:00", attendees=["a@corp.example"]
    )
    with pytest.raises(add.EventSpecError, match="2 events"):
        inv.find_target_event(client, spec)


def test_all_day_event_is_found_by_its_day() -> None:
    client = DemoCalendarClient()
    event_id = add.save_event(client, add.build_event_spec(subject="Trip", start="2027-04-08"))
    spec = inv.build_invite_spec(subject="Trip", start="2027-04-08", attendees=["a@corp.example"])
    assert spec.start == date(2027, 4, 8)
    assert inv.find_target_event(client, spec).id == event_id


# --- the live client ------------------------------------------------------


class _FakeItem:
    """A saved CalendarItem: an occurrence of a series, or its master."""

    def __init__(self, kind: str, account: object) -> None:
        self.type = kind
        self.account = account
        self.subject = "Meeting"
        self.start = datetime(2027, 1, 4, 9)
        self.location = ""
        self.is_online_meeting = True
        self.required_attendees = []
        self.optional_attendees = []
        self.resources = []
        self.saved: list[dict] = []

    def recurring_master(self) -> _FakeItem:
        """Return the series this occurrence belongs to.

        Returns
        -------
        _FakeItem
        """
        return self.account.master

    def refresh(self) -> None:
        """Fetch the item (nothing to do here)."""

    def save(self, **kwargs: object) -> None:
        """Record what was saved and how.

        Parameters
        ----------
        **kwargs
            ``save``'s options.
        """
        self.saved.append(kwargs)


class _FakeCalendar:
    """A calendar folder whose ``get`` returns an occurrence."""

    def __init__(self, account: object) -> None:
        self.account = account

    def get(self, id: str) -> _FakeItem:  # noqa: A002 - exchangelib's name
        """Return the occurrence.

        Parameters
        ----------
        id : str
            Ignored.

        Returns
        -------
        _FakeItem
        """
        return self.account.occurrence


class _FakeAccount:
    """An account with one weekly series."""

    def __init__(self) -> None:
        self.master = _FakeItem("RecurringMaster", self)
        self.occurrence = _FakeItem("Occurrence", self)
        self.calendar = _FakeCalendar(self)


@pytest.mark.parametrize(
    "send, disposition", [(False, SEND_TO_NONE), (True, SEND_TO_CHANGED_AND_SAVE_COPY)]
)
def test_live_client_changes_the_series_and_only_the_given_fields(
    send: bool, disposition: str
) -> None:
    account = _FakeAccount()
    client = CalendarClient(account)
    found = client.get_invite_target("occ-id")
    assert found.is_series and found.is_online_meeting
    client.add_to_event(
        "occ-id",
        required=["a@corp.example"],
        optional=["b@corp.example"],
        resources=["room@corp.example"],
        location="Room",
        send_invitations=send,
    )
    assert account.occurrence.saved == []
    (saved,) = account.master.saved
    assert saved == {
        "update_fields": ["required_attendees", "optional_attendees", "resources", "location"],
        "send_meeting_invitations": disposition,
    }
    assert [a.mailbox.email_address for a in account.master.resources] == ["room@corp.example"]
    assert account.master.location == "Room"


# --- the command line ----------------------------------------------------


def test_cli_dry_run_and_invite_in_demo(tmp_path, capsys: pytest.CaptureFixture) -> None:
    common = ["--demo", "--config", str(tmp_path / "config.toml")]
    today = date.today().isoformat()
    argv = [
        "calendar",
        "invite",
        "--subject",
        "Standup",
        "--start",
        f"{today}T09:00",
        "--room",
        "Aquarium",
        "--optional-attendee",
        "bob@corp.example",
        *common,
    ]
    assert main([*argv, "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Would change (dry run, nothing saved or sent)" in out
    assert "Add room(s): Aquarium (4 pers) <aquarium@corp.example>" in out

    assert main([*argv, "--send-invites", "--json"]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["done"] is True and record["added_optional"] == ["bob@corp.example"]
    assert record["added_rooms"] == [
        {"name": "Aquarium (4 pers)", "email": "aquarium@corp.example"}
    ]


def test_cli_reports_a_missing_event(tmp_path, capsys: pytest.CaptureFixture) -> None:
    common = ["--demo", "--config", str(tmp_path / "config.toml")]
    argv = ["calendar", "invite", "--subject", "Nope", "--start", "2027-01-04T09:00"]
    assert main([*argv, "--attendee", "a@corp.example", *common]) == 1
    assert "no event called 'Nope'" in capsys.readouterr().err


def test_cli_checks_options_before_connecting(capsys: pytest.CaptureFixture) -> None:
    argv = ["calendar", "invite", "--subject", "x", "--start", "2027-01-04T09:00"]
    assert main(argv) == 1
    assert "nothing to add" in capsys.readouterr().err
