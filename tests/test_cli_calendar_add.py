"""`ewstui calendar add`: create a calendar event from the command line."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest
from exchangelib import CalendarItem, EWSDateTime, EWSTimeZone
from exchangelib.items import SEND_TO_ALL_AND_SAVE_COPY, SEND_TO_NONE
from exchangelib.properties import HTMLBody

from ewstui import __main__ as entry
from ewstui import cli_calendar_add as add
from ewstui.__main__ import main
from ewstui.demo_backend import DemoCalendarClient
from ewstui.ews_client import CalendarClient

CPH = "Europe/Copenhagen"


def build_spec(**kwargs: object) -> add.EventSpec:
    """Build an event spec in Copenhagen time with a default subject.

    Parameters
    ----------
    **kwargs
        Passed on to ``build_event_spec``.

    Returns
    -------
    add.EventSpec
    """
    return add.build_event_spec(**{"subject": "Meeting", "timezone_name": CPH, **kwargs})


# --- parsing dates and times ---------------------------------------------


def test_date_only_value_parses_as_date() -> None:
    assert add.parse_when("2027-04-08", "--start") == date(2027, 4, 8)


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2027-04-08T09:30", datetime(2027, 4, 8, 9, 30)),
        ("2027-04-08 09:30:15", datetime(2027, 4, 8, 9, 30, 15)),
        ("2027-04-08T09:30+02:00", datetime(2027, 4, 8, 7, 30, tzinfo=timezone.utc)),
        ("2027-04-08T07:30Z", datetime(2027, 4, 8, 7, 30, tzinfo=timezone.utc)),
    ],
)
def test_datetime_values_parse_as_datetime(value: str, expected: datetime) -> None:
    parsed = add.parse_when(value, "--start")
    assert isinstance(parsed, datetime)
    assert parsed == expected
    assert (parsed.tzinfo is None) == (expected.tzinfo is None)


@pytest.mark.parametrize("value", ["8 April", "2027-13-01", "2027-04-08T25:00", ""])
def test_unparseable_value_names_the_option(value: str) -> None:
    with pytest.raises(add.EventSpecError, match="--end"):
        add.parse_when(value, "--end")


# --- all-day events --------------------------------------------------------


def test_date_only_start_makes_an_all_day_event_with_exclusive_end() -> None:
    spec = build_spec(start="2027-04-08", end="2027-04-14")
    assert spec.is_all_day
    assert spec.start == datetime(2027, 4, 8, tzinfo=spec.timezone)
    # --end is inclusive; Exchange's end is midnight after the last day.
    assert spec.end == datetime(2027, 4, 15, tzinfo=spec.timezone)
    assert add.compute_last_day(spec) == date(2027, 4, 14)
    assert add.format_when(spec) == "2027-04-08 - 2027-04-14 (all day)"


def test_all_day_end_defaults_to_the_start_day() -> None:
    spec = build_spec(start="2027-04-08")
    assert spec.end - spec.start == timedelta(days=1)
    assert add.format_when(spec) == "2027-04-08 (all day)"


def test_all_day_flag_with_dates() -> None:
    assert build_spec(start="2027-04-08", end="2027-04-08", all_day=True).is_all_day


def test_all_day_flag_rejects_datetimes() -> None:
    with pytest.raises(add.EventSpecError, match="--all-day takes dates"):
        build_spec(start="2027-04-08T09:00", all_day=True)


def test_start_and_end_must_be_the_same_kind() -> None:
    with pytest.raises(add.EventSpecError, match="both be dates or both be date-times"):
        build_spec(start="2027-04-08", end="2027-04-09T10:00")


# --- timezones -----------------------------------------------------------


def test_naive_times_are_wall_clock_time_in_the_timezone() -> None:
    spec = build_spec(
        start="2027-01-12T13:00", end="2027-01-12T14:30", timezone_name="Europe/London"
    )
    assert not spec.is_all_day
    assert spec.start.utcoffset() == timedelta(0)
    assert spec.start.hour == 13 and spec.end.hour == 14 and spec.end.minute == 30
    assert add.format_when(spec) == "2027-01-12 13:00 - 14:30 (Europe/London)"


def test_times_with_an_offset_are_converted_to_the_timezone() -> None:
    spec = build_spec(start="2027-07-01T09:00+00:00")
    assert spec.start.tzinfo is spec.timezone
    assert (spec.start.hour, spec.start.utcoffset()) == (11, timedelta(hours=2))  # CEST


def test_timed_end_defaults_to_an_hour_later() -> None:
    spec = build_spec(start="2027-01-12T13:00")
    assert spec.end - spec.start == timedelta(hours=1)


def test_default_timezone_is_the_local_one() -> None:
    spec = add.build_event_spec(subject="x", start="2027-01-12T13:00")
    assert spec.timezone == EWSTimeZone.localzone()


def test_unknown_timezone() -> None:
    with pytest.raises(add.EventSpecError, match="unknown timezone"):
        build_spec(start="2027-01-12", timezone_name="Mars/Olympus_Mons")


# --- validation ----------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"start": "2027-04-08", "end": "2027-04-07"}, "is before --start"),
        ({"start": "2027-04-08T10:00", "end": "2027-04-08T09:00"}, "is not after --start"),
        ({"start": "2027-04-08T10:00", "end": "2027-04-08T10:00"}, "is not after --start"),
        ({"start": "2027-04-08", "attendees": ["not-an-address"]}, "not an email address"),
        ({"start": "2027-04-08", "attendees": ["a@b"]}, "not an email address"),
        ({"start": "2027-04-08", "send_invites": True}, "nobody to invite"),
        ({"start": "2027-04-08", "reminder_minutes": -5}, "can't be negative"),
        ({"start": "2027-04-08", "subject": "  "}, "needs a subject"),
        ({"start": "2027-04-08", "sensitivity": "secret"}, "--sensitivity"),
        ({"start": "2027-04-08", "show_as": "away"}, "--show-as"),
    ],
)
def test_invalid_options_are_refused(kwargs: dict, message: str) -> None:
    with pytest.raises(add.EventSpecError, match=message):
        build_spec(**kwargs)


def test_attendees_are_stripped_and_deduplicated() -> None:
    spec = build_spec(
        start="2027-04-08",
        attendees=[" jane@corp.example", "jane@corp.example", "bob@corp.example"],
    )
    assert spec.attendees == ["jane@corp.example", "bob@corp.example"]


# --- the CalendarItem ----------------------------------------------------


def test_calendar_item_fields_for_an_all_day_event() -> None:
    spec = build_spec(
        start="2027-04-08",
        end="2027-04-14",
        location="DMI",
        sensitivity="private",
        show_as="tentative",
        categories=["Travel", " "],
    )
    fields = add.build_calendar_item_fields(spec)
    assert isinstance(fields["start"], EWSDateTime) and isinstance(fields["end"], EWSDateTime)
    assert fields["start"] == datetime(2027, 4, 8, tzinfo=spec.timezone)
    assert fields["end"] == datetime(2027, 4, 15, tzinfo=spec.timezone)
    assert fields["is_all_day"] is True
    assert fields["sensitivity"] == "Private"
    assert fields["legacy_free_busy_status"] == "Tentative"
    assert fields["categories"] == ["Travel"]
    assert fields["reminder_is_set"] is False
    assert "required_attendees" not in fields and "body" not in fields
    CalendarItem(**fields).clean()  # exchangelib accepts every field and value


def test_calendar_item_fields_with_attendees_reminder_and_body() -> None:
    spec = build_spec(
        start="2027-01-12T13:00",
        attendees=["jane@corp.example"],
        reminder_minutes=15,
        body="Agenda:\n\n- **budget**",
    )
    fields = add.build_calendar_item_fields(spec)
    assert fields["is_all_day"] is False
    assert fields["reminder_is_set"] is True and fields["reminder_minutes_before_start"] == 15
    assert [a.mailbox.email_address for a in fields["required_attendees"]] == ["jane@corp.example"]
    assert isinstance(fields["body"], HTMLBody) and "<strong>budget</strong>" in fields["body"]
    CalendarItem(**fields).clean()


class _FakeCalendarItem:
    """Stands in for exchangelib's CalendarItem: records what was saved."""

    saved: list[dict] = []

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.id = "AAMkNEW"

    def save(self, **kwargs: object) -> None:
        """Record the item and the save options.

        Parameters
        ----------
        **kwargs
            ``save``'s options.
        """
        _FakeCalendarItem.saved.append({**self.kwargs, "save": kwargs})


class _FakeAccount:
    """An exchangelib Account with nothing but a calendar."""

    calendar = object()


@pytest.mark.parametrize(
    "send_invites, disposition", [(False, SEND_TO_NONE), (True, SEND_TO_ALL_AND_SAVE_COPY)]
)
def test_live_client_saves_and_only_sends_invites_when_asked(
    monkeypatch: pytest.MonkeyPatch, send_invites: bool, disposition: str
) -> None:
    import exchangelib

    monkeypatch.setattr(exchangelib, "CalendarItem", _FakeCalendarItem)
    _FakeCalendarItem.saved = []
    account = _FakeAccount()
    client = CalendarClient(account)
    spec = build_spec(
        start="2027-01-12T13:00", attendees=["jane@corp.example"], send_invites=send_invites
    )
    assert add.save_event(client, spec) == "AAMkNEW"
    (saved,) = _FakeCalendarItem.saved
    assert saved["account"] is account and saved["folder"] is account.calendar
    assert saved["subject"] == "Meeting"
    assert saved["save"] == {"send_meeting_invitations": disposition}


# --- duplicates ----------------------------------------------------------


def test_matching_event_is_found_by_subject_and_start() -> None:
    client = DemoCalendarClient()
    spec = build_spec(start="2027-04-08", end="2027-04-14", timezone_name=None)
    assert add.find_matching_events(client, spec) == []
    add.save_event(client, spec)
    assert [e.subject for e in add.find_matching_events(client, spec)] == ["Meeting"]
    other_day = build_spec(start="2027-04-09", timezone_name=None)
    assert add.find_matching_events(client, other_day) == []


# --- the command line ----------------------------------------------------


def _refuse_to_connect(cfg: object) -> None:
    """Fail the test: these runs must not log in.

    Parameters
    ----------
    cfg : Config
        Unused.
    """
    raise AssertionError("connected")


def test_dry_run_prints_the_event_without_connecting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(entry, "_connect", _refuse_to_connect)
    argv = [
        "calendar",
        "add",
        "--subject",
        "Dialogue meeting",
        "--start",
        "2027-04-08",
        "--end",
        "2027-04-14",
        "--location",
        "DMI",
        "--sensitivity",
        "private",
        "--show-as",
        "tentative",
        "--attendee",
        "jane@corp.example",
        "--dry-run",
    ]
    assert main(argv) == 0
    out = capsys.readouterr().out
    assert "dry run, nothing saved" in out
    assert "Dialogue meeting" in out and "2027-04-08 - 2027-04-14 (all day)" in out
    assert "Where: DMI" in out and "Show as: Tentative, sensitivity: Private" in out
    assert "Attendees (no invitations sent): jane@corp.example" in out


def test_dry_run_json_has_the_listing_fields_and_no_id(capsys: pytest.CaptureFixture) -> None:
    argv = ["calendar", "add", "--subject", "Trip", "--start", "2027-04-08", "--dry-run", "--json"]
    assert main(argv) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["id"] is None
    assert record["start"] == record["end"] == "2027-04-08T00:00:00"  # last day, as listed
    assert record["is_all_day"] is True and record["show_as"] == "Busy"


def test_invalid_options_fail_before_connecting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(entry, "_connect", _refuse_to_connect)
    argv = ["calendar", "add", "--subject", "x", "--start", "2027-04-08", "--end", "2027-04-01"]
    assert main(argv) == 1
    assert "error: --end (2027-04-01) is before --start (2027-04-08)" in capsys.readouterr().err


def test_body_and_body_file_are_exclusive(capsys: pytest.CaptureFixture) -> None:
    argv = ["calendar", "add", "--subject", "x", "--start", "2027-04-08"]
    with pytest.raises(SystemExit):
        main([*argv, "--body", "a", "--body-file", "b.md"])
    assert "not allowed with argument" in capsys.readouterr().err


def test_body_file_is_read(tmp_path, capsys: pytest.CaptureFixture) -> None:
    notes = tmp_path / "notes.md"
    notes.write_text("First line\n\nmore\n", encoding="utf-8")
    argv = ["calendar", "add", "--subject", "x", "--start", "2027-04-08"]
    assert main([*argv, "--body-file", str(notes), "--dry-run"]) == 0
    assert "Notes: First line ..." in capsys.readouterr().out


def test_create_in_demo_prints_confirmation_with_id(
    tmp_path, capsys: pytest.CaptureFixture
) -> None:
    common = ["--demo", "--config", str(tmp_path / "config.toml")]
    argv = ["calendar", "add", "--subject", "Trip", "--start", "2027-04-08", "--end", "2027-04-10"]
    assert main([*argv, *common]) == 0
    out = capsys.readouterr().out
    assert "Added to your calendar:" in out and "2027-04-08 - 2027-04-10 (all day)" in out
    assert "Item id: e" in out


def test_create_in_demo_json(tmp_path, capsys: pytest.CaptureFixture) -> None:
    common = ["--demo", "--config", str(tmp_path / "config.toml")]
    argv = ["calendar", "add", "--subject", "Trip", "--start", "2027-04-08T09:00", "--json"]
    assert main([*argv, *common]) == 0
    record = json.loads(capsys.readouterr().out)
    assert set(record) == {
        "subject",
        "start",
        "end",
        "is_all_day",
        "location",
        "organizer",
        "show_as",
        "id",
    }
    assert record["id"].startswith("e") and record["organizer"] == "you@corp.example"


def test_existing_event_warns_or_is_skipped(tmp_path, capsys: pytest.CaptureFixture) -> None:
    common = ["--demo", "--config", str(tmp_path / "config.toml")]
    standup = f"{date.today().isoformat()}T09:00"  # the demo calendar's Standup
    argv = ["calendar", "add", "--subject", "standup", "--start", standup, *common]
    assert main(argv) == 0
    captured = capsys.readouterr()
    assert "warning: your calendar already has 1 event(s)" in captured.err
    assert "Added to your calendar" in captured.out

    assert main([*argv, "--skip-if-exists"]) == 0
    captured = capsys.readouterr()
    assert "Already in your calendar, not added" in captured.err
    assert captured.out == ""


def test_listing_still_works_without_add(tmp_path, capsys: pytest.CaptureFixture) -> None:
    today = date.today().isoformat()
    common = ["--demo", "--config", str(tmp_path / "config.toml")]
    assert main(["calendar", "--from", today, "--to", today, *common]) == 0
    assert "Standup" in capsys.readouterr().out
