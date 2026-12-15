"""
Fake in-memory stand-ins for MailClient / CalendarClient, used by
`--demo`. Same method signatures, same dataclasses, no network at
all — lets you build and test the Textual UI without an Exchange
server to point at.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from .ews_client import (
    BLOCKING_BUSY_TYPES,
    AttachmentSummary,
    BusySlot,
    EventDetail,
    EventSummary,
    FolderSummary,
    InviteTarget,
    MeetingInfo,
    MessageDetail,
    MessageSummary,
    MovedMessage,
    Room,
    RoomAvailability,
    RoomMatch,
    RoomsDay,
    _unique_path,
    read_attachment_file,
    safe_filename,
)

DEMO_ROOMS = [
    Room("Room 4B (8 pers)", "room-4b@corp.example"),
    Room("Aquarium (4 pers)", "aquarium@corp.example"),
    Room("Boardroom (16 pers)", "boardroom@corp.example"),
]
# What / search can find beyond DEMO_ROOMS: the org's room lists, plus a
# person the directory search also turns up (as ResolveNames would).
DEMO_ROOM_LISTS = DEMO_ROOMS + [
    Room("Havgus (8 pers)", "havgus@corp.example"),
    Room("Stormvejr (12 pers)", "stormvejr@corp.example"),
]
DEMO_PEOPLE = [Room("Havgus Hansen", "hh@corp.example")]

# Conversation indexes for the demo "EWS bridge project" thread: a 22-byte
# header, plus 5 bytes per reply level (your reply s1, then their m2).
_EWS_THREAD = bytes(range(22))
_EWS_S1 = _EWS_THREAD + b"\x01" * 5
_EWS_M2 = _EWS_S1 + b"\x02" * 5

# A demo body with links, for trying U (links in an email).
_MAINTENANCE = (
    "Hi all,\n\n"
    "Email will be unavailable Saturday 02:00-06:00. Details on the status page <https://status.corp.example/maintenance>.\n"
    "Questions? Join the drop-in call: https://meet.corp.example/j/123456 or write to mailto:it-support@corp.example.\n"
    "Background reading (see www.corp.example/it/faq).\n\n"
    "Unsubscribe <https://lists.corp.example/unsubscribe?id=42>\n"
)
# The same email as HTML, for the formatted reading pane (H: plain text).
_MAINTENANCE_HTML = """<html><head><style>p {margin: 0}</style></head><body>
<p class=MsoNormal>Hi all,</p><p class=MsoNormal>&nbsp;</p>
<p class=MsoNormal>Email will be <b><span style="color:#C00000">unavailable Saturday 02:00-06:00</span></b>.
Details on the <a href="https://status.corp.example/maintenance">status page</a>.</p>
<ul><li>Questions? Join the <a href="https://meet.corp.example/j/123456">drop-in call</a></li>
<li>or write to <a href="mailto:it-support@corp.example">it-support@corp.example</a></li>
<li><i>Background reading</i> (see www.corp.example/it/faq)</li></ul>
<p class=MsoNormal><span style="color:#808080;font-size:8pt">
<a href="https://lists.corp.example/unsubscribe?id=42">Unsubscribe</a></span></p>
</body></html>"""

# Display names, and a long recipient list (for the folded To/Cc line, e).
_STAFF = [
    "Anna Berg",
    "Bo Christensen",
    "Carla Dahl",
    "David Eriksen",
    "Emma Frost",
    "Frederik Gram",
    "Gitte Holm",
    "Henrik Iversen",
    "Ida Jensen",
    "Jonas Krogh",
    "Karen Lund",
    "Lars Madsen",
    "Maja Nielsen",
    "Niels Olsen",
    "Olivia Poulsen",
    "Peter Quist",
    "Rikke Rasmussen",
    "Søren Svendsen",
    "Tina Thomsen",
    "Ulrik Vang",
    "Vibeke Winther",
    "William Yde",
    "Zara Østergaard",
    "Åse Aagaard",
]
_STAFF_ADDRESSES = [f"{n.split()[0].lower()}.{n.split()[1].lower()}@corp.example" for n in _STAFF]
_NAMES = {
    "finance@corp.example": "Finance Team",
    "colleague@corp.example": "Casey Colleague",
    "it-notifications@corp.example": "IT Notifications",
    "friend@corp.example": "Freddie Friend",
    "you@corp.example": "You",
    "team@corp.example": "Project Team",
    **dict(zip(_STAFF_ADDRESSES, _STAFF)),
}

_INVITE = "Let's plan the next sprint. Bring your estimates.\n\nJoin: https://meet.corp.example/j/424242\n"


def _name_attachments(attachments: list[Path] | None) -> dict[str, list[str]]:
    """What a sent record notes of the files attached: their names, under
    "attachments" (nothing when there are none).

    Parameters
    ----------
    attachments : list[Path] or None
        The files.

    Returns
    -------
    dict[str, list[str]]
        ``{"attachments": [names]}``, or ``{}``.
    """
    return {"attachments": [p.name for p in attachments]} if attachments else {}


def _today(now: datetime, hour: int, days: int = 0) -> datetime:
    return (now + timedelta(days=days)).replace(hour=hour, minute=0, second=0, microsecond=0)


def _demo_invites(now: datetime) -> list[MessageDetail]:
    """An invite clashing with the demo 1:1 at 14:00, and a cancellation
    of the demo calendar's "Friday retro" (e4)."""
    return [
        MessageDetail(
            id="inv1",
            changekey="c1",
            subject="Sprint planning",
            sender="colleague@corp.example",
            received=now - timedelta(days=3),
            is_read=True,
            has_attachments=False,
            to=["you@corp.example", "team@corp.example"],
            cc=[],
            body_text=_INVITE,
            kind="invite",
            meeting=MeetingInfo(
                kind="invite",
                start=_today(now, 14),
                end=_today(now, 15),
                location="Room 4B",
                organizer="colleague@corp.example",
            ),
        ),
        MessageDetail(
            id="can1",
            changekey="c1",
            subject="Canceled: Friday retro",
            sender="colleague@corp.example",
            received=now - timedelta(days=4),
            is_read=True,
            has_attachments=False,
            to=["you@corp.example", "team@corp.example"],
            cc=[],
            body_text="This meeting has been cancelled.",
            kind="cancellation",
            meeting=MeetingInfo(
                kind="cancellation",
                start=_today(now, 15, days=1),
                end=_today(now, 16, days=1),
                location="Aquarium",
                organizer="colleague@corp.example",
                calendar_item_id="e4",
            ),
        ),
        # A save-the-date as plain text, no invite attached (c makes an event from it).
        MessageDetail(
            id="std1",
            changekey="c1",
            subject="Save the date: Autumn ML workshop",
            sender="friend@corp.example",
            received=now - timedelta(days=5),
            is_read=True,
            has_attachments=False,
            to=["you@corp.example"],
            cc=[],
            body_text=(
                "Hi all,\n\nPlease save the date for our autumn ML workshop on "
                f"{now + timedelta(days=18):%d %B %Y}, 10:00–16:00, followed by dinner on "
                f"{now + timedelta(days=19):%b %d}.\n\nA proper invite follows later.\n"
            ),
        ),
    ]


_LOREM = (
    "This is a demo message body. Run without --demo and with --email "
    "(plus auth flags) to talk to a real Exchange mailbox over EWS.\n\n"
    "-- \nSent from ewstui"
)


def _summarize_message(m: MessageDetail, folder_id: str) -> MessageSummary:
    """Build the message-list row of a demo email, as the live client's ``_summary`` does.

    Parameters
    ----------
    m : MessageDetail
        The demo email.
    folder_id : str
        The folder it is in.

    Returns
    -------
    MessageSummary
        The row, with its folder and Internet Message-ID.
    """
    return MessageSummary(
        m.id,
        m.changekey,
        m.subject,
        m.sender,
        m.received,
        m.is_read,
        m.has_attachments,
        conversation_id=m.conversation_id,
        depth=m.depth,
        folder_id=folder_id,
        conversation_index=m.conversation_index,
        kind=m.kind,
        internet_message_id=m.internet_message_id,
    )


class DemoMailClient:
    def __init__(
        self,
        page_size: int = 50,
        calendar: DemoCalendarClient | None = None,
        with_invites: bool = False,
    ):
        """`with_invites` adds a meeting invite, a cancellation and a
        plain-text save-the-date to the Inbox (`--demo` does; most tests
        keep the plain four emails).
        Answering the invite / removing the cancelled meeting changes
        `calendar` (if given), like Exchange does."""
        self.page_size = page_size
        self.sent: list[dict] = []  # demo "outbox": what send_mail/reply would have sent
        self.calendar = calendar
        self.invite_responses: list[dict] = []  # what respond_to_invite would have done
        self._folders = [
            FolderSummary(
                id="inbox",
                name="Inbox",
                total_count=7 if with_invites else 4,
                unread_count=2,
                depth=0,
            ),
            FolderSummary(id="sent", name="Sent Items", total_count=2, unread_count=0, depth=0),
            FolderSummary(id="drafts", name="Drafts", total_count=1, unread_count=0, depth=0),
            FolderSummary(id="archive", name="Archive", total_count=1, unread_count=0, depth=0),
            FolderSummary(id="trash", name="Deleted Items", total_count=0, unread_count=0, depth=0),
            # Outlook housekeeping: not listed unless unhidden (. shows it, H unhides it).
            FolderSummary(
                id="sync",
                name="Sync Issues",
                total_count=0,
                unread_count=0,
                depth=0,
                hidden_by_default=True,
            ),
        ]
        now = datetime.now()
        self._attachments: dict[str, list[tuple[str, str, bytes]]] = {
            "m1": [
                (
                    "Q3-budget.xlsx",
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    b"PK\x03\x04 fake xlsx bytes for demo purposes only",
                ),
            ],
            "s2": [
                (
                    "weekly-report.pdf",
                    "application/pdf",
                    b"%PDF-1.4 fake pdf bytes for demo purposes only",
                ),
            ],
        }
        self._messages: dict[str, list[MessageDetail]] = {
            "inbox": [
                MessageDetail(
                    id="m1",
                    changekey="c1",
                    subject="Q3 budget review",
                    sender="finance@corp.example",
                    received=now - timedelta(hours=1),
                    is_read=False,
                    has_attachments=True,
                    to=["you@corp.example"],
                    cc=[],
                    body_text=_LOREM,
                ),
                MessageDetail(
                    id="m2",
                    changekey="c2",
                    subject="Re: EWS bridge project",
                    sender="colleague@corp.example",
                    received=now - timedelta(hours=3),
                    is_read=False,
                    has_attachments=False,
                    to=["you@corp.example"],
                    cc=["team@corp.example"],
                    body_text=_LOREM,
                    conversation_id="conv-ews",
                    depth=2,
                    conversation_index=_EWS_M2,  # answers your s1
                ),
                MessageDetail(
                    id="m3",
                    changekey="c3",
                    subject="IT maintenance window this weekend",
                    sender="it-notifications@corp.example",
                    received=now - timedelta(days=1),
                    is_read=True,
                    has_attachments=False,
                    to=_STAFF_ADDRESSES[:20],
                    cc=_STAFF_ADDRESSES[20:] + ["team@corp.example"],
                    body_text=_MAINTENANCE,
                    body_html=_MAINTENANCE_HTML,
                ),
                MessageDetail(
                    id="m4",
                    changekey="c4",
                    subject="Lunch Friday?",
                    sender="friend@corp.example",
                    received=now - timedelta(days=2),
                    is_read=True,
                    has_attachments=False,
                    to=["you@corp.example"],
                    cc=[],
                    body_text=_LOREM,
                ),
                *(_demo_invites(now) if with_invites else []),
            ],
            "sent": [
                MessageDetail(
                    id="s1",
                    changekey="c1",
                    subject="Re: EWS bridge project",
                    sender="you@corp.example",
                    received=now - timedelta(days=1, hours=2),
                    is_read=True,
                    has_attachments=False,
                    to=["colleague@corp.example"],
                    cc=[],
                    body_text=_LOREM,
                    conversation_id="conv-ews",
                    depth=1,
                    conversation_index=_EWS_S1,
                ),
                MessageDetail(
                    id="s2",
                    changekey="c2",
                    subject="Weekly report",
                    sender="you@corp.example",
                    received=now - timedelta(days=6),
                    is_read=True,
                    has_attachments=True,
                    to=["team@corp.example"],
                    cc=[],
                    body_text=_LOREM,
                ),
            ],
            "drafts": [
                MessageDetail(
                    id="d1",
                    changekey="c1",
                    subject="(untitled)",
                    sender="you@corp.example",
                    received=None,
                    is_read=True,
                    has_attachments=False,
                    to=[],
                    cc=[],
                    body_text="",
                ),
            ],
            "archive": [
                MessageDetail(
                    id="a1",
                    changekey="c1",
                    subject="Old thread",
                    sender="someone@corp.example",
                    received=now - timedelta(days=90),
                    is_read=True,
                    has_attachments=False,
                    to=["you@corp.example"],
                    cc=[],
                    body_text=_LOREM,
                ),
            ],
        }
        for msgs in self._messages.values():  # every demo message gets an Internet Message-ID
            for m in msgs:
                m.internet_message_id = m.internet_message_id or f"<{m.id}@demo.corp.example>"
                m.names = {a: _NAMES[a] for a in [m.sender, *m.to, *m.cc] if a in _NAMES}

    def list_folders(self) -> list[FolderSummary]:
        return list(self._folders)

    def find_message(
        self, internet_message_id: str, hint_folder_id: str | None = None
    ) -> MovedMessage | None:
        order = ([hint_folder_id] if hint_folder_id else []) + [
            f for f in self._messages if f != hint_folder_id
        ]
        for folder_id in order:
            for m in self._messages.get(folder_id, []):
                if m.internet_message_id == internet_message_id:
                    return MovedMessage(folder_id=folder_id, message_id=m.id)
        return None

    def default_folder_id(self) -> str:
        return "inbox"

    def list_messages(
        self, folder_id: str, offset: int = 0, limit: int | None = None
    ) -> list[MessageSummary]:
        msgs = self._messages.get(folder_id, [])
        limit = limit or self.page_size
        return [_summarize_message(m, folder_id) for m in msgs[offset : offset + limit]]

    def message_position(self, folder_id: str, message_id: str) -> int | None:
        ids = [m.id for m in self._messages.get(folder_id, [])]
        return ids.index(message_id) if message_id in ids else None

    def find_people(self, query: str) -> list[tuple[str, str]]:
        """Like Exchange's ResolveNames over a small demo directory: every
        word of the query in the name or address."""
        words = query.casefold().split()
        if not words:
            return []
        people = {**_NAMES, **{p.email: p.name for p in DEMO_PEOPLE}}
        return [
            (name, email)
            for email, name in people.items()
            if all(w in f"{name} {email}".casefold() for w in words)
        ]

    def sent_folder_id(self) -> str:
        return "sent"

    def drafts_folder_id(self) -> str:
        return "drafts"

    def get_message(self, folder_id: str, message_id: str) -> MessageDetail:
        for m in self._messages.get(folder_id, []):
            if m.id == message_id:
                return m
        raise KeyError(message_id)

    def mark_read(self, folder_id: str, message_id: str, read: bool = True) -> None:
        m = self.get_message(folder_id, message_id)
        m.is_read = read

    def move_message(self, folder_id: str, message_id: str, dest_folder_id: str) -> MovedMessage:
        moving = self.get_message(folder_id, message_id)
        self._messages[folder_id] = [m for m in self._messages[folder_id] if m.id != message_id]
        dest = self._messages.setdefault(dest_folder_id, [])
        dest.append(moving)
        dest.sort(key=lambda m: m.received or datetime.min, reverse=True)
        return MovedMessage(folder_id=dest_folder_id, message_id=message_id)

    def delete_message(self, folder_id: str, message_id: str) -> MovedMessage | None:
        if folder_id == "trash":
            self.get_message(folder_id, message_id)  # KeyError if missing, like the live client
            self._messages["trash"] = [m for m in self._messages["trash"] if m.id != message_id]
            return None
        return self.move_message(folder_id, message_id, "trash")

    def archive_message(self, folder_id: str, message_id: str) -> MovedMessage:
        return self.move_message(folder_id, message_id, "archive")

    def respond_to_invite(
        self,
        folder_id: str,
        message_id: str,
        response: str,
        note: str = "",
        send: bool = True,
        proposed=None,
    ) -> None:
        m = self.get_message(folder_id, message_id)
        if m.meeting is None or m.meeting.kind != "invite":
            raise ValueError("not a meeting invite")
        self.invite_responses.append(
            {"id": message_id, "response": response, "note": note, "send": send}
            | ({"proposed": proposed} if proposed else {})
        )
        m.meeting.my_response = {
            "accept": "Accept",
            "tentative": "Tentative",
            "decline": "Decline",
        }[response]
        m.changekey += "+"
        if self.calendar is not None:
            self.calendar.answer_invite(m.id, m.subject, m.meeting, response)

    def remove_cancelled_meeting(self, folder_id: str, message_id: str) -> bool:
        m = self.get_message(folder_id, message_id)
        if self.calendar is None or m.meeting is None or not m.meeting.calendar_item_id:
            return False
        return self.calendar.remove_event(m.meeting.calendar_item_id)

    def send_mail(self, to, subject, body, cc=None, attachments=None) -> None:
        self.sent.append(
            {
                "to": to,
                "subject": subject,
                "body": body,
                "cc": cc or [],
                **_name_attachments(attachments),
            }
        )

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
        self.get_message(folder_id, message_id)  # KeyError if missing, like the live client
        self.sent.append(
            {
                "in_reply_to": message_id,
                "to": to,
                "cc": cc or [],
                "subject": subject,
                "body": body,
                "reply_all": reply_all,
                "full_body": full_body,
                **_name_attachments(attachments),
            }
        )

    def forward(self, folder_id, message_id, subject, body, to, cc=None, attachments=None) -> None:
        self.get_message(folder_id, message_id)  # KeyError if missing, like the live client
        self.sent.append(
            {
                "forward_of": message_id,
                "to": to,
                "cc": cc or [],
                "subject": subject,
                "body": body,
                **_name_attachments(attachments),
            }
        )

    def save_forward_draft(
        self, folder_id, message_id, subject, body, to=None, cc=None, attachments=None
    ) -> None:
        original = self.get_message(folder_id, message_id)
        # As Exchange saves it: the original below what you wrote, with its
        # attachments and yours.
        draft_id = self._add_draft(
            subject, f"{body}\n\n{original.body_text}", to or [], cc or [], attachments
        )
        if self._attachments.get(message_id):
            self._attachments[draft_id] = [
                *self._attachments[message_id],
                *self._attachments.get(draft_id, []),
            ]
            self.get_message("drafts", draft_id).has_attachments = True

    my_address = "you@corp.example"

    def search(self, query: str, folder_id: str, limit: int = 50) -> list[MessageSummary]:
        """Like Exchange's, in one folder: every word in the subject, sender
        or text, also as the start of a longer word."""
        words = query.casefold().split()
        out = []
        for m in self._messages.get(folder_id, []):
            haystack = f"{m.subject} {m.sender} {m.body_text}".casefold()
            if words and all(
                any(w.startswith(word) for w in haystack.split()) or word in haystack
                for word in words
            ):
                out.append(_summarize_message(m, folder_id))
        out.sort(key=lambda m: m.received or datetime.min, reverse=True)
        return out[:limit]

    def find_conversation(self, conversation_id: str) -> list[MessageSummary]:
        """Find every email of a conversation, in any folder (like the live client).

        Parameters
        ----------
        conversation_id : str
            The conversation's id.

        Returns
        -------
        list[MessageSummary]
            The emails, newest first, each with its folder as ``folder_id``.
        """
        found = [
            _summarize_message(m, folder_id)
            for folder_id, msgs in self._messages.items()
            for m in msgs
            if m.conversation_id == conversation_id
        ]
        return sorted(found, key=lambda m: m.received or datetime.min, reverse=True)

    def find_in_conversations(
        self, folder_id: str, conversation_ids: list[str], since: datetime | None = None
    ) -> list[MessageSummary]:
        """Find the emails of some conversations in one folder (like the live client).

        Parameters
        ----------
        folder_id : str
            The folder to look in.
        conversation_ids : list[str]
            The conversations' ids.
        since : datetime or None
            Only emails received at or after this time.

        Returns
        -------
        list[MessageSummary]
            The emails, newest first.
        """
        wanted = set(conversation_ids)
        found = [
            _summarize_message(m, folder_id)
            for m in self._messages.get(folder_id, [])
            if m.conversation_id in wanted
            and (since is None or m.received is None or m.received >= since)
        ]
        return sorted(found, key=lambda m: m.received or datetime.min, reverse=True)

    def save_draft(self, to, subject, body, cc=None, attachments=None) -> None:
        self._add_draft(subject, body, to or [], cc or [], attachments)

    def save_reply_draft(
        self,
        folder_id,
        message_id,
        subject,
        body,
        to=None,
        reply_all=False,
        cc=None,
        full_body=False,
        attachments=None,
    ) -> None:
        original = self.get_message(
            folder_id, message_id
        )  # KeyError if missing, like the live client
        if not to and not cc:  # as Exchange would pick them
            to = [original.sender, *original.to] if reply_all else [original.sender]
            cc = list(original.cc) if reply_all else []
        # As Exchange saves it: the original below what you wrote (unless
        # the body, with its inline-answered quote, replaced it all).
        self._add_draft(
            subject,
            body if full_body else f"{body}\n\n{original.body_text}",
            to or [],
            cc or [],
            attachments,
        )

    def update_draft(self, folder_id, message_id, to, cc, subject, body) -> None:
        m = self.get_message(folder_id, message_id)
        m.to, m.cc, m.subject, m.body_text = list(to), list(cc), subject or "(no subject)", body
        m.changekey += "+"

    def send_draft(self, folder_id, message_id, to, cc, subject, body) -> None:
        self.update_draft(folder_id, message_id, to, cc, subject, body)
        m = self.get_message(folder_id, message_id)
        self._messages[folder_id] = [x for x in self._messages[folder_id] if x.id != message_id]
        m.received = datetime.now()
        self._messages["sent"].insert(0, m)
        self.sent.append(
            {"draft": message_id, "to": list(to), "cc": list(cc), "subject": subject, "body": body}
        )

    def _add_draft(
        self,
        subject: str,
        body: str,
        to: list[str],
        cc: list[str],
        attachments: list[Path] | None = None,
    ) -> str:
        """Put a new draft at the top of Drafts, with the files given
        attached (read now, as Exchange would).

        Returns
        -------
        str
            The draft's id.
        """
        n = len(self._messages["drafts"]) + 1
        draft_id = f"d{n}-{len(self.sent)}"
        if attachments:
            self._attachments[draft_id] = [read_attachment_file(p) for p in attachments]
        self._messages["drafts"].insert(
            0,
            MessageDetail(
                id=draft_id,
                changekey="c1",
                subject=subject or "(no subject)",
                sender="you@corp.example",
                received=datetime.now(),
                is_read=True,
                has_attachments=bool(attachments),
                to=list(to),
                cc=list(cc),
                body_text=body,
                internet_message_id=f"<draft{n}@demo.corp.example>",
            ),
        )
        return draft_id

    def list_attachments(self, folder_id: str, message_id: str) -> list[AttachmentSummary]:
        out = []
        for name, content_type, content in self._attachments.get(message_id, []):
            out.append(
                AttachmentSummary(
                    id=f"{message_id}:{name}",
                    name=name,
                    content_type=content_type,
                    size=len(content),
                    is_file=True,
                )
            )
        return out

    def save_attachment(
        self, folder_id: str, message_id: str, attachment_id: str, dest_dir, progress=None
    ) -> Path:
        from pathlib import Path

        for name, _content_type, content in self._attachments.get(message_id, []):
            if f"{message_id}:{name}" == attachment_id or name == attachment_id:
                dest_dir = Path(dest_dir)
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest_path = _unique_path(dest_dir / safe_filename(name))
                dest_path.write_bytes(content)
                if progress is not None:
                    progress(len(content), len(content))
                return dest_path
        raise LookupError(f"No attachment with id {attachment_id!r} on this message")


class DemoCalendarClient:
    def __init__(self):
        now = datetime.now()
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        self._events = [
            EventSummary(
                id="e1",
                changekey="c1",
                subject="Standup",
                start=today.replace(hour=9),
                end=today.replace(hour=9, minute=15),
                location="Zoom",
                organizer="you@corp.example",
                is_all_day=False,
            ),
            EventSummary(
                id="e2",
                changekey="c2",
                subject="1:1 with manager",
                start=today.replace(hour=14),
                end=today.replace(hour=14, minute=30),
                location="Room 4B",
                organizer="boss@corp.example",
                is_all_day=False,
            ),
            EventSummary(
                id="e3",
                changekey="c3",
                subject="Company holiday",
                start=today + timedelta(days=3),
                end=today + timedelta(days=4),
                location="",
                organizer="hr@corp.example",
                is_all_day=True,
                show_as="OOF",
            ),
            EventSummary(  # cancelled by the demo cancellation "can1"
                id="e4",
                changekey="c4",
                subject="Friday retro",
                start=today + timedelta(days=1, hours=15),
                end=today + timedelta(days=1, hours=16),
                location="Aquarium",
                organizer="colleague@corp.example",
                is_all_day=False,
            ),
        ]

        self.my_responses: dict[
            str, str
        ] = {}  # event id -> your answer, once changed (respond_to_event)
        self.event_responses: list[dict] = []  # every answer given, for tests
        # event id -> what `calendar invite` added (required/optional/resources/sent)
        self.invited: dict[str, dict[str, list[str]]] = {}

        # Room bookings, keyed by room address. Room 4B is taken during the
        # 1:1 above; like real Exchange rooms, the subject shown is the
        # organizer's name.
        self.room_bookings: dict[str, list[BusySlot]] = {
            "room-4b@corp.example": [
                BusySlot(
                    today.replace(hour=14), today.replace(hour=14, minute=30), "Busy", "Boss Person"
                )
            ],
        }

    def list_events(self, start: datetime, end: datetime) -> list[EventSummary]:
        return [e for e in self._events if e.start < end and e.end > start]

    # The demo 1:1 is a Teams meeting (T joins it); the others aren't. The
    # retro has a few people invited, who answered differently.
    EVENT_DETAILS = {
        "e2": (
            ["boss@corp.example"],
            "Microsoft Teams meeting\nJoin: "
            "https://teams.microsoft.com/l/meetup-join/19%3ameeting_demo%40thread.v2/0?context=%7b%7d\n",
        ),
        "e4": (
            ["you@corp.example", "dev1@corp.example", "dev2@corp.example", "pm@corp.example"],
            "What went well, what didn't, what we change next sprint.\n\n"
            "Board: https://wiki.corp.example/team/retro\n",
        ),
    }
    EVENT_RESPONSES = {
        "e2": ({"boss@corp.example": "Organizer"}, [], "Accept"),
        "e4": (
            {
                "you@corp.example": "Accept",
                "dev1@corp.example": "Accept",
                "dev2@corp.example": "Decline",
                "pm@corp.example": "NoResponseReceived",
                "aquarium@corp.example": "Accept",
            },
            ["pm@corp.example"],
            "Accept",
        ),
    }
    EVENT_NAMES = {
        "dev1@corp.example": "Dana Devlin",
        "dev2@corp.example": "Sam Okafor",
        "pm@corp.example": "Priya Mehta",
        "aquarium@corp.example": "Aquarium (8 seats)",
    }

    def get_event(self, event_id: str) -> EventDetail:
        e = next(e for e in self._events if e.id == event_id)
        attendees, body = self.EVENT_DETAILS.get(event_id, ([], ""))
        responses, optional, mine = self.EVENT_RESPONSES.get(event_id, ({}, [], ""))
        mine = self.my_responses.get(event_id, mine)
        return EventDetail(
            e.id,
            e.changekey,
            e.subject,
            e.start,
            e.end,
            e.location,
            e.organizer,
            e.is_all_day,
            show_as=e.show_as,
            attendees=list(attendees),
            resources=["aquarium@corp.example"] if event_id == "e4" else [],
            body_text=body,
            optional_attendees=list(optional),
            responses=dict(responses),
            names=dict(self.EVENT_NAMES),
            my_response=mine,
            is_meeting=bool(attendees),
        )

    def respond_to_event(
        self, event_id: str, response: str, note: str = "", send: bool = True, proposed=None
    ) -> None:
        """Like Exchange: the answer is recorded; a declined meeting leaves the calendar."""
        self.event_responses.append(
            {
                "event_id": event_id,
                "response": response,
                "note": note,
                "send": send,
                "proposed": proposed,
            }
        )
        if response == "decline":
            self._events = [e for e in self._events if e.id != event_id]
        else:
            self.my_responses[event_id] = {"accept": "Accept", "tentative": "Tentative"}[response]

    def answer_invite(
        self, invite_id: str, subject: str, meeting: MeetingInfo, response: str
    ) -> None:
        """Accepted / tentative: the meeting is in the calendar; declined: it isn't."""
        event_id = f"e-{invite_id}"
        self._events = [e for e in self._events if e.id != event_id]
        if response != "decline":
            self._events.append(
                EventSummary(
                    id=event_id,
                    changekey="c1",
                    subject=subject,
                    start=meeting.start,
                    end=meeting.end,
                    location=meeting.location,
                    organizer=meeting.organizer,
                    is_all_day=meeting.is_all_day,
                )
            )

    def remove_event(self, event_id: str) -> bool:
        before = len(self._events)
        self._events = [e for e in self._events if e.id != event_id]
        return len(self._events) < before

    def search_rooms(self, query: str) -> list[RoomMatch]:
        needle = query.strip().casefold()
        if not needle:
            return []
        hits = [
            RoomMatch(r, "room list")
            for r in DEMO_ROOM_LISTS
            if needle in r.name.casefold() or needle in r.email.casefold()
        ]
        hits += [RoomMatch(r, "directory") for r in DEMO_PEOPLE if needle in r.name.casefold()]
        return hits

    def rooms_day(self, rooms: list[Room], day) -> RoomsDay:
        start = datetime.combine(day, datetime.min.time())
        end = start + timedelta(days=1)
        out = []
        for room in rooms:
            busy = [
                b
                for b in self.room_bookings.get(room.email, [])
                if b.busy_type in BLOCKING_BUSY_TYPES and b.start < end and b.end > start
            ]
            out.append(RoomAvailability(room=room, free=not busy, busy=busy))
        return RoomsDay(day=day, work_hours=None, rooms=out)  # None: UI falls back to 08:00-17:00

    def people_free_busy(
        self, emails: list[str], start: datetime, end: datetime
    ) -> list[RoomAvailability]:
        """The demo boss is in the 1:1 (14:00-14:30) every day; everyone else is free."""
        out = []
        for email in emails:
            busy = [
                b
                for b in self.people_bookings(email, start, end)
                if b.busy_type in BLOCKING_BUSY_TYPES and b.start < end and b.end > start
            ]
            out.append(RoomAvailability(room=Room(email, email), free=not busy, busy=busy))
        return out

    def people_bookings(self, email: str, start: datetime, end: datetime) -> list[BusySlot]:
        if email.casefold() != "boss@corp.example":
            return []
        days = range((end.date() - start.date()).days + 1)
        first = datetime.combine(start.date(), datetime.min.time())
        return [
            BusySlot(
                day.replace(hour=14), day.replace(hour=14, minute=30), "Busy", "1:1 with manager"
            )
            for day in (first + timedelta(days=i) for i in days)
        ]

    def create_event(
        self,
        subject,
        start,
        end,
        location="",
        body="",
        resources=None,
        is_all_day=False,
        attendees=None,
    ) -> None:
        self.last_created_attendees = list(attendees or [])
        self._events.append(
            EventSummary(
                id=f"e{len(self._events) + 1}",
                changekey="c1",
                subject=subject,
                start=start,
                end=end,
                location=location,
                organizer="you@corp.example",
                is_all_day=is_all_day,
            )
        )
        self.last_created_body = body
        for email in resources or []:  # the demo rooms always accept
            self.room_bookings.setdefault(email, []).append(
                BusySlot(start, end, "Busy", "Demo User")
            )

    def save_new_event(
        self,
        fields: dict,
        send_invitations: bool = False,
        skip_occurrences: list[int] | None = None,
    ) -> str:
        """Add an event as `ewstui calendar add` does (see
        CalendarClient.save_new_event), in the demo's naive local time. A
        series is added as its occurrences (without the skipped ones), all
        with the same id.

        Parameters
        ----------
        fields : dict
            ``CalendarItem`` fields.
        send_invitations : bool
            Recorded in ``last_saved_event``; nothing is sent.
        skip_occurrences : list[int] or None
            1-based numbers of a series' occurrences to leave out.

        Returns
        -------
        str
            The new event's id.
        """
        start = datetime.fromtimestamp(fields["start"].timestamp())
        end = datetime.fromtimestamp(fields["end"].timestamp())
        event_id = f"e{len(self._events) + 1}"
        offsets = [timedelta(0)]
        recurrence = fields.get("recurrence")
        if recurrence is not None:
            from exchangelib.recurrence import WeeklyPattern

            weekly = isinstance(recurrence.pattern, WeeklyPattern)
            step = recurrence.pattern.interval * (7 if weekly else 1)
            boundary = recurrence.boundary
            last = getattr(boundary, "end", None)
            number = getattr(boundary, "number", None)
            offsets = []
            while (number is None or len(offsets) < number) and (
                last is None or (start + timedelta(days=step * len(offsets))).date() <= last
            ):
                offsets.append(timedelta(days=step * len(offsets)))
            skipped = set(skip_occurrences or [])
            offsets = [o for i, o in enumerate(offsets, 1) if i not in skipped]
        for offset in offsets:
            self._events.append(
                EventSummary(
                    id=event_id,
                    changekey="c1",
                    subject=fields["subject"],
                    start=start + offset,
                    end=end + offset,
                    location=fields.get("location") or "",
                    organizer="you@corp.example",
                    is_all_day=fields["is_all_day"],
                    show_as=fields["legacy_free_busy_status"],
                )
            )
        self.last_saved_event = {
            **fields,
            "send_invitations": send_invitations,
            "skip_occurrences": list(skip_occurrences or []),
        }
        return event_id

    def get_invite_target(self, event_id: str) -> InviteTarget:
        """Describe an event as CalendarClient.get_invite_target does; a
        demo series is the first of its occurrences (they share an id).

        Parameters
        ----------
        event_id : str
            The event's id.

        Returns
        -------
        InviteTarget
        """
        occurrences = [e for e in self._events if e.id == event_id]
        added = self.invited.get(event_id, {})
        return InviteTarget(
            subject=occurrences[0].subject,
            start=occurrences[0].start,
            is_series=len(occurrences) > 1,
            location=occurrences[0].location,
            is_online_meeting=False,
            required=list(added.get("required", [])),
            optional=list(added.get("optional", [])),
            resources=list(added.get("resources", [])),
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
        """Record what ``calendar invite`` adds (see
        CalendarClient.add_to_event); nothing is sent.

        Parameters
        ----------
        event_id : str
            The event's id.
        required, optional, resources : list[str]
            Addresses added.
        location : str or None
            New location; None leaves it.
        send_invitations : bool
            Recorded in ``invited``.
        """
        added = self.invited.setdefault(
            event_id, {"required": [], "optional": [], "resources": [], "sent": []}
        )
        added["required"] += required
        added["optional"] += optional
        added["resources"] += resources
        if send_invitations:
            added["sent"] += [*required, *optional, *resources]
        if location is not None:
            for i, e in enumerate(self._events):
                if e.id == event_id:
                    self._events[i] = replace(e, location=location)

    def delete_event(self, event_id: str) -> None:
        self._events = [e for e in self._events if e.id != event_id]
