"""
Thin wrappers around an authenticated `exchangelib.Account`.

Every method here does exactly one live EWS round trip (or a small,
obvious number of them) and returns plain dataclasses that the UI
layer can render — nothing is cached between calls. If you re-open a
folder, it's fetched again.

`MessageSummary` / `MessageDetail` / `EventSummary` are the only
shapes the UI layer (app.py, widgets/*) should ever touch — this
keeps `exchangelib` objects out of the widget code, so the demo
backend in `demo_backend.py` can stand in for this module exactly.
"""

from __future__ import annotations

import functools
import logging
import mimetypes
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

from exchangelib import Account, EWSDateTime, EWSTimeZone, Message

log = logging.getLogger(__name__)


def _is_dead_connection(e: Exception) -> bool:
    import requests
    from exchangelib.errors import ErrorTimeoutExpired

    return isinstance(
        e, (ErrorTimeoutExpired, requests.exceptions.ConnectionError, requests.exceptions.Timeout)
    )


def retry_on_dead_connection(func):
    """Retry a *read-only* call once if the connection turned out to be
    dead (timeout / reset). exchangelib has already retired the broken
    session by then, so the retry goes out on a fresh connection. Not for
    writes (send, move, delete, ...): if the first attempt did reach the
    server, repeating it would do it twice.
    """

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            if not _is_dead_connection(e):
                raise
            log.warning(
                "%s: connection problem (%s), retrying once on a fresh connection", func.__name__, e
            )
            return func(*args, **kwargs)

    return wrapper


@dataclass
class FolderSummary:
    id: str
    name: str
    total_count: int
    unread_count: int
    depth: int = 0
    parent_id: str | None = None
    # Outlook/Exchange housekeeping (Sync Issues, Conversation History, RSS
    # feeds, F2 integration): not listed unless you unhide it (H).
    hidden_by_default: bool = False


# Folders hidden unless unhidden: well-known Exchange housekeeping folders
# (by type, or by name for older servers / localized names), Outlook's RSS
# folder (by folder class) and the F2 document-system integration folders.
HIDDEN_FOLDER_CLASSES = ("IPF.Note.OutlookHomepage",)
HIDDEN_FOLDER_NAMES = {
    "sync issues",
    "conflicts",
    "local failures",
    "server failures",
    "conversation history",
    "synkroniseringsfejl",
    "konflikter",
    "lokale fejl",
    "serverfejl",
    "samtaleoversigt",
}
HIDDEN_FOLDER_PREFIXES = ("flyt til f2", "overført til f2")


def _hidden_by_default(folder) -> bool:
    from exchangelib.folders import (
        Conflicts,
        ConversationHistory,
        LocalFailures,
        RSSFeeds,
        ServerFailures,
        SyncIssues,
    )

    if isinstance(
        folder,
        (SyncIssues, Conflicts, LocalFailures, ServerFailures, ConversationHistory, RSSFeeds),
    ):
        return True
    if (getattr(folder, "folder_class", None) or "").startswith(HIDDEN_FOLDER_CLASSES):
        return True
    name = (getattr(folder, "name", None) or "").strip().casefold()
    return name in HIDDEN_FOLDER_NAMES or name.startswith(HIDDEN_FOLDER_PREFIXES)


@dataclass
class MessageSummary:
    id: str
    changekey: str
    subject: str
    sender: str
    received: datetime | None
    is_read: bool
    has_attachments: bool
    # For the thread view: which conversation the message belongs to, how
    # deep a reply it is (0 = starts the thread), its raw conversation index
    # (a reply's index is its parent's plus 5 bytes, which is how the tree
    # is built) and the folder it lives in (threads can include your replies
    # from Sent Items).
    conversation_id: str | None = None
    depth: int = 0
    folder_id: str | None = None
    conversation_index: bytes | None = None
    # "invite", "cancellation" or "response" for meeting items (see
    # MeetingInfo), "mail" for everything else.
    kind: str = "mail"
    # The Internet Message-ID header (<...@host>): unlike the EWS item id it
    # stays the same when the message is moved, so the priority list uses
    # it to find a message again (and `ewstui search` prints it).
    internet_message_id: str | None = None


@dataclass
class MeetingInfo:
    """The meeting an invite (MeetingRequest) or cancellation is about.
    Times are naive local. `my_response` is Exchange's response type:
    "Unknown"/"NoResponseReceived" (not answered), "Accept", "Tentative",
    "Decline" or "Organizer". `calendar_item_id` is the meeting in your
    calendar (Exchange puts an invite there as tentative on arrival).
    `allows_new_time` is False when the organizer turned off proposals of
    a new time.
    """

    kind: str  # "invite" / "cancellation" / "response"
    start: datetime | None
    end: datetime | None
    is_all_day: bool = False
    location: str = ""
    organizer: str = ""
    is_recurring: bool = False
    my_response: str = "Unknown"
    is_out_of_date: bool = False
    calendar_item_id: str | None = None
    allows_new_time: bool = True


# How ewstui answers an invite -> the exchangelib method that does it.
INVITE_RESPONSES = {"accept": "accept", "tentative": "tentatively_accept", "decline": "decline"}


@dataclass
class MessageDetail(MessageSummary):
    to: list[str] = field(default_factory=list)
    cc: list[str] = field(default_factory=list)
    body_text: str = ""
    # The HTML body, for emails written in HTML ("" for plain-text ones);
    # the reading pane shows it formatted, everything else uses body_text.
    body_html: str = ""
    # Display names of the sender and recipients, by address ("Jane Doe"),
    # for the reading pane; sender/to/cc stay plain addresses for replying.
    names: dict[str, str] = field(default_factory=dict)
    meeting: MeetingInfo | None = None  # set for invites and cancellations


# Called as (bytes done, bytes total) while an attachment downloads.
ProgressCallback = Callable[[int, int], None]
DOWNLOAD_CHUNK = 256 * 1024


@dataclass
class AttachmentSummary:
    id: str
    name: str
    content_type: str
    size: int  # bytes
    is_file: bool  # False for embedded-item attachments (forwarded emails, etc.) — not downloadable in v1


@dataclass
class MovedMessage:
    """Where a message ended up after a move. EWS gives a moved item a
    new id, so this is what's needed to find it again (e.g. to undo).
    """

    folder_id: str
    message_id: str


@dataclass
class Room:
    """A bookable meeting room: a display name and its mailbox address."""

    name: str
    email: str


class RoomMatch(NamedTuple):
    """A room search result; `source` is "room list" or "directory" (the
    latter can also be a person, so the UI shows where it came from)."""

    room: Room
    source: str


class BusySlot(NamedTuple):
    start: datetime
    end: datetime
    busy_type: str
    # What the free/busy "Detailed" view says about the booking, if the
    # room shares details. Exchange rooms by default replace the subject
    # with the organizer's name (AddOrganizerToSubject/DeleteSubject), so
    # this is often who booked it; None when the room only shares busy/free.
    subject: str | None = None


@dataclass
class RoomAvailability:
    room: Room
    free: bool
    busy: list[BusySlot] = field(default_factory=list)
    error: str | None = None  # e.g. unknown address; the room is then neither free nor busy


# Free/busy states that block a booking. "Free" doesn't; "NoData" means
# the server has no information, which we don't treat as busy either.
BLOCKING_BUSY_TYPES = {"Busy", "Tentative", "OOF", "WorkingElsewhere"}


@dataclass
class RoomsDay:
    """All rooms' free/busy for one day. `busy` times are naive local.
    `work_hours` is your Outlook working day for that weekday, or None
    if the server didn't say (the UI then uses DEFAULT_WORK_HOURS).
    """

    day: date
    work_hours: tuple[time, time] | None
    rooms: list[RoomAvailability]


DEFAULT_WORK_HOURS = (time(8, 0), time(17, 0))


def _working_hours(view, day: date) -> tuple[time, time] | None:
    """Working hours from a FreeBusyView for `day`'s weekday. Assumes the
    mailbox's working-hours time zone is the local one (the usual case).
    """
    if view is None or isinstance(view, Exception):
        return None
    for period in getattr(view, "working_hours", None) or []:
        if (
            day.isoweekday() in (period.weekdays or [])
            and period.start
            and period.end
            and period.start < period.end
        ):
            return period.start, period.end
    return None


def availability_from_view(room: Room, view, start: datetime, end: datetime) -> RoomAvailability:
    """Turn one exchangelib FreeBusyView (or the exception EWS returned
    for that mailbox) into a RoomAvailability for [start, end).
    """
    if isinstance(view, Exception):
        return RoomAvailability(room=room, free=False, error=f"{type(view).__name__}: {view}")
    busy = [
        BusySlot(ev.start, ev.end, ev.busy_type, _booking_subject(ev.details))
        for ev in (view.calendar_events or [])
        if ev.busy_type in BLOCKING_BUSY_TYPES and ev.start < end and ev.end > start
    ]
    return RoomAvailability(room=room, free=not busy, busy=busy)


def _booking_subject(details) -> str | None:
    """CalendarEventDetails -> text to show, or None if the room shares none."""
    if details is None:
        return None
    if details.is_private:
        return "private"
    return (details.subject or "").strip() or None


@dataclass
class EventSummary:
    id: str
    changekey: str
    subject: str
    start: datetime
    end: datetime
    location: str
    organizer: str
    is_all_day: bool
    # Exchange's "show as": Free, Tentative, Busy, OOF, WorkingElsewhere, NoData.
    show_as: str = "Busy"


@dataclass
class EventDetail(EventSummary):
    """An event in full (CalendarClient.get_event)."""

    attendees: list[str] = field(default_factory=list)  # required, then optional
    resources: list[str] = field(default_factory=list)  # rooms
    body_text: str = ""
    optional_attendees: list[str] = field(
        default_factory=list
    )  # the optional ones among `attendees`
    # Address -> Exchange's response: Accept, Tentative, Decline,
    # NoResponseReceived, Organizer or Unknown (attendees and rooms).
    responses: dict[str, str] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)  # address -> display name, where known
    my_response: str = ""  # your own answer to the meeting (Exchange's my_response_type)
    is_meeting: bool = False  # has attendees (else a plain appointment: nothing to answer)
    allows_new_time: bool = True  # False when the organizer turned off proposing a new time


@dataclass
class InviteTarget:
    """The event (or series) ``calendar invite`` adds people and rooms to
    (CalendarClient.get_invite_target)."""

    subject: str
    start: datetime  # the event's, or the series' first occurrence's
    is_series: bool
    location: str
    is_online_meeting: bool  # a Teams meeting
    required: list[str] = field(default_factory=list)
    optional: list[str] = field(default_factory=list)
    resources: list[str] = field(default_factory=list)  # rooms


# Mail folders don't only hold Messages: Drafts can hold unsent meeting
# invites (CalendarItem), and other folders contacts, tasks, etc. Those
# lack sender/is_read/to_recipients, so read fields defensively.


def _email(mailbox) -> str:
    """Mailbox or Attendee (which wraps a Mailbox) -> address or name."""
    mailbox = getattr(mailbox, "mailbox", mailbox)
    return str(getattr(mailbox, "email_address", None) or getattr(mailbox, "name", None) or "")


def build_html_body(text: str) -> object:
    """Turn a body written in the compose view into the HTML body to send.

    Parameters
    ----------
    text : str
        The body as written: plain text, optionally with Markdown.

    Returns
    -------
    object
        An exchangelib `HTMLBody` (Exchange then also derives the
        plain-text version for clients that want one).
    """
    from exchangelib.properties import HTMLBody

    from .compose_markdown import render_markdown_email

    return HTMLBody(render_markdown_email(text))


def read_html_body(item: object) -> str:
    """Return an item's body if it is HTML, else "".

    Parameters
    ----------
    item : object
        An exchangelib item; its `body` is an `HTMLBody` for HTML emails
        and a plain `Body` otherwise.

    Returns
    -------
    str
        The HTML, or "" for plain-text emails (and items without a body).
    """
    from exchangelib.properties import HTMLBody

    body = getattr(item, "body", None)
    return str(body) if isinstance(body, HTMLBody) else ""


def _sender(item) -> str:
    # Messages have `sender`; calendar items have `organizer` instead.
    for attr in ("sender", "author", "organizer"):
        address = _email(getattr(item, attr, None))
        if address:
            return address
    return "(unknown)"


def _is_mail_folder(folder) -> bool:
    folder_class = getattr(folder, "folder_class", None)
    return folder_class is None or folder_class.startswith("IPF.Note")


def _reply_depth(conversation_index: bytes | None) -> int:
    """PidTagConversationIndex is a 22-byte header plus 5 bytes per reply
    level, so its length says how deep in the thread a message is."""
    if not conversation_index:
        return 0
    return max(0, (len(conversation_index) - 22) // 5)


def _is_read(item) -> bool:
    # Items without a read flag (calendar items, contacts, ...) count as read.
    return bool(getattr(item, "is_read", True))


def _addresses(item, *attrs: str) -> list[str]:
    """Addresses from the first of `attrs` the item has (e.g. to_recipients
    for a Message, required_attendees for a CalendarItem).
    """
    for attr in attrs:
        if hasattr(item, attr):
            return [a for a in (_email(r) for r in (getattr(item, attr) or [])) if a]
    return []


def read_attendee_responses(item: object) -> dict[str, str]:
    """Read each attendee's and room's answer to a meeting.

    Parameters
    ----------
    item : object
        A CalendarItem (or anything with its attendee fields).

    Returns
    -------
    dict[str, str]
        Address -> Exchange's response type (Accept, Tentative, Decline,
        NoResponseReceived, Organizer or Unknown).
    """
    responses = {}
    for attr in ("required_attendees", "optional_attendees", "resources"):
        for attendee in getattr(item, attr, None) or []:
            address = _email(attendee)
            if address:
                responses[address] = getattr(attendee, "response_type", None) or "Unknown"
    return responses


def _names(item) -> dict[str, str]:
    """Address -> display name for the sender and all recipients (and the
    rooms of a meeting)."""
    names = {}
    people = [getattr(item, a, None) for a in ("sender", "author", "organizer")]
    for attr in (
        "to_recipients",
        "cc_recipients",
        "required_attendees",
        "optional_attendees",
        "resources",
    ):
        people += getattr(item, attr, None) or []
    for person in people:
        mailbox = getattr(person, "mailbox", person)
        address, name = getattr(mailbox, "email_address", None), getattr(mailbox, "name", None)
        if address and name and name != address:
            names.setdefault(str(address), str(name))
    return names


def _to_local(value, tz) -> datetime:
    """EWS returns timed events as tz-aware EWSDateTime (usually UTC) and
    all-day events as EWSDate. The UI works in naive local time, so
    convert both: datetimes to local wall-clock time, dates to midnight.
    """
    if isinstance(value, datetime):  # check first: datetime is a subclass of date
        if value.tzinfo is not None:
            value = value.astimezone(tz)
        return datetime.combine(value.date(), value.time())  # plain, naive datetime
    if isinstance(value, date):
        return datetime.combine(value, time.min)
    raise TypeError(f"expected a date or datetime, got {value!r}")


def _to_local_end(value: object, tz: object) -> datetime:
    """Convert an event's end to naive local time, exclusive as everywhere
    in ewstui.

    For an all-day event exchangelib gives the *last day* (an EWSDate: it
    subtracts a day from what EWS sends), so a date becomes midnight
    after it; a Mon–Wed event ends Thu 00:00.

    Parameters
    ----------
    value : EWSDateTime or EWSDate
        The event's end as exchangelib returns it.
    tz : zoneinfo.ZoneInfo or EWSTimeZone
        Your timezone.

    Returns
    -------
    datetime
        The end, naive local time, exclusive.

    Raises
    ------
    TypeError
        If `value` is neither a date nor a datetime.
    """
    if not isinstance(value, datetime) and isinstance(value, date):
        return datetime.combine(value + timedelta(days=1), time.min)
    return _to_local(value, tz)


def _kind(item) -> str:
    """ "invite" / "cancellation" / "response" for meeting items, else "mail"."""
    from exchangelib.items import MeetingCancellation, MeetingRequest, MeetingResponse

    if isinstance(item, MeetingRequest):
        return "invite"
    if isinstance(item, MeetingCancellation):
        return "cancellation"
    if isinstance(item, MeetingResponse):
        return "response"
    return "mail"


def _meeting(item, tz, calendar=None) -> MeetingInfo | None:
    """What an invite or cancellation says about its meeting (None for
    everything else, including responses to your own meetings).

    A cancellation carries no time or place, so those come from the
    meeting in your `calendar` (one more request); if it's no longer
    there, `calendar_item_id` is None.
    """
    from exchangelib.errors import ErrorItemNotFound

    kind = _kind(item)
    if kind not in ("invite", "cancellation"):
        return None
    calendar_item = getattr(item, "associated_calendar_item_id", None)
    calendar_item_id = getattr(calendar_item, "id", None)
    source = item
    if kind == "cancellation":
        source = None
        if calendar_item_id and calendar is not None:
            try:
                source = calendar.get(id=calendar_item_id)
            except ErrorItemNotFound:
                pass
        if source is None:
            calendar_item_id = None  # already gone from your calendar
    start, end = getattr(source, "start", None), getattr(source, "end", None)
    return MeetingInfo(
        kind=kind,
        start=_to_local(start, tz) if start else None,
        end=_to_local_end(end, tz) if end else None,
        is_all_day=bool(getattr(source, "is_all_day", False)),
        location=getattr(source, "location", None) or "",
        organizer=_email(getattr(source, "organizer", None)) or _sender(item),
        is_recurring=bool(
            getattr(source, "is_recurring", False) or getattr(source, "recurrence", None)
        ),
        my_response=getattr(item, "my_response_type", None) or "Unknown",
        is_out_of_date=bool(getattr(item, "is_out_of_date", False)),
        calendar_item_id=calendar_item_id,
        allows_new_time=getattr(item, "allow_new_time_proposal", None) is not False,
    )


SUMMARY_FIELDS = (
    "subject",
    "sender",
    "datetime_received",
    "is_read",
    "has_attachments",
    "conversation_id",
    "conversation_index",
    "message_id",
)
# find_in_conversations: conversations OR-ed together in one FindItem
# restriction (keeps each request well within EWS's restriction size).
CONVERSATION_BATCH = 50


def _summary(item, folder_id: str | None) -> MessageSummary:
    """A row of the message list, from an item fetched with SUMMARY_FIELDS."""
    conversation = getattr(item, "conversation_id", None)
    index = getattr(item, "conversation_index", None)
    return MessageSummary(
        id=item.id,
        changekey=item.changekey,
        subject=item.subject or "(no subject)",
        sender=_sender(item),
        received=item.datetime_received,
        is_read=_is_read(item),
        has_attachments=bool(getattr(item, "has_attachments", False)),
        conversation_id=getattr(conversation, "id", None),
        depth=_reply_depth(index),
        folder_id=folder_id,
        conversation_index=bytes(index) if index else None,
        kind=_kind(item),
        internet_message_id=getattr(item, "message_id", None),
    )


def safe_filename(name: str | None) -> str:
    """An attachment's name as a file name in the chosen folder: a "/" (as
    in "Report 1/2.pdf") would make it a path into a subfolder, and a
    name that's only dots would be the folder itself."""
    cleaned = "".join("_" if ch in "/\\\0" or ord(ch) < 32 else ch for ch in (name or "")).strip()
    return cleaned if cleaned.strip(".") else "attachment"


def read_attachment_file(path: Path) -> tuple[str, str, bytes]:
    """A local file to attach: its name, content type and bytes.

    Parameters
    ----------
    path : Path
        The file.

    Returns
    -------
    tuple[str, str, bytes]
        The file name, the content type guessed from it (else
        ``application/octet-stream``) and the content.

    Raises
    ------
    OSError
        If it can't be read.
    """
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return path.name, content_type, path.read_bytes()


def build_file_attachment(path: Path) -> object:
    """An exchangelib FileAttachment of a local file.

    Parameters
    ----------
    path : Path
        The file.

    Returns
    -------
    FileAttachment
        Not yet attached to anything.
    """
    from exchangelib import FileAttachment

    name, content_type, content = read_attachment_file(path)
    return FileAttachment(name=name, content_type=content_type, content=content)


def _unique_path(path: Path) -> Path:
    """If `path` already exists, append " (1)", " (2)", ... before the
    extension until it doesn't — never silently overwrite a previous
    download.
    """
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    i = 1
    while True:
        candidate = path.with_name(f"{stem} ({i}){suffix}")
        if not candidate.exists():
            return candidate
        i += 1


class MailClient:
    """Live mail operations. `account.inbox` etc. are exchangelib Folder
    objects — traversing `.walk()` hits EWS each time, by design.
    """

    def __init__(self, account: Account, page_size: int = 50):
        self.account = account
        self.page_size = page_size
        self.tz = EWSTimeZone.localzone()
        self._archive_folder = None  # found once, by name (see _find_archive_folder)

    @retry_on_dead_connection
    def list_folders(self) -> list[FolderSummary]:
        folders = []

        def walk(folder, depth=0, parent_id=None):
            folders.append(
                FolderSummary(
                    id=folder.id,
                    name=folder.name,
                    total_count=folder.total_count or 0,
                    unread_count=folder.unread_count or 0,
                    depth=depth,
                    parent_id=parent_id,
                    hidden_by_default=_hidden_by_default(folder),
                )
            )
            for child in folder.children:
                if _is_mail_folder(
                    child
                ):  # not Calendar, Contacts, Tasks, Yammer, ... (nor their subfolders)
                    walk(child, depth + 1, folder.id)

        # exchangelib caches the whole folder tree (and its counts) on the
        # root after the first walk; drop it so every listing is current.
        self.account.root.clear_cache()
        # The mail folders under "Top of Information Store" (itself not a
        # folder you'd open), top level at depth 0.
        for child in self.account.msg_folder_root.children:
            if _is_mail_folder(child):
                walk(child)
        return folders

    @retry_on_dead_connection
    def default_folder_id(self) -> str:
        """The folder to open on startup: the Inbox, via its EWS
        well-known id so it's found regardless of display language.
        """
        return self.account.inbox.id

    def _folder_by_id(self, folder_id: str):
        # exchangelib folders are usually navigated by object, but the UI
        # only knows ids (strings) — look the folder up by walking from
        # msg_folder_root. For a hot path you'd want to cache this
        # per-session (folder ids don't change often); left as a TODO
        # since correctness > cleverness for a v1.
        stack = [self.account.msg_folder_root]
        while stack:
            f = stack.pop()
            if f.id == folder_id:
                return f
            stack.extend(f.children)
        raise KeyError(f"no such folder: {folder_id}")

    def _get_item(self, folder, message_id: str, *fields: str):
        """One item by id. With `fields`, only those (plus id/changekey);
        without, every field except `mime_content`.

        A bare `folder.get(id=...)` asks Exchange for every field, and
        `mime_content` is the whole raw message with its attachments
        base64-encoded: megabytes for an email with a big attachment,
        though nothing here reads it.
        """
        return folder.all().only(*(fields or self._detail_fields(folder))).get(id=message_id)

    def _detail_fields(self, folder) -> tuple[str, ...]:
        """Every item field this folder's items can have, but `mime_content`."""
        from exchangelib.folders import FolderCollection

        allowed = FolderCollection(account=self.account, folders=[folder]).allowed_item_fields()
        return tuple(sorted({f.name for f in allowed} - {"mime_content"}))

    @retry_on_dead_connection
    def list_messages(
        self, folder_id: str, offset: int = 0, limit: int | None = None
    ) -> list[MessageSummary]:
        folder = self._folder_by_id(folder_id)
        limit = limit or self.page_size
        qs = folder.all().order_by("-datetime_received").only(*SUMMARY_FIELDS)
        return [_summary(item, folder_id) for item in qs[offset : offset + limit]]

    @retry_on_dead_connection
    def message_position(self, folder_id: str, message_id: str) -> int | None:
        """How many messages come before this one in list_messages' order
        (newest first): how far to load to show it. None if it's not there."""
        from exchangelib.errors import DoesNotExist

        folder = self._folder_by_id(folder_id)
        try:
            item = folder.all().only("datetime_received").get(id=message_id)
        except DoesNotExist:
            return None
        return folder.filter(datetime_received__gt=item.datetime_received).count()

    @retry_on_dead_connection
    def search(self, query: str, folder_id: str, limit: int = 50) -> list[MessageSummary]:
        """Exchange's own search in one folder (words in the subject, body,
        people; a word also matches as the start of a longer one), newest
        first. One folder only: Exchange won't run a text search over
        several folders in one request ("Shared folder search cannot be
        performed on multiple folders")."""
        folder = self._folder_by_id(folder_id)
        qs = folder.filter(query).order_by("-datetime_received").only(*SUMMARY_FIELDS)
        return [_summary(item, folder.id) for item in qs[:limit]]

    @retry_on_dead_connection
    def find_people(self, query: str) -> list[tuple[str, str]]:
        """(name, address) of the people (and groups) Exchange finds for
        `query` — a name, part of one, or an address — in the directory and
        your contacts (ResolveNames). Empty if nobody matches."""
        q = query.strip()
        if not q:
            return []
        try:
            found = list(
                self.account.protocol.resolve_names(
                    names=[q], search_scope="ActiveDirectoryContacts"
                )
            )
        except Exception:  # noqa: BLE001 - "no results" can come back as an error
            log.info("directory lookup for %r failed", q, exc_info=True)
            return []
        out, seen = [], set()
        for mailbox in found:
            email = getattr(
                mailbox, "email_address", None
            )  # errors (no results) come back as exceptions
            if email and email.casefold() not in seen:
                seen.add(email.casefold())
                out.append((getattr(mailbox, "name", None) or email, email))
        return out

    @retry_on_dead_connection
    def sent_folder_id(self) -> str:
        """Sent Items, via its well-known id (works with localized names)."""
        return self.account.sent.id

    @retry_on_dead_connection
    def drafts_folder_id(self) -> str:
        return self.account.drafts.id

    @retry_on_dead_connection
    def get_message(self, folder_id: str, message_id: str) -> MessageDetail:
        folder = self._folder_by_id(folder_id)
        item = self._get_item(folder, message_id)
        return MessageDetail(
            id=item.id,
            changekey=item.changekey,
            subject=item.subject or "(no subject)",
            sender=_sender(item),
            received=item.datetime_received,
            is_read=_is_read(item),
            has_attachments=bool(getattr(item, "has_attachments", False)),
            conversation_id=getattr(getattr(item, "conversation_id", None), "id", None),
            to=_addresses(item, "to_recipients", "required_attendees"),
            cc=_addresses(item, "cc_recipients", "optional_attendees"),
            body_text=getattr(item, "text_body", None) or "",
            body_html=read_html_body(item),
            internet_message_id=getattr(item, "message_id", None),
            names=_names(item),
            kind=_kind(item),
            meeting=_meeting(item, self.tz, getattr(self.account, "calendar", None)),
        )

    def respond_to_invite(
        self,
        folder_id: str,
        message_id: str,
        response: str,
        note: str = "",
        send: bool = True,
        proposed: tuple[datetime, datetime] | None = None,
    ) -> None:
        """Accept / tentatively accept / decline an invite (`response` is a
        key of INVITE_RESPONSES). With `send`, the organizer gets your
        response (with `note` as its text); without, it's only recorded in
        your calendar. `proposed` (naive local start, end) suggests a new
        time with a tentative / decline that's sent; Outlook shows the
        organizer a "New time proposed" they can accept. Not retried: a
        repeat would answer twice.
        """
        from exchangelib.items import SAVE_ONLY, SEND_AND_SAVE_COPY

        item = self._get_item(self._folder_by_id(folder_id), message_id)
        respond = getattr(item, INVITE_RESPONSES[response])
        extra = {}
        if proposed and send and response != "accept":
            extra = {
                "proposed_start": EWSDateTime.from_datetime(proposed[0]).astimezone(self.tz),
                "proposed_end": EWSDateTime.from_datetime(proposed[1]).astimezone(self.tz),
            }
        respond(
            message_disposition=SEND_AND_SAVE_COPY if send else SAVE_ONLY,
            body=note or None,
            **extra,
        )

    def remove_cancelled_meeting(self, folder_id: str, message_id: str) -> bool:
        """Delete (to Deleted Items) the calendar entry of a cancelled
        meeting. False if there was none left to remove."""
        from exchangelib.errors import ErrorItemNotFound

        item = self._get_item(
            self._folder_by_id(folder_id), message_id, "associated_calendar_item_id"
        )
        calendar_item = getattr(item, "associated_calendar_item_id", None)
        if calendar_item is None:
            return False
        try:
            self.account.calendar.get(id=calendar_item.id).move_to_trash()
        except ErrorItemNotFound:
            return False
        return True

    @retry_on_dead_connection
    def find_message(
        self, internet_message_id: str, hint_folder_id: str | None = None
    ) -> MovedMessage | None:
        """Where a message is now, by its Internet Message-ID (which, unlike
        the EWS id, survives moves). Looks in `hint_folder_id` first, then
        all mail folders in one FindItem request. None if it's nowhere.
        """
        from exchangelib.folders import FolderCollection

        def first(queryset):
            item = next(iter(queryset.only("parent_folder_id")[:1]), None)
            return (
                MovedMessage(folder_id=item.parent_folder_id.id, message_id=item.id)
                if item
                else None
            )

        if hint_folder_id:
            try:
                found = first(
                    self._folder_by_id(hint_folder_id).filter(message_id=internet_message_id)
                )
            except KeyError:
                found = None
            if found:
                return found
        folders = [f for f in self._all_folders() if _is_mail_folder(f)]
        return first(
            FolderCollection(account=self.account, folders=folders).filter(
                message_id=internet_message_id
            )
        )

    @retry_on_dead_connection
    def find_conversation(self, conversation_id: str) -> list[MessageSummary]:
        """Find every email of a conversation, in any mail folder.

        One FindItem request over all mail folders, restricted on the
        ConversationId, so a thread's replies in Sent Items (or wherever
        they were filed) are found too.

        Parameters
        ----------
        conversation_id : str
            The conversation's EWS id (``MessageSummary.conversation_id``).

        Returns
        -------
        list[MessageSummary]
            The emails, newest first, each with the folder it is in as
            ``folder_id``.
        """
        from exchangelib.folders import FolderCollection
        from exchangelib.properties import ConversationId

        folders = [f for f in self._all_folders() if _is_mail_folder(f)]
        qs = (
            FolderCollection(account=self.account, folders=folders)
            .filter(conversation_id=ConversationId(id=conversation_id))
            .only(*SUMMARY_FIELDS, "parent_folder_id")
        )
        found = [_summary(item, item.parent_folder_id.id) for item in qs]
        return sorted(
            found, key=lambda m: m.received.timestamp() if m.received else 0, reverse=True
        )

    @retry_on_dead_connection
    def find_in_conversations(
        self, folder_id: str, conversation_ids: list[str], since: datetime | None = None
    ) -> list[MessageSummary]:
        """Find the emails of some conversations in one folder.

        For ``export --with-sent``: your replies in Sent Items, found with
        a server-side restriction (ConversationId OR ConversationId ...,
        and DateTimeReceived >= `since`) rather than by paging through the
        folder. CONVERSATION_BATCH conversations per FindItem request.

        Parameters
        ----------
        folder_id : str
            The folder to look in.
        conversation_ids : list[str]
            The conversations' EWS ids.
        since : datetime or None
            Only emails received at or after this time (naive = local).

        Returns
        -------
        list[MessageSummary]
            The emails, newest first, with `folder_id` as ``folder_id``.
        """
        from exchangelib import Q
        from exchangelib.properties import ConversationId

        folder = self._folder_by_id(folder_id)
        ids = list(dict.fromkeys(c for c in conversation_ids if c))
        if since is not None and not isinstance(since, EWSDateTime):
            since = EWSDateTime.from_datetime(since.astimezone(timezone.utc))
        found = {}
        for start in range(0, len(ids), CONVERSATION_BATCH):
            # One flat OR (a | b | c would nest each OR inside the next).
            restriction = Q(
                *(
                    Q(conversation_id=ConversationId(id=c))
                    for c in ids[start : start + CONVERSATION_BATCH]
                ),
                conn_type=Q.OR,
            )
            qs = folder.filter(restriction)
            if since is not None:
                qs = qs.filter(datetime_received__gte=since)
            for item in qs.only(*SUMMARY_FIELDS):
                found.setdefault(item.id, _summary(item, folder.id))
        return sorted(
            found.values(), key=lambda m: m.received.timestamp() if m.received else 0, reverse=True
        )

    def _all_folders(self) -> list:
        out, stack = [], list(self.account.msg_folder_root.children)
        while stack:
            f = stack.pop()
            out.append(f)
            stack.extend(f.children)
        return out

    def mark_read(self, folder_id: str, message_id: str, read: bool = True) -> None:
        folder = self._folder_by_id(folder_id)
        item = self._get_item(folder, message_id, "is_read")
        item.is_read = read
        item.save(update_fields=["is_read"])

    def move_message(self, folder_id: str, message_id: str, dest_folder_id: str) -> MovedMessage:
        item = self._get_item(self._folder_by_id(folder_id), message_id, "subject")
        dest = self._folder_by_id(dest_folder_id)
        item.move(dest)
        return MovedMessage(folder_id=dest.id, message_id=item.id)

    def delete_message(self, folder_id: str, message_id: str) -> MovedMessage | None:
        """Move to Deleted Items and return its new location there, so
        the delete can be undone. Deleting from Deleted Items itself
        soft-deletes (Recoverable Items, only reachable via Outlook/OWA
        "Recover deleted items") and returns None: not undoable here.
        """
        folder = self._folder_by_id(folder_id)
        item = self._get_item(folder, message_id, "subject")
        trash = self.account.trash
        if folder.id == trash.id:
            item.soft_delete()
            return None
        # Explicit move rather than item.move_to_trash(): same result,
        # but move() gives us the item's new id in Deleted Items.
        item.move(trash)
        return MovedMessage(folder_id=trash.id, message_id=item.id)

    def _find_archive_folder(self):
        # "Archive" is typically just a regular folder under the mailbox
        # (created by Outlook's own Archive/Move actions), not a special
        # EWS well-known folder — so we look it up by name rather than
        # via account.archive_msg_folder_root, which only exists for
        # mailboxes with a separate Online Archive mailbox enabled.
        stack = [self.account.msg_folder_root]
        while stack:
            f = stack.pop()
            if (f.name or "").strip().lower() == "archive":
                return f
            stack.extend(f.children)
        raise LookupError(
            "No folder named 'Archive' was found in this mailbox. "
            "Create one (or move a message into one manually once) and try again."
        )

    def archive_message(self, folder_id: str, message_id: str) -> MovedMessage:
        folder = self._folder_by_id(folder_id)
        item = self._get_item(folder, message_id, "subject")
        if self._archive_folder is None:
            self._archive_folder = self._find_archive_folder()
        archive_folder = self._archive_folder
        item.move(archive_folder)
        return MovedMessage(folder_id=archive_folder.id, message_id=item.id)

    @retry_on_dead_connection
    def list_attachments(self, folder_id: str, message_id: str) -> list[AttachmentSummary]:
        from exchangelib import FileAttachment

        folder = self._folder_by_id(folder_id)
        item = self._get_item(folder, message_id, "attachments")  # names/sizes; no file content
        out = []
        for att in item.attachments or []:
            is_file = isinstance(att, FileAttachment)
            out.append(
                AttachmentSummary(
                    id=att.attachment_id.id if att.attachment_id else att.name,
                    name=att.name or "(unnamed)",
                    content_type=getattr(att, "content_type", "") or "",
                    size=getattr(att, "size", 0) or 0,
                    is_file=is_file,
                )
            )
        return out

    @retry_on_dead_connection
    def save_attachment(
        self,
        folder_id: str,
        message_id: str,
        attachment_id: str,
        dest_dir: Path,
        progress: ProgressCallback | None = None,
    ) -> Path:
        """Download one file attachment into `dest_dir` (a unique name, so
        nothing is overwritten). Streamed to disk in chunks, calling
        `progress(bytes_done, bytes_total)` as it goes; a failed download
        leaves no partial file behind.
        """
        from exchangelib import FileAttachment

        folder = self._folder_by_id(folder_id)
        item = self._get_item(folder, message_id, "attachments")
        match = next(
            (
                a
                for a in (item.attachments or [])
                if (a.attachment_id and a.attachment_id.id == attachment_id)
                or a.name == attachment_id
            ),
            None,
        )
        if match is None:
            raise LookupError(f"No attachment with id {attachment_id!r} on this message")
        if not isinstance(match, FileAttachment):
            raise NotImplementedError(
                "This is an embedded item attachment (e.g. a forwarded email), not a file — not downloadable yet"
            )

        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = _unique_path(dest_dir / safe_filename(match.name))
        total = getattr(match, "size", 0) or 0
        done = 0
        try:
            with match.fp as src, dest_path.open("wb") as out:
                while chunk := src.read(DOWNLOAD_CHUNK):
                    out.write(chunk)
                    done += len(chunk)
                    if progress is not None:
                        progress(done, max(total, done))
        except BaseException:
            dest_path.unlink(missing_ok=True)
            raise
        return dest_path

    def send_mail(
        self,
        to: list[str],
        subject: str,
        body: str,
        cc: list[str] | None = None,
        attachments: list[Path] | None = None,
    ) -> None:
        """Send a new email (keeping a copy in Sent Items), with the files
        in `attachments` attached."""
        msg = Message(
            account=self.account,
            folder=self.account.sent,
            subject=subject,
            body=build_html_body(body),
            to_recipients=to,
            cc_recipients=cc or None,
        )
        for path in attachments or []:
            msg.attach(build_file_attachment(path))
        msg.send_and_save()  # sends and keeps a copy in Sent Items

    def save_draft(
        self,
        to: list[str],
        subject: str,
        body: str,
        cc: list[str] | None = None,
        attachments: list[Path] | None = None,
    ) -> None:
        """An unsent new email, saved to Drafts (Esc in the compose view),
        with the files in `attachments` attached."""
        msg = Message(
            account=self.account,
            folder=self.account.drafts,
            subject=subject,
            body=build_html_body(body),
            to_recipients=to or None,
            cc_recipients=cc or None,
        )
        for path in attachments or []:
            msg.attach(build_file_attachment(path))
        msg.save()

    def _save_as_draft(self, created: object) -> object:
        """Save a reply or forward Exchange created to Drafts and fetch the
        saved draft (an item that can then be changed, attached to, sent).

        Parameters
        ----------
        created : ReplyToItem, ReplyAllToItem or ForwardItem
            From create_reply / create_reply_all / create_forward.

        Returns
        -------
        Message
            The draft in Drafts.

        Raises
        ------
        RuntimeError
            If Exchange doesn't say which draft it saved.
        """
        saved = created.save(self.account.drafts)
        draft_id = getattr(saved, "id", None)
        if not draft_id:
            raise RuntimeError("Exchange didn't say which draft it saved the reply / forward as")
        return self.account.drafts.get(id=draft_id)

    def _attach_and_finish(self, draft: object, attachments: list[Path], send: bool) -> None:
        """Attach files to a saved draft, then send it if `send`.

        Parameters
        ----------
        draft : Message
            A draft already in Drafts (see _save_as_draft).
        attachments : list[Path]
            The files to attach.
        send : bool
            Send it afterwards (keeping a copy in Sent Items), else leave
            it in Drafts.

        Returns
        -------
        None
        """
        for path in attachments:
            draft.attach(build_file_attachment(path))
        if send:
            # Attaching changed the draft's changekey: send the current one.
            self.account.drafts.get(id=draft.id).send(save_copy=True)

    def _updated_draft(
        self, folder_id: str, message_id: str, to: list[str], cc: list[str], subject: str, body: str
    ):
        item = self._get_item(self._folder_by_id(folder_id), message_id)
        item.to_recipients = to or None
        item.cc_recipients = cc or None
        item.subject = subject
        item.body = build_html_body(body)
        item.save(update_fields=["to_recipients", "cc_recipients", "subject", "body"])
        return item

    def update_draft(
        self, folder_id: str, message_id: str, to: list[str], cc: list[str], subject: str, body: str
    ) -> None:
        """A draft edited in the compose view (Esc): the same draft, updated
        (a draft reply stays a reply)."""
        self._updated_draft(folder_id, message_id, to, cc, subject, body)

    def send_draft(
        self, folder_id: str, message_id: str, to: list[str], cc: list[str], subject: str, body: str
    ) -> None:
        """Send a draft as edited (Ctrl+S): Exchange sends it, keeps a copy
        in Sent Items and removes the draft."""
        self._updated_draft(folder_id, message_id, to, cc, subject, body).send(save_copy=True)

    @staticmethod
    def _create_reply(
        item, subject: str, body, to: list[str] | None, cc: list[str] | None, reply_all: bool
    ):
        """Return Exchange's reply (not yet saved or sent) to `item`: to `to`
        and `cc` as written, or, with neither, to whom Exchange picks."""
        if not to and not cc:
            return (
                item.create_reply_all(subject=subject, body=body)
                if reply_all
                else item.create_reply(subject=subject, body=body)
            )
        return item.create_reply(
            subject=subject, body=body, to_recipients=to or None, cc_recipients=cc or None
        )

    def _save_reply_with_full_body(
        self,
        item,
        subject: str,
        body: str,
        to: list[str] | None,
        cc: list[str] | None,
        reply_all: bool,
    ):
        """Save a reply draft whose body is exactly `body`, nothing added.

        Exchange adds the original below a reply's text when it creates the
        reply; replacing the saved draft's body afterwards leaves only what
        was written (for inline answers, where the quote is in `body`). The
        draft stays a reply (threaded, In-Reply-To set).

        Returns
        -------
        Message
            The saved draft.
        """
        draft = self._save_as_draft(
            self._create_reply(item, subject, build_html_body(""), to, cc, reply_all)
        )
        draft.body = build_html_body(body)
        draft.save(update_fields=["body"])
        return draft

    def save_reply_draft(
        self,
        folder_id: str,
        message_id: str,
        subject: str,
        body: str,
        to: list[str] | None = None,
        reply_all: bool = False,
        cc: list[str] | None = None,
        full_body: bool = False,
        attachments: list[Path] | None = None,
    ) -> None:
        """An unsent reply, saved to Drafts — still a reply to the email
        (Outlook/OWA show it threaded and send it as a reply), to the
        recipients as written (see reply), with the files in `attachments`
        attached."""
        item = self._get_item(self._folder_by_id(folder_id), message_id)
        if full_body:
            draft = self._save_reply_with_full_body(item, subject, body, to, cc, reply_all)
            self._attach_and_finish(draft, attachments or [], send=False)
            return
        created = self._create_reply(item, subject, build_html_body(body), to, cc, reply_all)
        if attachments:
            self._attach_and_finish(self._save_as_draft(created), attachments, send=False)
            return
        created.save(self.account.drafts)

    def reply(
        self,
        folder_id: str,
        message_id: str,
        subject: str,
        body: str,
        to: list[str] | None = None,
        reply_all: bool = False,
        cc: list[str] | None = None,
        full_body: bool = False,
        attachments: list[Path] | None = None,
    ) -> None:
        """Sent as a reply to the email (same conversation), to exactly `to`
        and `cc` as written in the compose view — for reply-all too, which
        prefills them with everyone. Only with no recipients at all does
        Exchange pick them (the sender; everyone for reply-all).

        Exchange adds the original email below `body`, in its own
        formatting; with `full_body` (the quote was answered inline or
        trimmed, so it's in `body`), nothing is added.

        With `attachments`, the reply is saved to Drafts first, the files
        attached there, then sent (Exchange's reply can't carry files).
        """
        item = self._get_item(self._folder_by_id(folder_id), message_id)
        if full_body:
            draft = self._save_reply_with_full_body(item, subject, body, to, cc, reply_all)
            if attachments:
                self._attach_and_finish(draft, attachments, send=True)
            else:
                draft.send(save_copy=True)
            return
        if attachments:
            created = self._create_reply(item, subject, build_html_body(body), to, cc, reply_all)
            self._attach_and_finish(self._save_as_draft(created), attachments, send=True)
            return
        body = build_html_body(body)
        if not to and not cc:
            (item.reply_all if reply_all else item.reply)(subject=subject, body=body)
            return
        item.reply(subject=subject, body=body, to_recipients=to or None, cc_recipients=cc or None)

    def forward(
        self,
        folder_id: str,
        message_id: str,
        subject: str,
        body: str,
        to: list[str],
        cc: list[str] | None = None,
        attachments: list[Path] | None = None,
    ) -> None:
        """Forwarded to `to` / `cc`: `body` on top, and Exchange puts the
        original below it (its From / Sent / To / Subject header and text)
        with its attachments, plus the files in `attachments` (attached to
        a draft first, then sent)."""
        item = self._get_item(self._folder_by_id(folder_id), message_id)
        if attachments:
            created = item.create_forward(
                subject=subject,
                body=build_html_body(body),
                to_recipients=to,
                cc_recipients=cc or None,
            )
            self._attach_and_finish(self._save_as_draft(created), attachments, send=True)
            return
        item.forward(
            subject=subject, body=build_html_body(body), to_recipients=to, cc_recipients=cc or None
        )

    def save_forward_draft(
        self,
        folder_id: str,
        message_id: str,
        subject: str,
        body: str,
        to: list[str] | None = None,
        cc: list[str] | None = None,
        attachments: list[Path] | None = None,
    ) -> None:
        """An unsent forward, saved to Drafts — the original and its
        attachments stay with it (see forward), plus the files in
        `attachments`."""
        item = self._get_item(self._folder_by_id(folder_id), message_id)
        created = item.create_forward(
            subject=subject,
            body=build_html_body(body),
            to_recipients=to or None,
            cc_recipients=cc or None,
        )
        if attachments:
            self._attach_and_finish(self._save_as_draft(created), attachments, send=False)
            return
        created.save(self.account.drafts)

    @property
    def my_address(self) -> str:
        """Your own address (left out of reply-all's recipients)."""
        return str(self.account.primary_smtp_address or "")


EVENT_DETAIL_FIELDS = (
    "subject",
    "start",
    "end",
    "location",
    "organizer",
    "is_all_day",
    "legacy_free_busy_status",
    "required_attendees",
    "optional_attendees",
    "resources",
    "text_body",
    "my_response_type",
    "is_meeting",
    "allow_new_time_proposal",
)


class CalendarClient:
    """Live calendar operations against account.calendar."""

    def __init__(self, account: Account):
        self.account = account
        self.tz = EWSTimeZone.localzone()
        self._room_directory: list[Room] | None = (
            None  # all rooms in the org's room lists, fetched once
        )

    @retry_on_dead_connection
    def search_rooms(self, query: str) -> list[RoomMatch]:
        """Rooms matching `query` (case-insensitive, name or address):
        first from the organisation's room lists (GetRoomLists/GetRooms,
        if the admins set any up), then a directory name search
        (ResolveNames), which can also return people.
        """
        needle = query.strip().casefold()
        if not needle:
            return []
        matches: dict[str, RoomMatch] = {}
        for room in self._room_list_rooms():
            if needle in room.name.casefold() or needle in room.email.casefold():
                matches.setdefault(room.email.casefold(), RoomMatch(room, "room list"))
        try:
            found = list(
                self.account.protocol.resolve_names(
                    names=[query.strip()], search_scope="ActiveDirectory"
                )
            )
        except Exception:  # noqa: BLE001 - no directory hits is not an error for the user
            log.info("directory search for %r failed", query, exc_info=True)
            found = []
        for mailbox in found:
            email = getattr(
                mailbox, "email_address", None
            )  # errors (no results) come back as exceptions
            if email:
                room = Room(name=mailbox.name or email, email=email)
                matches.setdefault(email.casefold(), RoomMatch(room, "directory"))
        return list(matches.values())

    def _room_list_rooms(self) -> list[Room]:
        if self._room_directory is None:
            rooms: list[Room] = []
            try:
                for room_list in self.account.protocol.get_roomlists():
                    for r in self.account.protocol.get_rooms(room_list.email_address):
                        rooms.append(Room(name=r.name or r.email_address, email=r.email_address))
            except Exception:  # noqa: BLE001 - many orgs have no room lists; fall back to the directory
                log.info("room lists unavailable", exc_info=True)
            self._room_directory = rooms
        return self._room_directory

    @retry_on_dead_connection
    def list_events(self, start: datetime, end: datetime) -> list[EventSummary]:
        start_ews = EWSDateTime.from_datetime(start).astimezone(self.tz)
        end_ews = EWSDateTime.from_datetime(end).astimezone(self.tz)
        qs = self.account.calendar.view(start=start_ews, end=end_ews).only(
            "subject",
            "start",
            "end",
            "location",
            "organizer",
            "is_all_day",
            "legacy_free_busy_status",
        )
        out = []
        for item in qs:
            out.append(
                EventSummary(
                    id=item.id,
                    changekey=item.changekey,
                    subject=item.subject or "(no subject)",
                    start=_to_local(item.start, self.tz),
                    end=_to_local_end(item.end, self.tz),
                    location=item.location or "",
                    organizer=str(item.organizer.email_address) if item.organizer else "",
                    is_all_day=bool(item.is_all_day),
                    show_as=getattr(item, "legacy_free_busy_status", None) or "Busy",
                )
            )
        return out

    @retry_on_dead_connection
    def rooms_day(self, rooms: list[Room], day: date) -> RoomsDay:
        """Free/busy for every room over the whole of `day`, plus your own
        Outlook working hours for that weekday, in one EWS
        GetUserAvailability call. Needs no access to the rooms' calendars.
        """
        start = datetime.combine(day, time.min)
        start_ews = EWSDateTime.from_datetime(start).astimezone(self.tz)
        end_ews = EWSDateTime.from_datetime(start + timedelta(days=1)).astimezone(self.tz)
        # Your own mailbox goes first: only for its working hours.
        views = list(
            self.account.protocol.get_free_busy_info(
                accounts=[(self.account.primary_smtp_address, "Required", False)]
                + [(room.email, "Room", False) for room in rooms],
                start=start_ews,
                end=end_ews,
                requested_view="Detailed",
            )
        )
        own, room_views = views[0], views[1:]
        # EWS answers in request order, with an exception in place of a
        # view for a mailbox it couldn't look up.
        results = []
        for room, view in zip(rooms, room_views):
            r = availability_from_view(room, view, start_ews, end_ews)
            r.busy = [
                b._replace(start=_to_local(b.start, self.tz), end=_to_local(b.end, self.tz))
                for b in r.busy
            ]
            results.append(r)
        return RoomsDay(day=day, work_hours=_working_hours(own, day), rooms=results)

    @retry_on_dead_connection
    def people_free_busy(
        self, emails: list[str], start: datetime, end: datetime
    ) -> list[RoomAvailability]:
        """Whether each address is free over [start, end), in one EWS
        GetUserAvailability call (asked for the whole days around it),
        with the busy times overlapping it — for inviting people. Needs no
        access to their calendars.
        """
        if not emails:
            return []
        first = datetime.combine(start.date(), time.min)
        last = datetime.combine(
            max(start, end - timedelta(microseconds=1)).date(), time.min
        ) + timedelta(days=1)
        views = self.account.protocol.get_free_busy_info(
            accounts=[(email, "Required", False) for email in emails],
            start=EWSDateTime.from_datetime(first).astimezone(self.tz),
            end=EWSDateTime.from_datetime(last).astimezone(self.tz),
            requested_view="Detailed",
        )
        start_ews = EWSDateTime.from_datetime(start).astimezone(self.tz)
        end_ews = EWSDateTime.from_datetime(end).astimezone(self.tz)
        results = []
        for email, view in zip(emails, views):
            r = availability_from_view(Room(name=email, email=email), view, start_ews, end_ews)
            r.busy = [
                b._replace(start=_to_local(b.start, self.tz), end=_to_local(b.end, self.tz))
                for b in r.busy
            ]
            results.append(r)
        return results

    def create_event(
        self,
        subject: str,
        start: datetime,
        end: datetime,
        location: str = "",
        body: str = "",
        resources: list[str] | None = None,
        is_all_day: bool = False,
        attendees: list[str] | None = None,
    ) -> None:
        """With `attendees` (addresses) and/or `resources` (room
        addresses), it's a meeting: they're invited (rooms as resource
        attendees, which is what books them — the room's booking assistant
        accepts or declines) and invitations are sent. Without, it's a
        plain appointment in your calendar. An all-day event runs from
        `start`'s day up to (not including) `end`'s day.
        """
        from exchangelib import Attendee, CalendarItem, Mailbox
        from exchangelib.items import SEND_TO_ALL_AND_SAVE_COPY

        if is_all_day:
            # Midnight to midnight as date-times: given dates, exchangelib
            # adds a day to the end itself (it takes the last day).
            when = {
                "start": EWSDateTime.combine(start.date(), time.min).replace(tzinfo=self.tz),
                "end": EWSDateTime.combine(end.date(), time.min).replace(tzinfo=self.tz),
                "is_all_day": True,
            }
        else:
            when = {
                "start": EWSDateTime.from_datetime(start).astimezone(self.tz),
                "end": EWSDateTime.from_datetime(end).astimezone(self.tz),
            }
        item = CalendarItem(
            account=self.account,
            folder=self.account.calendar,
            subject=subject,
            location=location,
            body=body,
            **when,
        )

        def invitees(addresses):
            return [
                Attendee(mailbox=Mailbox(email_address=email), response_type="Unknown")
                for email in addresses
            ]

        if attendees:
            item.required_attendees = invitees(attendees)
        if resources:
            item.resources = invitees(resources)
        if attendees or resources:
            item.save(send_meeting_invitations=SEND_TO_ALL_AND_SAVE_COPY)
        else:
            item.save()

    def save_new_event(
        self,
        fields: dict,
        send_invitations: bool = False,
        skip_occurrences: list[int] | None = None,
    ) -> str:
        """Save a new event to your calendar (`ewstui calendar add`). Not
        retried: a repeat would create it twice.

        Parameters
        ----------
        fields : dict
            ``CalendarItem`` fields, from
            ``cli_calendar_add.build_calendar_item_fields`` (with
            ``recurrence`` for a series).
        send_invitations : bool
            Send its attendees invitations; otherwise the meeting is only
            saved (Outlook can send them later).
        skip_occurrences : list[int] or None
            For a series: the 1-based numbers of occurrences to delete
            right after saving it (no cancellations are sent).

        Returns
        -------
        str
            The new event's EWS item id (the series' for a recurring one).
        """
        from exchangelib import CalendarItem
        from exchangelib.items import SEND_TO_ALL_AND_SAVE_COPY, SEND_TO_NONE
        from exchangelib.properties import OccurrenceItemId

        item = CalendarItem(account=self.account, folder=self.account.calendar, **fields)
        item.save(
            send_meeting_invitations=SEND_TO_ALL_AND_SAVE_COPY if send_invitations else SEND_TO_NONE
        )
        # Last first, so a deletion can't renumber the ones still to go.
        # No change key: each deletion changes the series'.
        for index in sorted(skip_occurrences or [], reverse=True):
            occurrence = CalendarItem(
                account=self.account,
                folder=self.account.calendar,
                _id=OccurrenceItemId(id=item.id, instance_index=index),
            )
            try:
                occurrence.delete(send_meeting_cancellations=SEND_TO_NONE)
            except Exception as e:
                raise RuntimeError(
                    f"the series was added, but leaving out occurrence {index} failed "
                    f"(delete the skipped days in Outlook): {e}"
                ) from e
        return item.id

    def _series_or_item(self, event_id: str) -> object:
        """Fetch an event for changing it: the whole series if `event_id`
        is one of its occurrences (or a changed one), else the event.

        Parameters
        ----------
        event_id : str
            An id as `list_events` gives it.

        Returns
        -------
        exchangelib.CalendarItem
        """
        item = self.account.calendar.get(id=event_id)
        if getattr(item, "type", None) in ("Occurrence", "Exception"):
            master = item.recurring_master()
            master.refresh()
            return master
        return item

    @retry_on_dead_connection
    def get_invite_target(self, event_id: str) -> InviteTarget:
        """Describe the event (or its series) that ``calendar invite`` would
        change: who and which rooms are on it already.

        Parameters
        ----------
        event_id : str
            An id as `list_events` gives it.

        Returns
        -------
        InviteTarget
        """
        item = self._series_or_item(event_id)
        return InviteTarget(
            subject=item.subject or "(no subject)",
            start=_to_local(item.start, self.tz),
            is_series=getattr(item, "type", None) == "RecurringMaster",
            location=item.location or "",
            is_online_meeting=bool(getattr(item, "is_online_meeting", False)),
            required=_addresses(item, "required_attendees"),
            optional=_addresses(item, "optional_attendees"),
            resources=_addresses(item, "resources"),
        )

    def add_to_event(
        self,
        event_id: str,
        required: list[str],
        optional: list[str],
        resources: list[str],
        location: str | None = None,
        send_invitations: bool = False,
    ) -> None:
        """Add attendees and rooms to an event, or to its whole series
        (``ewstui calendar invite``). Only those fields (and the location,
        if given) change, so a Teams meeting's text stays as it is. Not
        retried: a repeat could invite twice.

        Parameters
        ----------
        event_id : str
            An id as `list_events` gives it.
        required, optional, resources : list[str]
            Addresses to add (not already on the event).
        location : str or None
            New location; None leaves it.
        send_invitations : bool
            Send the added people and rooms the invitation (a room is
            only booked once it gets it); otherwise they're only saved
            on the event.
        """
        from exchangelib import Attendee, Mailbox
        from exchangelib.items import SEND_TO_CHANGED_AND_SAVE_COPY, SEND_TO_NONE

        def attendees(addresses: list[str]) -> list[object]:
            return [
                Attendee(mailbox=Mailbox(email_address=a), response_type="Unknown")
                for a in addresses
            ]

        item = self._series_or_item(event_id)
        fields = []
        for name, added in (
            ("required_attendees", required),
            ("optional_attendees", optional),
            ("resources", resources),
        ):
            if added:
                setattr(item, name, list(getattr(item, name) or []) + attendees(added))
                fields.append(name)
        if location is not None:
            item.location = location
            fields.append("location")
        if not fields:
            return
        item.save(
            update_fields=fields,
            send_meeting_invitations=SEND_TO_CHANGED_AND_SAVE_COPY
            if send_invitations
            else SEND_TO_NONE,
        )

    @retry_on_dead_connection
    def get_event(self, event_id: str) -> EventDetail:
        """One event in full: its text and who's invited (the list only
        fetches what the agenda shows). Only the fields shown are asked
        for: never `mime_content`, the whole item with its attachments."""
        item = self.account.calendar.all().only(*EVENT_DETAIL_FIELDS).get(id=event_id)
        return EventDetail(
            id=item.id,
            changekey=item.changekey,
            subject=item.subject or "(no subject)",
            start=_to_local(item.start, self.tz),
            end=_to_local_end(item.end, self.tz),
            location=item.location or "",
            organizer=_email(item.organizer),
            is_all_day=bool(item.is_all_day),
            show_as=getattr(item, "legacy_free_busy_status", None) or "Busy",
            attendees=_addresses(item, "required_attendees")
            + _addresses(item, "optional_attendees"),
            resources=_addresses(item, "resources"),
            body_text=getattr(item, "text_body", None) or "",
            optional_attendees=_addresses(item, "optional_attendees"),
            responses=read_attendee_responses(item),
            names=_names(item),
            my_response=getattr(item, "my_response_type", None) or "",
            is_meeting=bool(getattr(item, "is_meeting", False)),
            allows_new_time=getattr(item, "allow_new_time_proposal", None) is not False,
        )

    def respond_to_event(
        self,
        event_id: str,
        response: str,
        note: str = "",
        send: bool = True,
        proposed: tuple[datetime, datetime] | None = None,
    ) -> None:
        """Answer a meeting in your calendar: accept, tentatively accept or
        decline it (`response` is a key of INVITE_RESPONSES), also one
        answered before. As with an invite in the mail: with `send` the
        organizer gets your response (with `note` as its text), without it
        only your calendar changes; `proposed` (naive local start, end)
        suggests a new time with a sent tentative / decline. Exchange takes
        a declined meeting out of your calendar. Not retried: a repeat
        would answer twice.

        Parameters
        ----------
        event_id : str
            The meeting's EWS id.
        response : str
            "accept", "tentative" or "decline".
        note : str
            Text sent with the response.
        send : bool
            Whether the organizer is sent the response.
        proposed : tuple[datetime, datetime] or None
            A new time to propose (start, end).
        """
        from exchangelib.items import SAVE_ONLY, SEND_AND_SAVE_COPY

        item = self.account.calendar.all().only("subject").get(id=event_id)
        extra = {}
        if proposed and send and response != "accept":
            extra = {
                "proposed_start": EWSDateTime.from_datetime(proposed[0]).astimezone(self.tz),
                "proposed_end": EWSDateTime.from_datetime(proposed[1]).astimezone(self.tz),
            }
        getattr(item, INVITE_RESPONSES[response])(
            message_disposition=SEND_AND_SAVE_COPY if send else SAVE_ONLY,
            body=note or None,
            **extra,
        )

    def delete_event(self, event_id: str) -> None:
        item = self.account.calendar.get(id=event_id)
        item.delete()
