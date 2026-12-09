from __future__ import annotations

import functools
import logging
import re
import threading
import time as time_module
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical
from textual.css.query import NoMatches
from textual.widgets import Input, Tab, Tabs
from textual.widgets.data_table import RowDoesNotExist
from textual.worker import get_current_worker

from . import clipboard, config_file, connection, teams
from .compose_markdown import convert_html_to_markdown
from .config import Config
from .event_detail import EventDetailScreen, build_meeting_info
from .event_panel import EventFromEmailPanel
from .ews_client import CalendarClient, EventDetail, MailClient, MovedMessage
from .folder_picker import MoveToFolderScreen
from .goto_date import GoToDateScreen
from .invites import when_text
from .keymap import INVITE_HINTS, STATUS_HINTS
from .links import LinkPickerScreen, extract_links, open_link
from .message_cache import MessageCache
from .opener import OpenError, open_with_default_app
from .path_picker import PathPickerScreen
from .path_picker import display as display_path
from .priority_store import PriorityStore, note_with_dates, split_note
from .recipients import format_person, format_recipients, parse_recipients, reply_recipients  # noqa: F401 - re-exported
from .room_grid import FindRoomScreen
from .screens import (
    AddNoteScreen,
    AskAgentScreen,
    AttachmentListScreen,
    ComposeScreen,
    ConfirmScreen,
    HelpScreen,
    InviteResponseScreen,
    NewEventScreen,
    NoteResult,
    choose_new_event_start,
)
from .theme import MUTED_SLATE, THEMES
from .widgets.calendar_view import CalendarView, working_week_start
from .widgets.chrome import StatusBar, TopBar
from .widgets.date_picker import DatePicker
from .widgets.folder_list import FolderList
from .widgets.message_table import MessageTable
from .widgets.preview import PreviewPane
from .widgets.priority_view import PriorityView
from .widgets.search_bar import SearchBar
from .widgets.week_grid import WeekGrid

log = logging.getLogger(__name__)

# How often the open priority view checks todo.txt for outside edits (a stat).
PRIORITY_WATCH_SECONDS = 1.0
# Prefetch the next few messages once the cursor has rested on one this long.
PREFETCH_DELAY = 0.5  # seconds
PREFETCH_COUNT = 2
# What answering an invite did, for the notice afterwards.
INVITE_DONE = {"accept": "Accepted", "tentative": "Tentatively accepted", "decline": "Declined"}
# Ask Exchange's search once typing has paused this long.
SEARCH_DELAY = 0.35  # seconds


def ews_guard(what: str):
    """For handlers that talk to Exchange on the UI thread: any error (a
    timeout through the gateway, a rejected request, ...) becomes a notice
    instead of an unhandled exception, which would crash the app."""

    def decorate(handler):
        @functools.wraps(handler)
        def wrapper(self, *args, **kwargs):
            try:
                return handler(self, *args, **kwargs)
            except Exception as e:  # noqa: BLE001 - surface anything, never crash
                log.warning("%s failed", what, exc_info=True)
                self.notify(f"{what} failed: {e}", severity="error", timeout=10)
                return None

        return wrapper

    return decorate


def _mb(n: int) -> str:
    """A byte count for the status bar: "0.4 MB", "12.3 MB"."""
    return f"{n / 1_000_000:.1f} MB"


def _local(dt: datetime) -> datetime:
    """A time from Exchange (UTC-aware) as this machine's local time."""
    return dt.astimezone() if dt.tzinfo is not None else dt


def format_original_below(detail: object) -> str:
    """Format an email the way Exchange puts it below a reply or forward.

    Shown read-only under the compose body, so you see what goes along:
    a From / Sent / To / Cc / Subject header, then the email's text.
    (Exchange adds the original itself, in its own formatting, so it
    isn't part of what you write.)

    Parameters
    ----------
    detail : object
        The email (a MessageDetail).

    Returns
    -------
    str
        The header and text.
    """
    names = getattr(detail, "names", None) or {}
    header = [f"From: {format_person(names.get(detail.sender, ''), detail.sender)}"]
    if detail.received:
        header.append(f"Sent: {_local(detail.received).strftime('%a %d %b %Y %H:%M')}")
    for label, addresses in (("To", detail.to), ("Cc", detail.cc)):
        if addresses:
            header.append(
                f"{label}: " + "; ".join(format_person(names.get(a, ""), a) for a in addresses)
            )
    header.append(f"Subject: {detail.subject}")
    return "\n".join(header) + "\n\n" + (detail.body_text or "")


def format_quote_block(detail: object) -> str:
    """Quote an email for a reply: its text with ``> `` before every line.

    An HTML email is quoted as Markdown converted from its HTML, so bold,
    links, lists etc. survive in the parts you keep; a plain-text one as
    its text.

    Parameters
    ----------
    detail : object
        The email (a MessageDetail).

    Returns
    -------
    str
        The quoted lines (``>`` alone on blank ones).
    """
    html = getattr(detail, "body_html", "")
    text = convert_html_to_markdown(html) if html else (detail.body_text or "").strip("\n")
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


def split_untouched_quote(body: str, quote_suffix: str) -> tuple[str, bool]:
    """Separate what was written from a reply's quote, if it wasn't edited.

    Parameters
    ----------
    body : str
        The reply as written in the compose view.
    quote_suffix : str
        The attribution line and quote the body was prefilled with.

    Returns
    -------
    tuple[str, bool]
        ``(text before the quote, True)`` when the body still ends with
        the quote exactly as prefilled: Exchange then adds the original
        itself, in its own formatting. Otherwise ``(body, False)``: the
        quote was edited (answered inline, trimmed, deleted), so the body
        is sent as written, and nothing is added.
    """
    stripped = body.rstrip()
    if stripped.endswith(quote_suffix.rstrip()):
        return stripped[: len(stripped) - len(quote_suffix.rstrip())].rstrip(), True
    return body, False


def _split_addresses(field: str) -> list[str]:
    """The To / Cc field's addresses: one per line (or comma / semicolon
    separated), plain or "Name <address>" (see recipients.py)."""
    return parse_recipients(field)


@dataclass
class UndoEntry:
    """A reversible mail action: `moved` is where the message is now,
    `original_folder_id` is where `u` puts it back.
    """

    verb: str  # past tense, for notifications: "deleted", "archived"
    subject: str
    original_folder_id: str
    moved: MovedMessage
    was_unread: bool = False  # so putting it back isn't reported as new mail


class EwstuiApp(App):
    """Terminal Exchange mail + calendar client, vim-ish bindings."""

    TITLE = "ewstui"
    # Textual's command palette isn't used, and its app-level Ctrl+p would
    # beat Ctrl+p (previous) in pickers like the move-to-folder screen.
    ENABLE_COMMAND_PALETTE = False

    # Colours all come from the theme (ewstui/theme.py: tuxedo's Muted
    # Slate / Nord): subdued $border lines between panes, panes on
    # $background, bars on $panel / $tux-statusbar.
    CSS = """
    Screen {
        background: $background;
    }
    ModalScreen {
        /* popups dim the view behind them instead of hiding it */
        background: $background 60%;
    }
    #modes {
        background: $panel;
        height: 2;
    }
    #modes Tab {
        padding: 0 2;
        color: $tux-dim;
    }
    #modes Tab.-active {
        background: $tux-mode-bg;
        color: $tux-mode-fg;
        text-style: bold;
    }
    #main {
        height: 1fr;
    }
    #folder-pane {
        width: 22%;
        border-right: solid $border;
        background: $background;
    }
    #folders {
        height: 1fr;
        background: $background;
    }
    #messages, #preview, #calendar, #calendar-week, #priority {
        background: $background;
    }
    /* Message list + reading pane, right of the folders. "columns": side
       by side; "stacked": list on top, email below (config `layout`). */
    #reading {
        width: 1fr;
        layout: horizontal;
    }
    #reading.stacked {
        layout: vertical;
    }
    #reading.columns #messages {
        width: 45%;
        border-right: solid $border;
    }
    #reading.stacked #messages {
        height: 40%;
        border-bottom: solid $border;
    }
    #preview {
        width: 1fr;
        height: 1fr;
        padding: 0 1;
    }
    #calendar, #calendar-week {
        height: 1fr;
    }
    #priority {
        height: 1fr;
    }
    .hidden {
        display: none;
    }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        # Replaces Textual's Ctrl+Q (a priority binding, so it comes before the
        # screens'): in the compose view it saves to Drafts and closes instead.
        Binding("ctrl+q", "quit_or_close", "Quit", show=False, priority=True),
        Binding("question_mark", "show_help", "Help"),
        Binding("1", "show_mail", "Mail"),
        Binding("2", "show_priority", "Priority"),
        Binding("3", "show_calendar", "Calendar"),
        Binding("w", "compose_new", "Compose"),
        Binding("u", "undo", "Undo"),
        Binding("U", "show_links", "Links", show=False),
        Binding("e", "toggle_recipients", "All recipients", show=False),
        Binding("i", "invite", "Answer invite", show=False),
        Binding("c", "event_from_email", "Calendar event from email", show=False),
        Binding("slash", "search", "Search", show=False),
        Binding("ctrl+l", "refresh", "Refresh"),
        Binding("tab", "focus_next", "Next pane", show=False),
        Binding("shift+tab", "focus_previous", "Prev pane", show=False),
    ]

    def __init__(self, mail_client: MailClient, calendar_client: CalendarClient, config: Config):
        super().__init__()
        self.mail_client = mail_client
        self.calendar_client = calendar_client
        self.config = config
        self.current_folder_id: str | None = None
        self.current_message_id: str | None = None
        # The calendar pane shows a working week, Monday-Friday; [ and ] move a week.
        self.calendar_range_start = datetime.combine(
            working_week_start(date.today()), datetime.min.time()
        )
        self.calendar_range_days = 5
        self.priority_store = PriorityStore(config.priority_file)
        # Session-only; most recent last. Not persisted across restarts. A
        # list entry is a visual-selection batch, undone as one.
        self.undo_stack: list[UndoEntry | list[UndoEntry]] = []
        # Folders mail was moved to with `m` this session, most recent first
        # (shown first in the picker).
        self._recent_move_targets: list[str] = []
        # Folders attachments were saved to with s this session, most recent first.
        self._recent_save_dirs: list[Path] = []
        # Emails being deleted/archived/moved in the background: already gone
        # from the list, and kept out of refreshes until the action is done.
        self._pending_removal: set[str] = set()
        self._in_flight: Counter[str] = Counter()  # "deleting" -> how many, for the status bar
        self._download_progress = ""  # e.g. "⇣ report.pdf 2.1/5.2 MB"
        self._bulk_lock = threading.Lock()
        self._quit_confirmed = False  # Ctrl+Q pressed once while an email was still sending
        # (entry key, folder id, message id, Message-ID) to show once the Mail
        # tab is active; see on_priority_view_entry_opened.
        self._pending_jump: tuple | None = None
        # (folder id, how many messages to list) when a jump needed more than
        # a page of that folder; kept (refreshes too) until another folder is picked.
        self._deeper_listing: tuple[str, int] | None = None
        self._message_cache = (
            MessageCache()
        )  # fully loaded messages, this session (see message_cache.py)
        # Your calendar on the days invites are for (the card's clashes and
        # day strip), by day; dropped on Ctrl+l and after answering an invite.
        self._invite_days: dict[date, list] = {}
        # Search (/) while its bar is open: "folder" (this folder's emails) or
        # "folders" (finding a folder by name), else None; the pending
        # Exchange search.
        self._search_scope: str | None = None
        self._search_timer = None
        self._prefetch_timer = None
        # What's on screen, so a refresh can tell what changed.
        self._folder_unread: dict[str, int] = {}
        # Unread emails you moved (archive, delete, move, undo) into a folder
        # that no refresh has seen yet: they aren't "New mail".
        self._own_unread_arrivals: Counter[str] = Counter()
        self._message_snapshot: list[tuple[str, bool]] = []
        self._last_refresh_failed = False

    def copy_to_clipboard(self, text: str) -> None:
        """Copy text to the clipboard: the app's own (what Ctrl+V / vim `p`
        put), the terminal's via OSC 52 (Textual's way) and, on macOS, the
        system clipboard via `pbcopy` too, since not every terminal (macOS
        Terminal, for one) honours OSC 52.

        Parameters
        ----------
        text : str
            The text to copy.
        """
        super().copy_to_clipboard(text)
        clipboard.copy_to_system_clipboard(text)

    # -- layout -------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield TopBar(id="topbar")
        modes = Tabs(
            Tab("1 Mail", id="mode-mail"),
            Tab("2 Priority", id="mode-priority"),
            Tab("3 Calendar", id="mode-calendar"),
            id="modes",
        )
        # Mode bar is click/hotkey driven only; keep it out of the
        # Tab/Shift+Tab pane cycle.
        modes.can_focus = False
        yield modes
        with Horizontal(id="main"):
            with Vertical(id="folder-pane"):  # (the all-folder search bar goes on top)
                yield FolderList(id="folders")
            with Container(id="reading", classes=self.config.layout):
                yield MessageTable(
                    id="messages", threaded=self.config.threads, date_groups=self.config.date_groups
                )
                yield PreviewPane(id="preview")
        yield CalendarView(id="calendar", classes="hidden")
        yield WeekGrid(id="calendar-week", classes="hidden")
        yield PriorityView(id="priority", classes="hidden")
        yield StatusBar(id="statusbar")

    def get_theme_variable_defaults(self) -> dict[str, str]:
        # Declare the custom $tux-* variables so the CSS parses under any theme.
        return {k: v for k, v in MUTED_SLATE.variables.items() if k.startswith("tux-")}

    def on_mount(self) -> None:
        for theme in THEMES.values():
            self.register_theme(theme)
        self.theme = self.config.theme
        self.query_one(TopBar).account = self.config.email or "demo"
        self._set_mode_status("mail")
        self.load_folders()
        if self.config.refresh_interval > 0:
            self.set_interval(self.config.refresh_interval * 60, self._background_refresh)
        self.set_interval(PRIORITY_WATCH_SECONDS, self._watch_priority_file)
        self.set_interval(1.0, self._show_connection_state)

    def _show_connection_state(self) -> None:
        """Status bar connection indicator (live mailbox only)."""
        if not connection.MONITOR.active:
            return
        try:
            self.query_one(StatusBar).conn = connection.MONITOR.state()
        except NoMatches:  # shutting down
            pass

    # -- data loading ---------------------------------------------------

    def load_folders(self) -> None:
        try:
            folders = self.mail_client.list_folders()
        except Exception as e:  # noqa: BLE001 - surface any EWS error to the user
            self.notify(f"Failed to load folders: {e}", severity="error", timeout=10)
            return
        if not folders:
            return
        folder_list = self.query_one("#folders", FolderList)
        folder_list.set_folders(folders, self.config.folder_prefs)
        folders = folder_list.folders or folders  # as listed: your order, hidden ones left out
        self._folder_unread = {f.id: f.unread_count for f in folders}
        # Open the Inbox, not the first row: live mailboxes list "Top of
        # Information Store" first. Fall back to the first folder if the
        # Inbox can't be resolved or isn't in the list.
        try:
            default_id = self.mail_client.default_folder_id()
        except Exception:  # noqa: BLE001
            log.warning("could not resolve the Inbox folder", exc_info=True)
            default_id = None
        if default_id not in {f.id for f in folders}:
            default_id = folders[0].id
        folder_list.highlight_folder(default_id)
        self.select_folder(default_id)

    def select_folder(self, folder_id: str) -> None:
        self.current_folder_id = folder_id
        self._drafts_folder_id()  # (known from here on: "edit draft" in Drafts)
        try:
            messages = self._fetch_messages(folder_id)
        except Exception as e:  # noqa: BLE001
            self.notify(f"Failed to load messages: {e}", severity="error", timeout=10)
            return
        messages = self._without_pending(messages)
        self.query_one("#messages", MessageTable).set_messages(
            messages,
            home_folder_id=folder_id,
            priorities=self.priority_store.priorities_by_message(),
        )
        self._message_snapshot = [(m.id, m.is_read) for m in messages]
        self._update_status()
        self.query_one("#preview", PreviewPane).clear()
        self.current_message_id = None

    def _without_pending(self, messages: list) -> list:
        """Leave out emails still being deleted/archived/moved, so a refresh
        that raced the action doesn't bring them back for a moment."""
        if not self._pending_removal:
            return messages
        return [m for m in messages if m.id not in self._pending_removal]

    def _fetch_messages(self, folder_id: str) -> list:
        """The folder's messages; in thread view also your replies from
        Sent Items that belong to those conversations (Outlook-style).
        Safe to call from the refresh worker thread.
        """
        messages = self.mail_client.list_messages(folder_id, limit=self._listing_limit(folder_id))
        if not self.query_one("#messages", MessageTable).threaded:
            return messages
        try:
            sent_id = self.mail_client.sent_folder_id()
            if sent_id == folder_id:
                return messages
            conversations = {m.conversation_id for m in messages if m.conversation_id}
            listed = {m.id for m in messages}
            # One page of recent Sent Items, matched on conversation here —
            # no server-side conversation filter needed.
            replies = [
                m
                for m in self.mail_client.list_messages(sent_id, limit=self.config.page_size)
                if m.conversation_id in conversations and m.id not in listed
            ]
        except Exception:  # noqa: BLE001 - threads still work without your replies
            log.warning("couldn't load Sent Items for threads", exc_info=True)
            return messages
        return messages + replies

    def _folder_of(self, message_id: str) -> str | None:
        """Where a listed message lives: usually the current folder, but a
        thread's replies from Sent Items live there."""
        return (
            self.query_one("#messages", MessageTable).folder_of(message_id)
            or self.current_folder_id
        )

    def on_message_table_threads_toggled(self, event: MessageTable.ThreadsToggled) -> None:
        table = self.query_one("#messages", MessageTable)
        table.threaded = event.threaded
        self.config.threads = event.threaded
        if not self.current_folder_id:
            return
        try:
            messages = self._fetch_messages(self.current_folder_id)
        except Exception as e:  # noqa: BLE001
            self.notify(f"Failed to load messages: {e}", severity="error", timeout=10)
            return
        table.set_messages(
            messages,
            keep_cursor_on=event.message_id,
            home_folder_id=self.current_folder_id,
            priorities=self.priority_store.priorities_by_message(),
        )
        self._message_snapshot = [(m.id, m.is_read) for m in messages]
        self._update_status()
        self.notify(
            "Thread view on (t to switch off)"
            if event.threaded
            else "Thread view off (t to switch on)"
        )

    def on_message_table_unprioritized_toggled(
        self, event: MessageTable.UnprioritizedToggled
    ) -> None:
        """F: say what the list now shows and update the header.

        Parameters
        ----------
        event : MessageTable.UnprioritizedToggled
            Whether only emails without a priority are shown now.

        Returns
        -------
        None
        """
        self._update_status()
        self.notify(
            "Showing only emails without a priority (F to show all)"
            if event.only
            else "Showing all emails (F for only those without a priority)"
        )

    # -- refresh (Ctrl+l, and every --refresh-interval minutes) ------------

    def action_refresh(self) -> None:
        mode = self.query_one("#modes", Tabs).active
        if mode == "mode-calendar":
            self.load_calendar_range()
        elif mode == "mode-priority":
            self.load_priority_list()
        else:
            self._invite_days.clear()  # invites' clashes are looked up again
            self._refresh_mail(manual=True)

    # Not `_auto_refresh`: Textual's DOMNode already uses that attribute.
    def _background_refresh(self) -> None:
        self._refresh_mail(manual=False)

    @work(thread=True, exclusive=True, group="refresh")
    def _refresh_mail(self, manual: bool) -> None:
        """Fetch in a thread so a slow server never freezes the UI; the
        result is applied on the UI thread by _apply_refresh.
        """
        worker = get_current_worker()
        folder_id = self.current_folder_id
        try:
            folders = self.mail_client.list_folders()
            messages = self._fetch_messages(folder_id) if folder_id else None
        except Exception as e:  # noqa: BLE001 - surface any EWS error to the user
            log.warning("refresh failed", exc_info=True)
            if not worker.is_cancelled:
                self.call_from_thread(self._refresh_failed, e, manual)
            return
        if not worker.is_cancelled:
            self.call_from_thread(self._apply_refresh, folder_id, folders, messages, manual)

    def _refresh_failed(self, error: Exception, manual: bool) -> None:
        # Auto-refresh keeps failing while offline; say so once, not every tick.
        if manual or not self._last_refresh_failed:
            self.notify(f"Refresh failed: {error}", severity="error", timeout=10)
        self._last_refresh_failed = True

    def _note_own_unread_arrival(self, folder_id: str) -> None:
        """Record that you just moved an unread email into `folder_id`
        (archive, delete, move or undo), so the next refresh doesn't
        report it as new mail.

        Parameters
        ----------
        folder_id : str
            The folder the email landed in.

        Returns
        -------
        None
        """
        self._own_unread_arrivals[folder_id] += 1

    def _count_new_unread(self, folder_id: str, gain: int) -> int:
        """How many of a folder's extra unread emails since the last
        refresh are new mail, i.e. not ones you moved there yourself.
        Your own arrivals are used up as a refresh sees them.

        Parameters
        ----------
        folder_id : str
            The folder.
        gain : int
            Its unread count now minus at the last refresh.

        Returns
        -------
        int
            The number of newly arrived unread emails (0 or more).
        """
        own = min(self._own_unread_arrivals[folder_id], max(gain, 0))
        self._own_unread_arrivals[folder_id] -= own
        if self._own_unread_arrivals[folder_id] <= 0:
            del self._own_unread_arrivals[folder_id]
        return gain - own

    def _apply_refresh(self, folder_id, folders, messages, manual: bool) -> None:
        self._last_refresh_failed = False
        if self.screen is not self.screen_stack[0]:
            return  # a modal (compose, help, ...) is open; the next refresh catches up

        hidden = self.query_one("#folders", FolderList).hidden_folder_ids
        gained = []
        for f in folders:
            if f.id not in self._folder_unread:
                continue
            n = self._count_new_unread(f.id, f.unread_count - self._folder_unread[f.id])
            if n > 0 and f.id not in hidden:
                gained.append((f.name, n))
        self._folder_unread = {f.id: f.unread_count for f in folders}
        if gained:
            self.notify("New mail: " + ", ".join(f"{name} (+{n})" for name, n in gained))
        elif manual:
            self.notify("No new mail")

        folder_list = self.query_one("#folders", FolderList)
        highlighted = folder_list.highlighted_folder_id()
        folder_list.set_folders(folders)
        if highlighted:
            folder_list.highlight_folder(highlighted)

        if messages is None or folder_id != self.current_folder_id:
            return  # user switched folders while we were fetching
        messages = self._without_pending(messages)
        snapshot = [(m.id, m.is_read) for m in messages]
        if snapshot == self._message_snapshot:
            return
        table = self.query_one("#messages", MessageTable)
        scroll_y = table.scroll_y  # the list stays where it is on screen
        # Nothing selected yet (e.g. folder was empty): a normal fill is fine.
        table.set_messages(
            messages,
            keep_cursor_on=table._current_message_id(),
            home_folder_id=folder_id,
            priorities=self.priority_store.priorities_by_message(),
        )
        table.keep_scroll(scroll_y)
        self._message_snapshot = snapshot
        self._update_status()

    def open_message(self, message_id: str) -> None:
        """Show a message in the reading pane: straight from the in-memory
        cache when it's there and up to date, otherwise fetched in a thread
        (so a slow server never freezes the UI; moving on cancels a fetch
        still in flight). Either way, the next few are then prefetched."""
        if not self.current_folder_id:
            return
        self.current_message_id = message_id
        self._update_status()  # e.g. "i answer invite" for an invite
        cached = self._previewed(message_id)
        if cached is not None:
            self._show_preview(message_id, cached)
            return
        self.query_one("#preview", PreviewPane).show_loading()
        self._load_preview(self._folder_of(message_id), message_id)

    @work(thread=True, exclusive=True, group="preview")
    def _load_preview(self, folder_id: str, message_id: str) -> None:
        worker = get_current_worker()
        try:
            detail = self.mail_client.get_message(folder_id, message_id)
        except Exception as e:  # noqa: BLE001
            if not worker.is_cancelled:
                self.call_from_thread(self._preview_failed, message_id, e)
            return
        if not worker.is_cancelled:
            self.call_from_thread(self._show_preview, message_id, detail)

    def _show_preview(self, message_id: str, detail) -> None:
        # Cached for revisits, reply, links and add-to-priority.
        self._message_cache.put(message_id, detail)
        if message_id == self.current_message_id:  # ignore a message the cursor already left
            self.query_one("#preview", PreviewPane).show_message(
                detail, self._get_invite_events(detail)
            )
            self._schedule_prefetch()
        # Priority entries added before ewstui stored Message-IDs get theirs
        # the first time the message is opened (no extra request needed).
        if getattr(detail, "internet_message_id", None):
            self.priority_store.remember_internet_id(message_id, detail.internet_message_id)

    # -- invites: your calendar on the meeting's days ---------------------------------

    def _get_invite_events(self, detail: object) -> list | None:
        """Your events on every day an invite covers if already looked up;
        otherwise None, and the lookup starts (the card fills in when it's
        back).

        Parameters
        ----------
        detail : object
            The message (a MessageDetail, or anything with `id` and
            `meeting`).

        Returns
        -------
        list or None
            Your events on the meeting's days (an event spanning several
            days comes once per day), or None if not an invite or not looked
            up yet.
        """
        meeting = getattr(detail, "meeting", None)
        if meeting is None or meeting.kind != "invite" or meeting.start is None:
            return None
        first = meeting.start.date()
        last = first
        if meeting.end is not None and meeting.end > meeting.start:
            # The day of the meeting's last moment: for an all-day one that
            # ends at midnight, the day before.
            last = max(first, (meeting.end - timedelta(microseconds=1)).date())
        days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
        if all(d in self._invite_days for d in days):
            return [e for d in days for e in self._invite_days[d]]
        self._load_invite_days(detail.id, first, last)
        return None

    @work(thread=True, exclusive=True, group="invite-day")
    def _load_invite_days(self, message_id: str, first: date, last: date) -> None:
        """Look up your calendar from `first` to `last` (both included) for
        an invite, and hand it to the card.

        Parameters
        ----------
        message_id : str
            The invite's message.
        first, last : date
            The days the meeting covers.

        Returns
        -------
        None
        """
        start = datetime.combine(first, time.min)
        end = datetime.combine(last + timedelta(days=1), time.min)
        try:
            events = self.calendar_client.list_events(start, end)
        except Exception as e:  # noqa: BLE001 - the invite still shows, just without clashes
            log.warning("looking up the calendar for an invite failed", exc_info=True)
            self.call_from_thread(
                self.notify, f"Couldn't check your calendar: {e}", severity="warning", timeout=8
            )
            return
        self.call_from_thread(self._show_invite_events, message_id, first, last, events)

    def _show_invite_events(self, message_id: str, first: date, last: date, events: list) -> None:
        """Remember your events on each of an invite's days, and show them
        on its card and in the respond popup if open.

        Parameters
        ----------
        message_id : str
            The invite's message.
        first, last : date
            The days looked up.
        events : list
            Your events overlapping those days.

        Returns
        -------
        None
        """
        for i in range((last - first).days + 1):
            day_start = datetime.combine(first + timedelta(days=i), time.min)
            day_end = day_start + timedelta(days=1)
            self._invite_days[day_start.date()] = [
                e for e in events if e.start < day_end and e.end > day_start
            ]
        try:
            self.query_one("#preview", PreviewPane).set_invite_events(message_id, events)
        except NoMatches:  # shutting down
            return
        if isinstance(self.screen, InviteResponseScreen):
            self.screen.set_events(events)

    # -- / : search this folder (message list) or all folders (folder pane) -----------

    def action_search(self) -> None:
        if self.query_one(StatusBar).mode != "MAIL":
            return
        bars = self.query(SearchBar)
        if bars:  # already searching: back to typing
            bars.first().focus()
            return
        # In the folder pane: find a folder by name; elsewhere: this folder's emails.
        scope = "folders" if isinstance(self.screen_stack[0].focused, FolderList) else "folder"
        if scope == "folder" and not self.current_folder_id:
            return
        self._search_scope = scope
        bar = SearchBar(scope)
        if scope == "folders":
            self.query_one("#folder-pane").mount(bar, before=self.query_one("#folders"))
        else:
            self.query_one("#reading").mount(bar, before=self.query_one("#messages"))
        bar.focus()
        self._update_status()

    @on(Input.Changed, "#search-bar")
    def _search_typed(self, event: Input.Changed) -> None:
        query = event.value.strip()
        if self._search_scope == "folders":
            self.query_one("#folders", FolderList).set_filter(query)
            return
        table = self.query_one("#messages", MessageTable)
        table.set_search(query)  # the loaded emails, at once
        if self._search_timer is not None:
            self._search_timer.stop()
        if len(query) >= 2:  # then Exchange's search, once you pause typing
            folder_id = self.current_folder_id
            self._search_timer = self.set_timer(
                SEARCH_DELAY, lambda: self._server_search(query, folder_id)
            )
        self._update_status()

    @work(thread=True, exclusive=True, group="search")
    def _server_search(self, query: str, folder_id: str) -> None:
        try:
            results = self.mail_client.search(query, folder_id)
        except Exception as e:  # noqa: BLE001 - the local matches still show
            log.warning("search failed", exc_info=True)
            self.call_from_thread(
                self.notify, f"Exchange's search failed: {e}", severity="warning", timeout=8
            )
            return
        self.call_from_thread(self._search_results, query, results)

    def _search_results(self, query: str, results: list) -> None:
        bars = self.query(SearchBar)
        if not bars or bars.first().value.strip() != query:
            return  # typed on since, or closed
        table = self.query_one("#messages", MessageTable)
        table.server_matches = {m.id for m in results}
        table.set_search(query, extra=results)
        self._update_status()

    def _rerun_search(self) -> None:
        """After a move/archive/delete on search results: the same search
        again, so the results are current (the email that left is gone)."""
        table = self.query_one("#messages", MessageTable)
        query = table.search
        if not query:
            return
        try:
            results = self.mail_client.search(query, self.current_folder_id)
        except Exception:  # noqa: BLE001
            log.warning("search failed", exc_info=True)
            results = []
        table.server_matches = {m.id for m in results}
        table.set_search(query, extra=results)

    def on_search_bar_to_results(self, event: SearchBar.ToResults) -> None:
        if self._search_scope != "folders":
            self.query_one("#messages", MessageTable).focus()
            return
        folders = self.query_one("#folders", FolderList)
        if event.open:  # Enter: open the best match
            folder_id = folders.highlighted_folder_id()
            if folder_id is None:
                self.bell()
                return
            self._open_found_folder(folder_id)
        else:  # ↓: choose among the matches
            folders.focus()

    def on_search_bar_closed(self, event: SearchBar.Closed) -> None:
        self._close_search()

    def on_message_table_search_cancelled(self, event: MessageTable.SearchCancelled) -> None:
        self._close_search()

    def on_folder_list_filter_cancelled(self, event: FolderList.FilterCancelled) -> None:
        self._close_search()

    def _open_found_folder(self, folder_id: str) -> None:
        """A folder found by name: open it, with the whole tree back and the
        cursor on it, focus in its emails."""
        self._close_search(refocus=False)
        folders = self.query_one("#folders", FolderList)
        folders.highlight_folder(folder_id)
        self.select_folder(folder_id)
        self.query_one("#messages", MessageTable).focus()

    def _close_search(self, refocus: bool = True) -> None:
        if self._search_scope is None:
            return
        scope, self._search_scope = self._search_scope, None
        if self._search_timer is not None:
            self._search_timer.stop()
        for bar in self.query(SearchBar):
            bar.remove()
        if scope == "folders":
            folders = self.query_one("#folders", FolderList)
            chosen = folders.highlighted_folder_id()
            folders.set_filter("")
            if chosen:  # the whole tree again, the cursor where it was in the matches
                folders.highlight_folder(chosen)
                self.call_after_refresh(folders.highlight_folder, chosen)
            if refocus:
                folders.focus()
            self._update_status()
            return
        table = self.query_one("#messages", MessageTable)
        table.server_matches = set()
        table.set_search("")
        if refocus:
            table.focus()
        self._update_status()

    # -- c: a calendar event from the email (save-the-dates without an invite) ---------

    def action_event_from_email(self) -> None:
        if self.query_one(StatusBar).mode != "MAIL":
            return
        existing = self.screen.query(EventFromEmailPanel)
        if existing:  # already open: back into it
            existing.first().query_one(DatePicker).focus()
            return
        detail = self._previewed(self.current_message_id) if self.current_message_id else None
        if detail is None:
            self.notify("Open an email first (or wait for it to load)")
            return
        # Right of the email, in the main area (header and status bar stay).
        me = getattr(self.mail_client, "my_address", "") or self.config.email or ""
        self.query_one("#main").mount(EventFromEmailPanel(detail, me=me))

    def on_event_from_email_panel_day_changed(self, event: EventFromEmailPanel.DayChanged) -> None:
        """Hand the panel your calendar on the chosen days, looking up the
        ones not looked up yet (in one call).

        Parameters
        ----------
        event : EventFromEmailPanel.DayChanged
            The first and last chosen day.

        Returns
        -------
        None
        """
        n = (event.last - event.first).days + 1
        days = [event.first + timedelta(days=i) for i in range(n)]
        missing = [d for d in days if d not in self._invite_days]
        for d in days:
            if d in self._invite_days:
                self._event_panel_day(d, self._invite_days[d])
        if missing:
            self._load_event_days(missing[0], missing[-1])

    @work(thread=True, exclusive=True, group="event-day")
    def _load_event_days(self, first: date, last: date) -> None:
        """Look up your calendar from `first` to `last` (both included) for
        the new-event panel, and hand it over day by day.

        Parameters
        ----------
        first, last : date
            The days to look up.

        Returns
        -------
        None
        """
        start = datetime.combine(first, time.min)
        end = datetime.combine(last + timedelta(days=1), time.min)
        try:
            events = self.calendar_client.list_events(start, end)
        except Exception:  # noqa: BLE001 - the panel works without it
            log.warning("looking up the calendar for a new event failed", exc_info=True)
            return
        for i in range((last - first).days + 1):
            day_start = start + timedelta(days=i)
            day_end = day_start + timedelta(days=1)
            on_day = [e for e in events if e.start < day_end and e.end > day_start]
            self.call_from_thread(self._event_panel_day, day_start.date(), on_day)

    def _event_panel_day(self, day: date, events: list) -> None:
        """Remember your events on `day` and hand them to the panel.

        Parameters
        ----------
        day : date
            The day looked up.
        events : list
            Your events overlapping that day.

        Returns
        -------
        None
        """
        self._invite_days[day] = events
        for panel in self.screen.query(EventFromEmailPanel):
            panel.set_day_events(day, events)

    def on_event_from_email_panel_submitted(self, event: EventFromEmailPanel.Submitted) -> None:
        panel = (
            event.control
            if isinstance(event.control, EventFromEmailPanel)
            else self.screen.query_one(EventFromEmailPanel)
        )
        detail = panel.detail
        body = event.values.get("notes")
        if body is None:  # your calendar only, notes not edited: the whole email
            received = f", {_local(detail.received):%a %d %b %Y %H:%M}" if detail.received else ""
            body = f"From the email “{detail.subject}” ({detail.sender}{received}):\n\n{detail.body_text or ''}"
        self._create_event_from_email({**event.values, "body": body})

    @work(thread=True, group="event-create")
    def _create_event_from_email(self, values: dict) -> None:
        try:
            self.calendar_client.create_event(
                subject=values["subject"],
                start=values["start"],
                end=values["end"],
                location=values["location"],
                body=values["body"],
                is_all_day=values["is_all_day"],
                attendees=values.get("attendees") or None,
                resources=[r.email for r in values.get("rooms", [])] or None,
            )
        except Exception as e:  # noqa: BLE001 - keep the panel, say why
            log.warning("creating an event from an email failed", exc_info=True)
            self.call_from_thread(
                self.notify, f"Creating the event failed: {e}", severity="error", timeout=10
            )
            return
        self.call_from_thread(self._event_created, values)

    def _event_created(self, values: dict) -> None:
        self._invite_days.clear()  # your calendar changed
        start, end = values["start"], values["end"]
        if values["is_all_day"]:
            days = (end - start).days
            when = f"{start:%a %d %b %Y}, all day" + (f" ({days} days)" if days > 1 else "")
        else:
            when = f"{start:%a %d %b %Y %H:%M}–{end:%H:%M}"
        n = len(values.get("attendees", []))
        rooms = ", ".join(r.name for r in values.get("rooms", []))
        if n or rooms:
            sent = [f"{n} attendee{'s' if n != 1 else ''}"] if n else []
            sent += [rooms] if rooms else []
            self.notify(f"“{values['subject']}”, {when}: invitation sent to {' and '.join(sent)}")
            self.load_calendar_range()
        else:
            self.notify(f"Added “{values['subject']}” to your calendar: {when}")
        self._close_event_panel()

    def on_event_from_email_panel_teams_requested(
        self, event: EventFromEmailPanel.TeamsRequested
    ) -> None:
        panel = (
            event.control
            if isinstance(event.control, EventFromEmailPanel)
            else self.screen.query_one(EventFromEmailPanel)
        )
        v = event.values
        self._schedule_in_teams(
            v["subject"],
            v["start"],
            v["end"],
            # rooms invited as attendees, which books them
            attendees=[*v["attendees"], *[r.email for r in v["rooms"]]] or None,
            location=v["location"],
            content=v["notes"] if v.get("notes") is not None else panel.detail.body_text or "",
        )
        self._close_event_panel()

    def on_event_from_email_panel_room_requested(
        self, event: EventFromEmailPanel.RoomRequested
    ) -> None:
        """Ctrl+R in the event-from-email panel: the room finder on its day,
        with its attendees; the slot picked goes back into the panel."""
        panel = (
            event.control
            if isinstance(event.control, EventFromEmailPanel)
            else self.screen.query_one(EventFromEmailPanel)
        )

        def _picked(result: dict | None) -> None:
            if result is None or not panel.is_attached:
                return
            panel.set_room(result["rooms"], result["start"], result["end"], result["attendees"])
            names = ", ".join(r.name for r in result["rooms"])
            self.notify(
                f"{names}, {result['start']:%a %d %b %H:%M}–{result['end']:%H:%M}: Ctrl+S books it"
            )

        finder = FindRoomScreen(
            self.config.rooms,
            self.calendar_client.rooms_day,
            today=event.day,
            search=self.calendar_client.search_rooms,
            on_room_added=self._save_found_room,
            free_busy=self.calendar_client.people_free_busy,
            me=getattr(self.mail_client, "my_address", "") or self.config.email or "",
            attendees=event.attendees,
            attendee_names=panel.detail.names,
            duration=event.duration,
        )
        self._give_people_lookup(finder)  # attendees: Tab / Ctrl+Space look a name up
        self.push_screen(finder, _picked)

    def on_event_from_email_panel_closed(self, event: EventFromEmailPanel.Closed) -> None:
        self._close_event_panel()

    def _close_event_panel(self) -> None:
        for panel in self.screen.query(EventFromEmailPanel):
            panel.remove()
        if self.query_one(StatusBar).mode == "MAIL":
            self.query_one("#preview", PreviewPane).focus()

    def action_invite(self) -> None:
        """i: answer the invite in the reading pane (or remove a cancelled
        meeting from your calendar)."""
        if self.query_one(StatusBar).mode != "MAIL" or not self.current_message_id:
            return
        message_id = self.current_message_id
        detail = self._previewed(message_id)
        if detail is None:
            self.notify("Still loading the email — try again in a moment")
            return
        meeting = getattr(detail, "meeting", None)
        if meeting is None:
            self.notify("Not a meeting invite")
            return
        folder_id = self._folder_of(message_id)
        if meeting.kind == "cancellation":
            if not meeting.calendar_item_id:
                self.notify("That meeting is already gone from your calendar")
                return
            when = when_text(meeting)

            def _on_confirm(yes: bool | None) -> None:
                if yes:
                    self._remove_cancelled(folder_id, detail)

            self.push_screen(
                ConfirmScreen(f"Remove “{detail.subject}” ({when}) from your calendar?"),
                _on_confirm,
            )
            return

        def _on_result(result: dict | None) -> None:
            if result is not None:
                self.notify(
                    "Sending your response…" if result["send"] else "Updating your calendar…",
                    timeout=3,
                )
                self._respond_to_invite(
                    folder_id,
                    detail,
                    result["response"],
                    result["note"],
                    result["send"],
                    result["proposed"],
                )

        organizer = (
            detail.names.get(meeting.organizer, meeting.organizer)
            if getattr(detail, "names", None)
            else meeting.organizer
        )
        self.push_screen(
            InviteResponseScreen(
                detail.subject, meeting, self._get_invite_events(detail), organizer_name=organizer
            ),
            _on_result,
        )

    @work(thread=True, group="invite-respond")
    def _respond_to_invite(
        self, folder_id: str, detail, response: str, note: str, send: bool, proposed=None
    ) -> None:
        try:
            self.mail_client.respond_to_invite(
                folder_id, detail.id, response, note=note, send=send, proposed=proposed
            )
        except Exception as e:  # noqa: BLE001
            log.warning("answering an invite failed", exc_info=True)
            self.call_from_thread(
                self.notify, f"Answering the invite failed: {e}", severity="error", timeout=10
            )
            return
        moved, error = self._archive_wherever(folder_id, detail)
        done = INVITE_DONE[response]
        if proposed:
            done += f", proposing {proposed[0]:%a %d %b %H:%M}–{proposed[1]:%H:%M}"
        self.call_from_thread(self._invite_done, detail, folder_id, done, send, moved, error)

    @work(thread=True, group="invite-respond")
    def _remove_cancelled(self, folder_id: str, detail) -> None:
        try:
            removed = self.mail_client.remove_cancelled_meeting(folder_id, detail.id)
        except Exception as e:  # noqa: BLE001
            log.warning("removing a cancelled meeting failed", exc_info=True)
            self.call_from_thread(
                self.notify, f"Removing the meeting failed: {e}", severity="error", timeout=10
            )
            return
        moved, error = self._archive_wherever(folder_id, detail)
        done = "Removed from your calendar" if removed else "It was already gone from your calendar"
        self.call_from_thread(self._invite_done, detail, folder_id, done, False, moved, error)

    def _archive_wherever(self, folder_id: str, detail):
        """Archive an answered invite / handled cancellation. Exchange may
        already have moved it (e.g. to Deleted Items), so find it by its
        Message-ID first. (worker thread) -> (MovedMessage | None, error)"""
        try:
            where = MovedMessage(folder_id, detail.id)
            if detail.internet_message_id:
                where = (
                    self.mail_client.find_message(detail.internet_message_id, folder_id) or where
                )
            moved = self.mail_client.archive_message(where.folder_id, where.message_id)
            if not detail.is_read:
                self.call_from_thread(self._note_own_unread_arrival, moved.folder_id)
            return moved, None
        except Exception as e:  # noqa: BLE001
            log.warning("archiving an answered invite failed", exc_info=True)
            return None, e

    def _invite_done(self, detail, folder_id: str, done: str, sent: bool, moved, error) -> None:
        self._invite_days.clear()  # your calendar changed
        self._message_cache.forget(detail.id)
        if sent:
            organizer = detail.meeting.organizer
            done += f" — response sent to {detail.names.get(organizer, organizer)}"
        if moved is not None:
            self.undo_stack.append(
                UndoEntry("archived", detail.subject, folder_id, moved, not detail.is_read)
            )
            self.priority_store.relocate(detail.id, moved.folder_id, moved.message_id)
            self.notify(
                f"{done}. Email archived (u brings it back; the calendar change stays).", timeout=8
            )
        else:
            self.notify(
                f"{done}, but archiving the email failed: {error}", severity="warning", timeout=10
            )
        self._refresh_keeping_row()

    def _previewed(self, message_id: str):
        """The full message from the in-memory cache, if it's there and its
        change key still matches what the message list says (so an email
        changed elsewhere is fetched again rather than shown stale)."""
        summary = self.query_one("#messages", MessageTable)._by_id.get(message_id)
        return self._message_cache.get(message_id, summary.changekey if summary else None)

    # -- prefetching the next messages ----------------------------------------------

    def _schedule_prefetch(self) -> None:
        """Once the cursor has rested on a message for PREFETCH_DELAY, fetch
        the next PREFETCH_COUNT in the background so j shows them at once."""
        if self._prefetch_timer is not None:
            self._prefetch_timer.stop()
        self._prefetch_timer = self.set_timer(PREFETCH_DELAY, self._start_prefetch)

    def _start_prefetch(self) -> None:
        try:
            table = self.query_one("#messages", MessageTable)
        except NoMatches:  # the timer fired while the app is shutting down
            return
        current = self.current_message_id
        if current is None:
            return
        todo = []
        for message_id in table.list_message_ids_after(
            current, PREFETCH_COUNT
        ):  # the next few emails
            if self._previewed(message_id) is None:
                todo.append((self._folder_of(message_id), message_id))
        if todo:
            self._set_prefetching(len(todo))
            self._prefetch(todo)

    @work(thread=True, exclusive=True, group="prefetch")
    def _prefetch(self, todo: list) -> None:
        worker = get_current_worker()
        with connection.background():  # not shown as waiting/problems in the status bar
            for i, (folder_id, message_id) in enumerate(todo):
                if worker.is_cancelled:  # the cursor moved on: a newer prefetch replaces this one
                    return
                try:
                    detail = self.mail_client.get_message(folder_id, message_id)
                except Exception:  # noqa: BLE001 - just a prefetch; fetched on demand later
                    log.info("prefetch failed", exc_info=True)
                    continue
                self.call_from_thread(self._message_cache.put, message_id, detail)
                self.call_from_thread(self._set_prefetching, len(todo) - i - 1)
        self.call_from_thread(self._set_prefetching, 0)

    def _set_prefetching(self, n: int) -> None:
        try:
            self.query_one(StatusBar).prefetching = n
        except NoMatches:  # shutting down
            pass

    def _preview_failed(self, message_id: str, error: Exception) -> None:
        if message_id == self.current_message_id:
            self.query_one("#preview", PreviewPane).clear()
            self.notify(f"Failed to load message: {error}", severity="error", timeout=10)

    def load_priority_list(self) -> None:
        view = self.query_one("#priority", PriorityView)
        current = view.current_entry()
        view.set_entries(self.priority_store.list_entries(email_only=True))
        if current is not None:
            view.select_matching(current)  # keep the cursor on the same item
        self._update_status()

    def _watch_priority_file(self) -> None:
        """Every PRIORITY_WATCH_SECONDS while the priority view is open:
        pick up edits made to todo.txt in another application."""
        try:
            mode = self.query_one(StatusBar).mode
        except NoMatches:  # the timer can fire while the app is shutting down
            return
        if mode != "PRIORITY" or not self.priority_store.changed_on_disk():
            return
        if self.query_one("#priority", PriorityView).in_visual_mode:
            return  # don't cancel a selection in progress; picked up on a later tick
        self._priorities_changed()  # reload the list, and the mail list's P column

    def load_calendar_range(self) -> None:
        start = self.calendar_range_start
        end = start + timedelta(days=self.calendar_range_days)
        try:
            events = self.calendar_client.list_events(start, end)
        except Exception as e:  # noqa: BLE001
            self.notify(f"Failed to load calendar: {e}", severity="error", timeout=10)
            return
        days = [start.date() + timedelta(days=i) for i in range(self.calendar_range_days)]
        self.query_one("#calendar", CalendarView).set_events(events, days)
        self.query_one("#calendar-week", WeekGrid).set_events(events, days)
        self._update_status()

    def _find_calendar_widget(self) -> CalendarView | WeekGrid:
        """Find the calendar tab's widget in use: the agenda list or the
        week grid (config `calendar_view`, v switches).

        Returns
        -------
        CalendarView or WeekGrid
            The widget.
        """
        if self.config.calendar_view == "week":
            return self.query_one("#calendar-week", WeekGrid)
        return self.query_one("#calendar", CalendarView)

    # -- mail pane events -------------------------------------------------

    def on_folder_list_folder_selected(self, event: FolderList.FolderSelected) -> None:
        self._close_search(refocus=False)  # another folder: a new start
        self._deeper_listing = None  # back to one page
        self.select_folder(event.folder.id)
        self.query_one("#messages", MessageTable).focus()

    def on_message_table_more_requested(self, event: MessageTable.MoreRequested) -> None:
        """j on the last row: the next page of older emails; G: the rest of
        the folder, then the cursor on its oldest. Nothing to do once the
        last listing came back short (the whole folder is loaded)."""
        folder_id = self.current_folder_id
        if not folder_id:
            return
        table = self.query_one("#messages", MessageTable)
        loaded = sum(m.folder_id == folder_id for m in table._messages)
        if loaded < self._listing_limit(folder_id):
            return
        self.notify("Loading older emails…", timeout=3)
        self._load_more(folder_id, loaded, event.to_end)

    def _listing_limit(self, folder_id: str) -> int:
        """How many of the folder's emails _fetch_messages asks for."""
        limit = self.config.page_size
        if self._deeper_listing and self._deeper_listing[0] == folder_id:
            limit = max(limit, self._deeper_listing[1])
        return limit

    @work(thread=True, exclusive=True, group="more")
    def _load_more(self, folder_id: str, loaded: int, to_end: bool) -> None:
        total = next(
            (
                f.total_count
                for f in self.query_one("#folders", FolderList).folders
                if f.id == folder_id
            ),
            0,
        )
        limit = loaded + self.config.page_size
        if to_end:  # the folder's count may be stale: keep going until a listing comes back short
            limit = max(limit, total + self.config.page_size)
        before = self._deeper_listing
        try:
            while True:
                self._deeper_listing = (folder_id, limit)
                messages = self._fetch_messages(folder_id)
                if not to_end or sum(m.folder_id == folder_id for m in messages) < limit:
                    break
                limit *= 2
        except Exception as e:  # noqa: BLE001 - what's listed stays
            self._deeper_listing = before
            self.call_from_thread(
                self.notify, f"Loading older emails failed: {e}", severity="error", timeout=10
            )
            return
        self.call_from_thread(self._show_more, folder_id, messages, to_end)

    def _show_more(self, folder_id: str, messages: list, to_end: bool) -> None:
        if folder_id != self.current_folder_id:  # moved on meanwhile
            return
        table = self.query_one("#messages", MessageTable)
        messages = self._without_pending(messages)
        table.set_messages(
            messages,
            keep_cursor_on=self.current_message_id,
            home_folder_id=folder_id,
            priorities=self.priority_store.priorities_by_message(),
        )
        self._message_snapshot = [(m.id, m.is_read) for m in messages]
        if to_end and table.row_count:
            table.move_cursor(row=table.row_count - 1)  # opens it in the reading pane, like G
        self._update_status()

    def on_message_table_message_opened(self, event: MessageTable.MessageOpened) -> None:
        self.open_message(event.message_id)
        if event.explicit and self._folder_of(event.message_id) == self._drafts_folder_id():
            self._edit_draft(event.message_id)  # a draft: go on writing it
            return
        if event.explicit:
            self.query_one("#preview", PreviewPane).focus()

    def _drafts_folder_id(self) -> str | None:
        if not hasattr(self, "_drafts_id"):
            try:
                self._drafts_id = self.mail_client.drafts_folder_id()
            except Exception:  # noqa: BLE001 - then drafts just open like any email
                log.warning("couldn't find the Drafts folder", exc_info=True)
                self._drafts_id = None
        return self._drafts_id

    @ews_guard("Opening the draft")
    def _edit_draft(self, message_id: str) -> None:
        """Enter / o on a draft: the compose view with it filled in; Ctrl+S
        sends that draft, Ctrl+Q / :wq saves the changes into it."""
        folder_id = self._folder_of(message_id)
        detail = self._previewed(message_id) or self.mail_client.get_message(folder_id, message_id)

        def _fields(result: dict) -> dict:
            return {
                "to": _split_addresses(result["to"]),
                "cc": _split_addresses(result["cc"]),
                "subject": result["subject"],
                "body": result["body"],
            }

        def _send(result: dict) -> None:
            self.mail_client.send_draft(folder_id, message_id, **_fields(result))

        def _save(result: dict) -> None:  # (the Drafts list is refreshed after it)
            self.mail_client.update_draft(folder_id, message_id, **_fields(result))

        def _after(result: dict) -> None:  # sent or saved: the old copy is stale
            self._message_cache.forget(message_id)

        subject = "" if detail.subject == "(no subject)" else detail.subject
        self._compose_and_send(
            ComposeScreen(
                to=format_recipients(detail.to, detail.names),
                cc=format_recipients(detail.cc, detail.names),
                subject=subject,
                body=detail.body_text or "",
                context="Ctrl+S sends it, Ctrl+Q keeps it in Drafts",
                title="Draft",
            ),
            _send,
            sent_message="Draft sent",
            save_draft=_save,
            after=_after,
        )

    def on_message_table_focus_folders_requested(
        self, event: MessageTable.FocusFoldersRequested
    ) -> None:
        self.query_one("#folders", FolderList).focus()

    def on_preview_pane_focus_messages_requested(
        self, event: PreviewPane.FocusMessagesRequested
    ) -> None:
        self.query_one("#messages", MessageTable).focus()

    def on_message_table_reply_requested(self, event: MessageTable.ReplyRequested) -> None:
        if not self.current_folder_id:
            return
        folder_id = self._folder_of(event.message_id)
        self._with_message(
            folder_id,
            event.message_id,
            "Reply",
            lambda detail: self._open_reply(folder_id, event.message_id, event.reply_all, detail),
        )

    def on_message_table_forward_requested(self, event: MessageTable.ForwardRequested) -> None:
        if not self.current_folder_id:
            return
        folder_id = self._folder_of(event.message_id)
        self._with_message(
            folder_id,
            event.message_id,
            "Forward",
            lambda detail: self._open_forward(folder_id, event.message_id, detail),
        )

    def _with_message(self, folder_id: str, message_id: str, what: str, then) -> None:
        """`then(detail)` with the email: at once if the reading pane has
        it, else once it's fetched (without blocking the UI)."""
        cached = self._previewed(message_id)
        if cached is not None:
            then(cached)
            return
        self.notify("Loading the message…", timeout=3)
        self._fetch_then(folder_id, message_id, what, then)

    @work(thread=True, exclusive=True, group="reply")
    def _fetch_then(self, folder_id: str, message_id: str, what: str, then) -> None:
        try:
            detail = self.mail_client.get_message(folder_id, message_id)
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(
                self.notify,
                f"{what} failed: couldn't load the message: {e}",
                severity="error",
                timeout=10,
            )
            return
        self.call_from_thread(then, detail)

    def _open_forward(self, folder_id: str, message_id: str, detail) -> None:
        """The compose view for a forward: To empty (and focused), your note
        in the body, the original shown read-only under it. Exchange adds
        the original below your note, with its attachments, so it isn't
        part of the body too."""
        names = getattr(detail, "names", None) or {}
        name = names.get(detail.sender)
        who = f"{name} <{detail.sender}>" if name else detail.sender
        context = f"Forwarding {who}'s email — it goes along below what you write" + (
            ", with its attachments" if detail.has_attachments else ""
        )
        subject = (
            detail.subject
            if re.match(r"(?i)\s*(fw|fwd)\s*:", detail.subject)
            else f"Fwd: {detail.subject}"
        )
        quoted = format_original_below(detail)

        def _fields(result: dict) -> dict:
            return {
                "subject": result["subject"],
                "body": result["body"],
                "to": _split_addresses(result["to"]),
                "cc": _split_addresses(result["cc"]),
            }

        def _send(result: dict) -> None:
            fields = _fields(result)
            if not fields["to"] and not fields["cc"]:
                raise ValueError("who to? Put an address in To")
            self.mail_client.forward(folder_id, message_id, **fields)

        self._compose_and_send(
            ComposeScreen(subject=subject, context=context, title="Forward", quoted=quoted),
            _send,
            sent_message="Forwarded",
            save_draft=lambda result: self.mail_client.save_forward_draft(
                folder_id, message_id, **_fields(result)
            ),
        )

    def _open_reply(self, folder_id: str, message_id: str, reply_all: bool, detail) -> None:
        event = SimpleNamespace(message_id=message_id, reply_all=reply_all)
        name = (getattr(detail, "names", None) or {}).get(detail.sender)
        who = f"{name} <{detail.sender}>" if name else detail.sender
        when = _local(detail.received).strftime("%a %d %b %Y %H:%M") if detail.received else None
        # The original, quoted (as Markdown, so its formatting survives in
        # what you keep of it), under the usual attribution line. Left as
        # is, it's dropped on sending and Exchange adds the original itself
        # in full fidelity; edited (inline answers, trimmed), the whole body
        # is sent as written. See split_untouched_quote.
        attribution = f"On {when}, {who} wrote:" if when else f"{who} wrote:"
        quote_suffix = f"{attribution}\n{format_quote_block(detail)}"
        context = f"Replying to {who}" + (f" · sent {when}" if when else "")
        to, cc = reply_recipients(
            detail,
            reply_all,
            getattr(self.mail_client, "my_address", "") or self.config.email or "",
        )
        if reply_all:
            context += f" · to everyone ({len(to) + len(cc)})"

        def _fields(result: dict) -> dict:
            body, untouched = split_untouched_quote(result["body"], quote_suffix)
            return {
                "subject": result["subject"],
                "body": body,
                "full_body": not untouched,
                "to": _split_addresses(result["to"]),
                "cc": _split_addresses(result["cc"]),
                "reply_all": event.reply_all,
            }

        def _send(result: dict) -> None:
            self.mail_client.reply(folder_id, event.message_id, **_fields(result))

        def _save_draft(result: dict) -> None:
            self.mail_client.save_reply_draft(folder_id, event.message_id, **_fields(result))

        self._compose_and_send(
            ComposeScreen(
                to=format_recipients(to, detail.names),
                cc=format_recipients(cc, detail.names),
                subject=f"Re: {detail.subject}",
                body=f"\n\n{quote_suffix}",
                context=context,
            ),
            _send,
            sent_message="Reply sent",
            save_draft=_save_draft,
        )

    def _give_people_lookup(self, screen) -> None:
        """Give a screen with fields for people (compose's To / Cc, a new
        event's attendees) the directory and your address book to look
        names up in, unless it already has them.

        Parameters
        ----------
        screen : PeopleLookup
            The ComposeScreen or NewEventScreen.

        Returns
        -------
        None
        """
        if screen.find_people is None:
            screen.find_people = getattr(self.mail_client, "find_people", None)
        if screen.find_contacts is None and self.config.contacts_path is not None:
            from .contacts import build_contact_finder

            screen.find_contacts = build_contact_finder(self.config.contacts_path)

    def _compose_and_send(
        self, screen: ComposeScreen, send, sent_message: str, save_draft, after=None
    ) -> None:
        """Show `screen`; on Ctrl+S call `send(result)`, on Ctrl+Q / :wq (with
        something written) `save_draft(result)`, in the background: the
        compose view closes at once and the status bar says "sending", so
        a slow server never freezes the app. If either fails, say why and
        reopen the compose screen with the text intact, so a server error
        never throws away what the user wrote. `after(result)` runs on the
        UI thread once either succeeded.

        `send` and `save_draft` run in a worker thread: Exchange calls only,
        no UI.
        """

        if screen.fetch_events is None:  # Ctrl+O: your calendar beside the email
            screen.fetch_events = self.calendar_client.list_events
        self._give_people_lookup(screen)  # To / Cc: Tab / Ctrl+Space and the directory check

        def _reopen(result: dict) -> None:
            self._compose_and_send(
                ComposeScreen(
                    to=result["to"],
                    cc=result.get("cc", ""),
                    subject=result["subject"],
                    body=result["body"],
                    context=screen.context,
                    unsaved=True,
                    title=screen.title_text,
                    quoted=screen.quoted,
                ),
                send,
                sent_message,
                save_draft,
                after,
            )

        def _on_result(result: dict | None) -> None:
            if result is None:
                return
            if result.get("draft"):
                self._start_compose_job(
                    "saving draft", save_draft, result, "Saved to Drafts", _reopen, after
                )
            else:
                self._start_compose_job("sending", send, result, sent_message, _reopen, after)

        self.push_screen(screen, _on_result)

    def _start_compose_job(
        self, what: str, job, result: dict, done_message: str, reopen, after
    ) -> None:
        self._in_flight[what] += 1
        self._update_activity()
        self._compose_worker(what, job, result, done_message, reopen, after)

    @work(thread=True, group="compose")
    def _compose_worker(
        self, what: str, job, result: dict, done_message: str, reopen, after
    ) -> None:
        try:
            job(result)
        except Exception as e:  # noqa: BLE001 - surface any EWS error, keep the text
            log.exception("%s failed", what)
            self.call_from_thread(self._compose_failed, what, e, result, reopen)
            return
        self.call_from_thread(self._compose_done, what, result, done_message, after)

    def _compose_done(self, what: str, result: dict, done_message: str, after) -> None:
        self._in_flight[what] -= 1
        self._update_activity()
        if after is not None:
            after(result)
        self.notify(done_message)
        if what == "saving draft":
            self._drafts_changed()
        elif self.current_folder_id and self.current_folder_id == getattr(self, "_drafts_id", None):
            self._refresh_mail(manual=False)  # a sent draft leaves Drafts

    def _compose_failed(self, what: str, error: Exception, result: dict, reopen) -> None:
        self._in_flight[what] -= 1
        self._update_activity()
        if what == "saving draft":
            self.notify(
                f"Saving to Drafts failed: {error} — still here", severity="error", timeout=10
            )
        else:
            self.notify(f"Send failed: {error} — draft kept", severity="error", timeout=10)
        reopen(result)

    def _drafts_changed(self) -> None:
        """A draft was saved: show it if Drafts is the folder on screen."""
        try:
            drafts_id = self.mail_client.drafts_folder_id()
        except Exception:  # noqa: BLE001 - only a refresh
            return
        if self.current_folder_id == drafts_id:
            self._refresh_mail(manual=False)

    def on_message_table_delete_requested(self, event: MessageTable.DeleteRequested) -> None:
        self._start_single("delete", event.message_id)

    @ews_guard("Marking read/unread")
    def on_message_table_toggle_read_requested(
        self, event: MessageTable.ToggleReadRequested
    ) -> None:
        if not self.current_folder_id:
            return
        folder_id = self._folder_of(event.message_id)
        summary = self.query_one("#messages", MessageTable)._by_id.get(event.message_id)
        is_read = (
            summary.is_read
            if summary
            else self.mail_client.get_message(folder_id, event.message_id).is_read
        )
        self.mail_client.mark_read(folder_id, event.message_id, read=not is_read)
        self._refresh_keeping_row()  # list + unread counts, cursor stays put

    def _priority_fields(self, folder_id: str, message_id: str) -> tuple[str, str, str | None]:
        """(subject, sender, Message-ID) for a new priority entry, from what's
        already loaded when possible: the reading pane has the Message-ID, the
        list has subject and sender. Fetches only if neither has it."""
        detail = self._previewed(message_id)
        if detail is not None:
            return detail.subject, detail.sender, detail.internet_message_id
        summary = self.query_one("#messages", MessageTable)._by_id.get(message_id)
        if summary is not None:
            return summary.subject, summary.sender, None  # Message-ID filled in when it's opened
        detail = self.mail_client.get_message(folder_id, message_id)
        return detail.subject, detail.sender, detail.internet_message_id

    @ews_guard("Adding to the priority list")
    def on_message_table_add_to_priority_requested(
        self, event: MessageTable.AddToPriorityRequested
    ) -> None:
        if not self.current_folder_id:
            return
        existing = self.priority_store.find_by_message_id(event.message_id)
        if existing is not None:  # leave its priority and note alone
            pri = f"priority {existing.priority}" if existing.priority else "no priority"
            self.notify(f"Already on the priority list ({pri}) — p edits its note and priority")
            return
        folder_id = self._folder_of(event.message_id)
        subject, sender, internet_id = self._priority_fields(folder_id, event.message_id)
        self.priority_store.add_email(
            message_id=event.message_id,
            folder_id=folder_id,
            subject=subject,
            sender=sender,
            priority=None,
            internet_id=internet_id,
        )
        self.notify(f"Added to priority list, no priority set ({self._priority_path()})")
        self._priorities_changed()

    @ews_guard("Adding to the priority list")
    def on_message_table_add_to_priority_with_note_requested(
        self, event: MessageTable.AddToPriorityWithNoteRequested
    ) -> None:
        if not self.current_folder_id:
            return
        folder_id = self._folder_of(event.message_id)
        subject, sender, internet_id = self._priority_fields(folder_id, event.message_id)
        existing = self.priority_store.find_by_message_id(event.message_id)
        if existing is not None:  # on the list already: edit its note and priority
            _, current = split_note(existing.description, subject)
            current = note_with_dates(current, existing)  # due:/t: too, to see and change

            def _on_edit(result: NoteResult | None) -> None:
                if result is None:
                    return
                changes = []
                if result.priority != existing.priority:
                    if not self.priority_store.set_priority(existing.key, result.priority):
                        self.notify(
                            "That entry changed in todo.txt meanwhile — try again",
                            severity="warning",
                        )
                        return
                    changes.append(
                        f"priority {result.priority}" if result.priority else "no priority"
                    )
                if result.note != current:
                    if not self.priority_store.set_note(event.message_id, result.note, subject):
                        self.notify(
                            "That entry changed in todo.txt meanwhile — try again",
                            severity="warning",
                        )
                        return
                    changes.append("note removed" if not result.note else "note updated")
                if changes:
                    self.notify(", ".join(changes).capitalize())
                    self._priorities_changed()

            self.push_screen(
                AddNoteScreen(
                    label=f"Edit note for: {subject}  (Ctrl+S / Enter to save, Esc to cancel)",
                    value=current,
                    priority=existing.priority,
                    show_priority=True,
                ),
                _on_edit,
            )
            return

        def _on_result(result: NoteResult | None) -> None:
            if result is None:
                return
            self.priority_store.add_email(
                message_id=event.message_id,
                folder_id=folder_id,
                subject=subject,
                sender=sender,
                priority=result.priority,
                note=result.note,
                internet_id=internet_id,
            )
            pri = f"priority {result.priority}" if result.priority else "no priority"
            note = "with note" if result.note else "no note"
            self.notify(f"Added to priority list, {pri}, {note} ({self._priority_path()})")
            self._priorities_changed()

        self.push_screen(
            AddNoteScreen(label=f"Note for: {subject}", show_priority=True), _on_result
        )

    def on_message_table_archive_requested(self, event: MessageTable.ArchiveRequested) -> None:
        self._start_single("archive", event.message_id)

    def on_message_table_move_requested(self, event: MessageTable.MoveRequested) -> None:
        item = self._single_item(event.message_id)
        if item is None:
            return
        folders = self.query_one("#folders", FolderList).folders

        def _move(dest_id: str | None) -> None:
            if dest_id is not None:
                self._start_single("move", event.message_id, dest_id=dest_id)

        self.push_screen(
            MoveToFolderScreen(item[2], folders, self._recent_move_targets, item[1]), _move
        )

    def _single_item(self, message_id: str) -> tuple[str, str, str] | None:
        """(message id, its folder, subject) for one listed message; the
        subject from the list, so nothing is fetched from Exchange."""
        if not self.current_folder_id:
            return None
        summary = self.query_one("#messages", MessageTable)._by_id.get(message_id)
        subject = summary.subject if summary else "(no subject)"
        return message_id, self._folder_of(message_id), subject

    def _start_single(self, action: str, message_id: str, dest_id: str | None = None) -> None:
        item = self._single_item(message_id)
        if item is None:
            return
        table = self.query_one("#messages", MessageTable)
        self._start_bulk(action, [item], table.cursor_row, dest_id=dest_id, single=True)

    def _refresh_keeping_row(self, row: int | None = None) -> None:
        """Reload the current folder after a message left it (delete/
        archive/move), leaving the cursor on the same row — i.e. the next
        message — rather than jumping back to the top."""
        table = self.query_one("#messages", MessageTable)
        row = table.cursor_row if row is None else row
        scroll_y = table.scroll_y  # and the list stays where it was on screen
        self.select_folder(self.current_folder_id)
        if self._search_scope == "folder":
            self._rerun_search()  # search results: the email that left drops out
        if table.row_count:
            table.move_cursor(row=min(row, table.row_count - 1), scroll=False)
            table.keep_scroll(scroll_y)

    # -- visual selection: one action on many messages --------------------------

    BULK_VERBS = {
        "delete": ("Deleting", "deleted"),
        "archive": ("Archiving", "archived"),
        "move": ("Moving", "moved"),
        "toggle_read": ("Updating", "updated"),
        "add_to_priority": ("Adding", "added"),
    }

    def on_message_table_visual_changed(self, event: MessageTable.VisualChanged) -> None:
        self._update_status()

    def on_message_table_bulk_requested(self, event: MessageTable.BulkRequested) -> None:
        table = self.query_one("#messages", MessageTable)
        # (message id, its folder, subject) — subject from the list, so no fetch per message
        items = [
            (mid, self._folder_of(mid), table._by_id[mid].subject)
            for mid in event.message_ids
            if mid in table._by_id
        ]
        if not items:
            return
        top_row = table.get_row_index(items[0][0])
        if event.action == "move":
            folders = self.query_one("#folders", FolderList).folders

            def _picked(dest_id: str | None) -> None:
                if dest_id is not None:
                    self._start_bulk("move", items, top_row, dest_id=dest_id)

            self.push_screen(
                MoveToFolderScreen(
                    f"{len(items)} messages",
                    folders,
                    self._recent_move_targets,
                    self.current_folder_id,
                ),
                _picked,
            )
            return
        extra = None
        if event.action == "toggle_read":
            # Like most mail clients: any unread in the selection -> mark all read.
            extra = any(not table._by_id[mid].is_read for mid, _, _ in items)
        self._start_bulk(event.action, items, top_row, extra=extra)

    # Actions that take the email out of the list: done optimistically.
    REMOVING_ACTIONS = ("delete", "archive", "move")

    def _start_bulk(
        self,
        action: str,
        items: list,
        top_row: int,
        dest_id: str | None = None,
        extra=None,
        single: bool = False,
    ) -> None:
        """Run `action` on `items` in a background worker. Deleted /
        archived / moved emails leave the list at once, so you can go on
        with the next one while Exchange catches up; they come back if
        the action fails."""
        if not single:
            self.notify(f"{self.BULK_VERBS[action][0]} {len(items)} messages…", timeout=3)
        if action == "move":
            self._recent_move_targets = [dest_id] + [
                f for f in self._recent_move_targets if f != dest_id
            ][:4]
        unread: frozenset[str] = frozenset()
        if action in self.REMOVING_ACTIONS:
            ids = {mid for mid, _, _ in items}
            table = self.query_one("#messages", MessageTable)
            unread = frozenset(
                mid for mid in ids if mid in table._by_id and not table._by_id[mid].is_read
            )
            self._pending_removal |= ids
            table.remove_messages(ids)
            self._message_snapshot = (
                None  # the list changed: the next refresh applies whatever it finds
            )
        self._in_flight[self.BULK_VERBS[action][0].lower()] += len(items)
        self._update_activity()
        self._bulk_worker(action, items, top_row, dest_id, extra, single, unread)

    @work(thread=True, group="bulk")
    def _bulk_worker(
        self,
        action: str,
        items: list,
        top_row: int,
        dest_id: str | None,
        extra,
        single: bool,
        unread: frozenset[str] = frozenset(),
    ) -> None:
        """One EWS call per message, off the UI thread; results applied by
        _bulk_done. A failure on one message doesn't stop the rest. One
        batch at a time, so actions reach Exchange in the order you made
        them (and the undo stack matches)."""
        done, errors = [], []
        with self._bulk_lock:
            for message_id, folder_id, subject in items:
                try:
                    if action == "delete":
                        result = self.mail_client.delete_message(folder_id, message_id)
                    elif action == "archive":
                        result = self.mail_client.archive_message(folder_id, message_id)
                    elif action == "move":
                        result = self.mail_client.move_message(folder_id, message_id, dest_id)
                    elif action == "toggle_read":
                        result = self.mail_client.mark_read(folder_id, message_id, read=extra)
                    else:  # add_to_priority: needs sender and Message-ID
                        result = self.mail_client.get_message(folder_id, message_id)
                except Exception as e:  # noqa: BLE001 - report, carry on with the rest
                    log.warning("%s failed for one message", action, exc_info=True)
                    errors.append((message_id, e))
                    continue
                if message_id in unread and isinstance(result, MovedMessage):
                    # Right away, so a refresh in between doesn't call it new mail.
                    self.call_from_thread(self._note_own_unread_arrival, result.folder_id)
                done.append((message_id, folder_id, subject, result))
        self.call_from_thread(
            self._bulk_done, action, items, done, errors, top_row, dest_id, extra, single, unread
        )

    def _bulk_done(
        self,
        action: str,
        items: list,
        done: list,
        errors: list,
        top_row: int,
        dest_id,
        extra,
        single: bool,
        unread: frozenset[str] = frozenset(),
    ) -> None:
        self._in_flight[self.BULK_VERBS[action][0].lower()] -= len(items)
        self._update_activity()
        verb = self.BULK_VERBS[action][1]
        if action in self.REMOVING_ACTIONS:
            self._pending_removal -= {mid for mid, _, _ in items}
            undo = []
            for message_id, folder_id, subject, moved in done:
                if moved is None:  # permanently deleted (was in Deleted Items)
                    continue
                undo.append(UndoEntry(verb, subject, folder_id, moved, message_id in unread))
                self.priority_store.relocate(message_id, moved.folder_id, moved.message_id)
            if single:
                if undo:
                    self.undo_stack.append(undo[0])
                    done_text = (
                        f"Moved to {self._folder_name(dest_id)}"
                        if action == "move"
                        else self.SINGLE_DONE[action]
                    )
                    self.notify(done_text + " — press u to undo")
                elif done:
                    self.notify("Message permanently deleted (can't be undone)", severity="warning")
            else:
                if undo:
                    self.undo_stack.append(undo)  # one u undoes the whole batch
                where = ""
                if action == "move":
                    where = " to " + self._folder_name(dest_id)
                message = f"{verb.capitalize()} {len(done)} messages{where}"
                self.notify(message + (" — press u to undo" if undo else ""))
            # In the background: the rows already left the list, and the
            # cursor stays wherever you've moved on to meanwhile. Failed
            # ones are no longer pending, so they come back.
            self._refresh_mail(manual=False)
        elif action == "toggle_read":
            self.notify(f"Marked {len(done)} messages as {'read' if extra else 'unread'}")
            self._refresh_keeping_row(top_row)
        else:
            for message_id, folder_id, _subject, detail in done:
                self.priority_store.add_email(
                    message_id=message_id,
                    folder_id=folder_id,
                    subject=detail.subject,
                    sender=detail.sender,
                    priority=None,
                    internet_id=detail.internet_message_id,
                )
            self.notify(
                f"Added {len(done)} messages to the priority list ({self._priority_path()})"
            )
            self._priorities_changed()
        if errors and single:
            self.notify(
                f"{action.capitalize()} failed: {errors[0][1]}", severity="error", timeout=10
            )
        elif errors:
            self.notify(
                f"{len(errors)} message(s) failed: {errors[0][1]}", severity="error", timeout=10
            )

    SINGLE_DONE = {"delete": "Moved to Deleted Items", "archive": "Message archived"}

    def _folder_name(self, folder_id: str | None) -> str:
        return next(
            (f.name for f in self.query_one("#folders", FolderList).folders if f.id == folder_id),
            "folder",
        )

    def _update_activity(self) -> None:
        """What's running in the background, for the status bar: actions
        in flight ("deleting 2") and an attachment download's progress."""
        parts = [f"{verb} {n}" for verb, n in self._in_flight.items() if n > 0]
        if self._download_progress:
            parts.append(self._download_progress)
        try:
            self.query_one(StatusBar).activity = " · ".join(parts)
        except NoMatches:  # shutting down
            pass

    @work(thread=True, group="bulk")
    def _undo_batch(self, entries: list) -> None:
        restored, errors = [], []
        for entry in entries:
            try:
                new = self.mail_client.move_message(
                    entry.moved.folder_id, entry.moved.message_id, entry.original_folder_id
                )
            except Exception as e:  # noqa: BLE001
                errors.append(e)
                continue
            if entry.was_unread:
                self.call_from_thread(self._note_own_unread_arrival, new.folder_id)
            restored.append((entry, new))
        self.call_from_thread(self._undo_batch_done, restored, errors)

    def _undo_batch_done(self, restored: list, errors: list) -> None:
        for entry, new in restored:
            self.priority_store.relocate(entry.moved.message_id, new.folder_id, new.message_id)
        if restored:
            self.notify(f"Restored {len(restored)} {restored[0][0].verb} messages")
        if errors:
            self.notify(
                f"{len(errors)} message(s) couldn't be restored: {errors[0]}",
                severity="error",
                timeout=10,
            )
        self.select_folder(self.current_folder_id)

    def on_message_table_view_attachments_requested(
        self, event: MessageTable.ViewAttachmentsRequested
    ) -> None:
        item = self._single_item(event.message_id)
        if item is None:
            return
        self.notify("Loading attachments…", timeout=2)
        self._load_attachments(*item)

    @work(thread=True, exclusive=True, group="attachments")
    def _load_attachments(self, message_id: str, folder_id: str, subject: str) -> None:
        """Only the attachments' names and sizes: quick even for big files."""
        try:
            attachments = self.mail_client.list_attachments(folder_id, message_id)
        except Exception as e:  # noqa: BLE001
            log.warning("listing attachments failed", exc_info=True)
            self.call_from_thread(
                self.notify, f"Failed to load attachments: {e}", severity="error", timeout=10
            )
            return
        self.call_from_thread(self._show_attachments, message_id, folder_id, subject, attachments)

    def _show_attachments(
        self, message_id: str, folder_id: str, subject: str, attachments: list
    ) -> None:
        if not attachments:
            self.notify("No attachments on this message")
            return

        def _on_result(choice: dict | None) -> None:
            if choice is None:
                return
            ids = choice["ids"]
            if choice.get("skipped"):
                self.notify(
                    f"Skipped {choice['skipped']} embedded item(s): not downloadable",
                    severity="warning",
                )
            chosen = [a for a in attachments if a.id in ids]
            if choice["action"] == "open":
                self._download_attachments(
                    folder_id, message_id, chosen, self.config.attachment_dir, "open", False
                )
                return
            title = (
                f"Save “{chosen[0].name}” to…"
                if len(chosen) == 1
                else f"Save {len(chosen)} attachments to…"
            )

            def _to_folder(picked) -> None:
                if picked is not None:
                    self._download_attachments(
                        folder_id, message_id, chosen, picked.path, "save", picked.open
                    )

            self.push_screen(
                PathPickerScreen(
                    title, first=[*self._recent_save_dirs, self.config.attachment_dir]
                ),
                _to_folder,
            )

        self.push_screen(AttachmentListScreen(subject, attachments), _on_result)

    @work(thread=True, group="attachments-download")
    def _download_attachments(
        self, folder_id: str, message_id: str, chosen: list, dest_dir, then: str, show_folder: bool
    ) -> None:
        """Download in the background, progress in the status bar; then
        open the files (`then="open"`) or report where they were saved."""
        saved = self._save_attachments_with_progress(folder_id, message_id, chosen, dest_dir)
        self.call_from_thread(
            self._attachments_downloaded, saved, Path(dest_dir), then, show_folder
        )

    def _save_attachments_with_progress(
        self, folder_id: str, message_id: str, chosen: list, dest_dir
    ) -> list[Path]:
        """In a worker thread: download `chosen` into `dest_dir`, showing
        progress in the status bar. The paths saved; a failed one is
        reported and skipped."""
        saved = []
        for n, att in enumerate(chosen, 1):
            name = att.name if len(chosen) == 1 else f"{att.name} ({n}/{len(chosen)})"
            last = [0.0]

            def progress(done: int, total: int, name=name, last=last) -> None:
                now = time_module.monotonic()
                if (
                    now - last[0] < 0.2 and done < total
                ):  # a few status-bar updates a second is plenty
                    return
                last[0] = now
                self.call_from_thread(
                    self._set_download_progress, f"⇣ {name} {_mb(done)}/{_mb(total)}"
                )

            self.call_from_thread(self._set_download_progress, f"⇣ {name} 0/{_mb(att.size)}")
            try:
                saved.append(
                    self.mail_client.save_attachment(
                        folder_id, message_id, att.id, dest_dir, progress=progress
                    )
                )
            except Exception as e:  # noqa: BLE001
                log.warning("saving attachment %r to %s failed", att.id, dest_dir, exc_info=True)
                self.call_from_thread(
                    self.notify, f"Failed to save attachment: {e}", severity="error", timeout=10
                )
        self.call_from_thread(self._set_download_progress, "")
        return saved

    def _set_download_progress(self, text: str) -> None:
        self._download_progress = text
        self._update_activity()

    def _attachments_downloaded(
        self, saved: list[Path], folder: Path, then: str, show_folder: bool
    ) -> None:
        if not saved:
            return
        if then == "open":
            if len(saved) == 1:
                self._open_with_system_default(saved[0])
                return
            failed = []
            for path in saved:
                try:
                    open_with_default_app(path)
                except OpenError as e:
                    log.warning("opening %s failed: %s", path, e)
                    failed.append(f"{path.name}: {e}")
            where = display_path(folder, Path.home())
            self.notify(
                f"Saved {len(saved)} files to {where} and opening them"
                + (f" (couldn't open {len(failed)}: {failed[0]})" if failed else "")
            )
            return
        self._recent_save_dirs = [folder] + [d for d in self._recent_save_dirs if d != folder][:4]
        shown = (
            display_path(saved[0], Path.home())
            if len(saved) == 1
            else f"{len(saved)} files to {display_path(folder, Path.home())}"
        )
        message = f"Saved {shown}" if len(saved) > 1 else f"Saved to {shown}"
        if show_folder:  # Cmd+Enter / Ctrl+O: and show the folder (Finder)
            try:
                open_with_default_app(folder)
            except OpenError as e:
                log.warning("opening folder %s failed: %s", folder, e)
                self.notify(
                    f"{message}, but couldn't open the folder: {e}", severity="warning", timeout=10
                )
                return
            message += " — opening the folder"
        self.notify(message)

    # -- handing an email to an LLM agent (C) ---------------------------------------

    def on_message_table_ask_agent_requested(self, event: MessageTable.AskAgentRequested) -> None:
        item = self._single_item(event.message_id)
        if item is None:
            return
        message_id, folder_id, subject = item
        workdir = display_path(self.config.agent.workdir, Path.home())

        def _go(instruction: str | None) -> None:
            if instruction:
                self._in_flight["preparing agent"] += 1
                self._update_activity()
                self._ask_agent(message_id, folder_id, instruction, self._previewed(message_id))

        self.push_screen(AskAgentScreen(subject, str(workdir)), _go)

    @work(thread=True, group="agent")
    def _ask_agent(self, message_id: str, folder_id: str, instruction: str, detail=None) -> None:
        """Put the email (and its attachments) in a folder under the agent's
        workdir, then start the agent in a new terminal tab. `detail`: the
        email if it's already loaded."""
        from . import ask_agent

        settings = self.config.agent
        try:
            detail = detail or self.mail_client.get_message(folder_id, message_id)
            attachments = [
                a for a in self.mail_client.list_attachments(folder_id, message_id) if a.is_file
            ]
            folder = ask_agent.task_folder(
                settings, detail.subject, datetime.now(), self.config.account
            )
            folder.mkdir(parents=True, exist_ok=True)
            saved = self._save_attachments_with_progress(folder_id, message_id, attachments, folder)
            email_path = ask_agent.write_email(folder, detail, [p.name for p in saved])
            prompt = ask_agent.build_prompt(
                instruction,
                email_path,
                detail,
                saved,
                ask_agent.ewstui_command(self.config.account),
            )
            (folder / "prompt.md").write_text(prompt)
            launched = ask_agent.launch(settings.workdir, prompt, settings)
        except ask_agent.NoTerminal as e:
            self.call_from_thread(self._agent_done, None, e.command, None, str(e))
            return
        except Exception as e:  # noqa: BLE001 - say why, never crash
            log.warning("handing the email to the agent failed", exc_info=True)
            self.call_from_thread(self._agent_done, None, None, e)
            return
        self.call_from_thread(self._agent_done, folder, None, None, "", launched)

    def _agent_done(
        self,
        folder: Path | None,
        manual_command: str | None,
        error: Exception | None,
        reason: str = "",
        launched: object = None,
    ) -> None:
        """Say how handing the email to the agent went.

        Parameters
        ----------
        folder : Path or None
            Where the email went, when the agent started.
        manual_command : str or None
            The command to start the agent by hand, when no terminal
            could be opened (put on the clipboard).
        error : Exception or None
            What went wrong otherwise.
        reason : str
            Why no terminal could be opened.
        launched : ask_agent.Launched or None
            How the agent was started (a tab or a window, and why a
            window when a tab was tried).
        """
        self._in_flight["preparing agent"] -= 1
        self._update_activity()
        if error is not None:
            self.notify(f"Couldn't start the agent: {error}", severity="error", timeout=10)
        elif manual_command is not None:
            self.copy_to_clipboard(manual_command)
            reason = reason or "couldn't tell which terminal this is to open a new tab in"
            self.notify(
                f"{reason[:1].upper()}{reason[1:]}: the command to start the agent is on the clipboard — "
                "paste it in a new tab (or set terminal in [llm-agent])",
                severity="warning",
                timeout=15,
            )
        else:
            where = display_path(folder, Path.home())
            note = getattr(launched, "note", "")
            if note:
                self.notify(
                    f"Agent started in a new window — {note}. For tabs, allow Alacritty in "
                    f"System Settings → Privacy & Security → Accessibility. Email in {where}",
                    severity="warning",
                    timeout=15,
                )
            else:
                self.notify(
                    f"Agent started in a new {getattr(launched, 'where', 'tab')} — email in {where}"
                )

    def _open_with_system_default(self, path) -> None:
        try:
            open_with_default_app(path)
        except OpenError as e:
            log.warning("opening %s failed: %s", path, e)
            self.notify(
                f"Saved to {path}, but couldn't open it automatically: {e}",
                severity="warning",
                timeout=10,
            )
            return
        self.notify(f"Saved to {path} and opening it")

    def _handle_exception(self, error: Exception) -> None:
        # A crash: Textual prints the traceback to the terminal once the
        # app has closed; put it in the log too, so it can be looked at later.
        log.critical("ewstui crashed", exc_info=error)
        super()._handle_exception(error)

    # -- priority pane events ---------------------------------------------

    def _priority_path(self) -> str:
        """The todo.txt in use, ~-shortened, so it's clear which file changes."""
        path = self.config.priority_file
        try:
            return "~/" + str(path.relative_to(Path.home()))
        except ValueError:
            return str(path)

    def _priority_file_changed(self) -> None:
        """A key no longer matched: the file changed on disk under us."""
        self.notify(
            f"{self.config.priority_file.name} changed on disk — reloaded, nothing was changed",
            severity="warning",
        )
        self.load_priority_list()

    def _priorities_changed(self) -> None:
        self.load_priority_list()
        self.query_one("#messages", MessageTable).set_priorities(
            self.priority_store.priorities_by_message()
        )
        self._update_status()  # the F filter's count in the header

    def on_priority_view_priority_changed(self, event: PriorityView.PriorityChanged) -> None:
        if not self.priority_store.set_priority_many(event.entry_keys, event.priority):
            self._priority_file_changed()
            return
        n = len(event.entry_keys)
        self.notify(f"Set {n} item{'s' if n != 1 else ''} to ({event.priority})")
        self._priorities_changed()

    def on_priority_view_complete_toggled(self, event: PriorityView.CompleteToggled) -> None:
        if not self.priority_store.toggle_complete(event.entry_key):
            self._priority_file_changed()
            return
        self._priorities_changed()

    def on_priority_view_remove_requested(self, event: PriorityView.RemoveRequested) -> None:
        if not self.priority_store.remove(event.entry_key):
            self._priority_file_changed()
            return
        self.notify("Removed from priority list")
        self._priorities_changed()

    def on_priority_view_entry_opened(self, event: PriorityView.EntryOpened) -> None:
        entry = next(
            (
                e
                for e in self.priority_store.list_entries(include_completed=True)
                if e.key == event.entry_key
            ),
            None,
        )
        if entry is None:
            return
        if not entry.message_id or not entry.folder_id:
            self.notify("This item isn't linked to an email", severity="warning")
            return
        # The tab switch is asynchronous and its handler focuses the message
        # list, so do the jump from there (on_tabs_tab_activated), after it.
        self._pending_jump = (entry.key, entry.folder_id, entry.message_id, entry.internet_id)
        self.action_show_mail()

    def _jump_to_entry(
        self, key: str, folder_id: str, message_id: str, internet_id: str | None
    ) -> None:
        """Open a prioritised email: where it was last seen if it's still
        there (no search needed), otherwise find it by its Message-ID — it
        may have been moved, in ewstui or elsewhere — and update the entry."""
        if self._show_if_listed(folder_id, message_id):
            return
        if not internet_id:
            self.notify(
                "That email has moved or been deleted, and this entry predates Message-ID tracking",
                severity="warning",
            )
            return
        self.notify("Looking for the email…", timeout=3)
        self._find_and_jump(key, internet_id, folder_id)

    @work(thread=True, exclusive=True, group="find-message")
    def _find_and_jump(self, key: str, internet_id: str, hint_folder_id: str) -> None:
        try:
            found = self.mail_client.find_message(internet_id, hint_folder_id)
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(self.notify, f"Search failed: {e}", severity="error", timeout=10)
            return
        self.call_from_thread(self._found_message, key, found)

    def _found_message(self, key: str, found) -> None:
        if found is None:
            self.notify("That email wasn't found in any folder (deleted?)", severity="warning")
            return
        self.priority_store.relocate_key(key, found.folder_id, found.message_id)
        if not self._show_if_listed(found.folder_id, found.message_id):
            # Found, but older than the loaded page of its folder: show it anyway.
            self.open_message(found.message_id)
            self.query_one("#preview", PreviewPane).focus()

    def _show_if_listed(self, folder_id: str, message_id: str) -> bool:
        """Show a message in the mail view as if navigated to by hand —
        folder highlighted and loaded, cursor on it (which loads the reading
        pane), focus in the reading pane. False if it isn't listed there."""
        folder_list = self.query_one("#folders", FolderList)
        if folder_id not in {f.id for f in folder_list.folders}:
            return False
        folder_list.highlight_folder(folder_id)
        self._deeper_listing = None
        self.select_folder(folder_id)
        table = self.query_one("#messages", MessageTable)
        try:
            row = table.get_row_index(message_id)
        except RowDoesNotExist:
            # Older than the first page: list the folder down to it.
            try:
                position = self.mail_client.message_position(folder_id, message_id)
            except Exception:  # noqa: BLE001 - then it's looked for by Message-ID
                log.warning("couldn't find the message's position", exc_info=True)
                position = None
            if position is None:
                return False
            # A few extra: messages received in the same second sort either way.
            self._deeper_listing = (folder_id, position + 10)
            self.select_folder(folder_id)
            try:
                row = table.get_row_index(message_id)
            except RowDoesNotExist:
                return False
        table.move_cursor(row=row)
        self.query_one("#preview", PreviewPane).focus()
        return True

    # -- calendar pane events ---------------------------------------------

    def on_calendar_view_event_opened(self, event: CalendarView.EventOpened) -> None:
        """Enter / o: the event in a popup, at once with what the agenda
        knows; attendees and description follow from the server."""

        def _on_close(result: tuple[str, object] | None) -> None:
            if result is None:
                return
            what, ev = result
            if what == "teams":
                if isinstance(ev, EventDetail):
                    self._join_or_schedule_in_teams(ev)
                else:  # closed before the details came back
                    self.on_calendar_view_teams_requested(CalendarView.TeamsRequested(ev.id))
            elif what == "delete":
                self.on_calendar_view_delete_event_requested(
                    CalendarView.DeleteEventRequested(ev.id)
                )

        screen = EventDetailScreen(event.event)
        self.push_screen(screen, _on_close)
        self._load_event_detail(screen, event.event.id)

    def on_event_detail_screen_answer_requested(
        self, event: EventDetailScreen.AnswerRequested
    ) -> None:
        """i in the event popup: the same answer screen as for an invite in
        the mail (accept / tentative / decline, a note, send or not, a new
        time), then the popup shows your new answer."""
        popup, detail = event.popup, event.detail
        meeting = build_meeting_info(detail)
        # Your calendar that day, for the clashes (looked up, or cached).
        day_events = self._get_invite_events(SimpleNamespace(id=detail.id, meeting=meeting))

        def _on_result(result: dict | None) -> None:
            if result is None:
                return
            self.notify(
                "Sending your response…" if result["send"] else "Updating your calendar…", timeout=3
            )
            popup.set_loading()
            self._answer_event(
                popup,
                detail,
                result["response"],
                result["note"],
                result["send"],
                result["proposed"],
            )

        organizer = detail.names.get(detail.organizer, detail.organizer)
        self.push_screen(
            InviteResponseScreen(detail.subject, meeting, day_events, organizer_name=organizer),
            _on_result,
        )

    @work(thread=True, group="invite-respond")
    def _answer_event(
        self,
        popup: EventDetailScreen,
        detail: EventDetail,
        response: str,
        note: str,
        send: bool,
        proposed: tuple[datetime, datetime] | None,
    ) -> None:
        """Send the answer to a meeting from the calendar, off the UI thread.

        Parameters
        ----------
        popup : EventDetailScreen
            The event's popup, refreshed afterwards.
        detail : EventDetail
            The meeting.
        response : str
            "accept", "tentative" or "decline".
        note : str
            Text sent with the response.
        send : bool
            Whether the organizer is sent the response.
        proposed : tuple[datetime, datetime] or None
            A new time to propose.
        """
        try:
            self.calendar_client.respond_to_event(
                detail.id, response, note=note, send=send, proposed=proposed
            )
        except Exception as e:  # noqa: BLE001
            log.warning("answering a meeting failed", exc_info=True)
            self.call_from_thread(
                self.notify, f"Answering the meeting failed: {e}", severity="error", timeout=10
            )
            self.call_from_thread(popup.set_detail, detail)  # as it was
            return
        done = INVITE_DONE[response]
        if proposed:
            done += f", proposing {proposed[0]:%a %d %b %H:%M}–{proposed[1]:%H:%M}"
        self.call_from_thread(self._event_answered, popup, detail, response, done, send)

    def _event_answered(
        self, popup: EventDetailScreen, detail: EventDetail, response: str, done: str, sent: bool
    ) -> None:
        """Say what happened and show the calendar as it is now.

        Parameters
        ----------
        popup : EventDetailScreen
            The event's popup: refreshed, or closed after a decline (Exchange
            takes a declined meeting out of your calendar).
        detail : EventDetail
            The meeting answered.
        response : str
            "accept", "tentative" or "decline".
        done : str
            What was done, e.g. "Accepted".
        sent : bool
            Whether the organizer was sent the response.
        """
        self._invite_days.clear()  # your calendar changed
        organizer = detail.names.get(detail.organizer, detail.organizer)
        self.notify(
            f"{done} “{detail.subject}”"
            + (
                f" — response sent to {organizer}"
                if sent
                else " (your calendar only, nothing sent)"
            ),
            timeout=6,
        )
        self.load_calendar_range()
        if response == "decline":
            if popup.is_attached:
                popup.dismiss(None)
            return
        self._load_event_detail(popup, detail.id)

    @work(thread=True, exclusive=True, group="event-detail")
    def _load_event_detail(self, screen: EventDetailScreen, event_id: str) -> None:
        """Fetch an event in full for its popup, off the UI thread.

        Parameters
        ----------
        screen : EventDetailScreen
            The popup to fill in.
        event_id : str
            The event's EWS id.
        """
        try:
            detail = self.calendar_client.get_event(event_id)
        except Exception as e:  # noqa: BLE001 - shown in the popup, never a crash
            log.warning("loading the event failed", exc_info=True)
            self.call_from_thread(screen.set_error, str(e))
            return
        self.call_from_thread(screen.set_detail, detail)

    def on_calendar_view_new_event_requested(self, event: CalendarView.NewEventRequested) -> None:
        def _on_result(result: dict | None) -> None:
            if result is None:
                return
            if result.get("teams"):
                self._schedule_in_teams(
                    result["subject"],
                    result["start"],
                    result["end"],
                    attendees=result["attendees"],
                    location=result["location"],
                    content=result["notes"],
                )
                return
            try:
                self.calendar_client.create_event(
                    subject=result["subject"],
                    start=result["start"],
                    end=result["end"],
                    location=result["location"],
                    body=result["notes"],
                    attendees=result["attendees"] or None,
                )
            except Exception as e:  # noqa: BLE001 - surface any EWS error, never crash
                log.warning("creating event failed", exc_info=True)
                self.notify(f"Creating the event failed: {e}", severity="error", timeout=10)
                return
            n = len(result["attendees"])
            self.notify(
                f"Event created — invitation sent to {n} attendee{'s' if n != 1 else ''}"
                if n
                else "Event created"
            )
            self.load_calendar_range()

        now = datetime.now()
        day = event.day
        if day is None and event.after is None:
            today = now.replace(hour=0, minute=0, second=0, microsecond=0)
            in_range = (
                self.calendar_range_start
                <= today
                < self.calendar_range_start + timedelta(days=self.calendar_range_days)
            )
            day = (today if in_range else self.calendar_range_start).date()
        start = choose_new_event_start(now, day=day, after=event.after)
        screen = NewEventScreen(
            default_start=start, free_busy=self.calendar_client.people_free_busy
        )
        self._give_people_lookup(screen)  # attendees: Tab / Ctrl+Space look a name up
        self.push_screen(screen, _on_result)

    def _schedule_in_teams(
        self,
        subject: str,
        start,
        end,
        attendees: list[str] | None = None,
        location: str = "",
        content: str = "",
    ) -> None:
        """Ctrl+T: open Teams' own "New meeting" form, filled in (see
        teams.py) — Exchange can't make the Teams join link, Teams does."""
        text = "\n\n".join(p for p in (f"Location: {location}" if location else "", content) if p)
        try:
            where = teams.open_in_teams(subject, start, end, attendees, text)
        except Exception as e:  # noqa: BLE001
            log.warning("opening Teams failed", exc_info=True)
            self.notify(f"Couldn't open Teams: {e}", severity="error", timeout=10)
            return
        place = "the Teams app" if where == "app" else "Teams in your browser"
        self.notify(
            f"Opened “{subject}” in {place} — add attendees there if you like, and send it from Teams",
            timeout=10,
        )

    # -- folder pane arrangement (V to move, H to hide) -----------------------------

    def on_folder_list_prefs_changed(self, event: FolderList.PrefsChanged) -> None:
        self.config.folder_prefs = event.prefs
        notice = event.notice or "Folder order saved"
        if not (self.config.account and self.config.config_path):
            self.notify(
                f"{notice} (this session only — start with --account NAME to keep it)", timeout=6
            )
            return
        names = {f.id: f.name for f in self.query_one("#folders", FolderList)._all}
        try:
            config_file.save_folder_prefs(
                self.config.config_path, self.config.account, event.prefs, names
            )
        except (OSError, config_file.ConfigFileError) as e:
            self.notify(f"{notice}, but couldn't save it: {e}", severity="warning", timeout=10)
            return
        if event.notice:
            self.notify(event.notice)

    def on_folder_list_move_mode_changed(self, event: FolderList.MoveModeChanged) -> None:
        self._update_status()

    def _save_found_room(self, room) -> None:
        """A room picked with / in the room grid: remember it for next time."""
        self.config.rooms.append(room)
        if not (self.config.account and self.config.config_path):
            self.notify(
                f"Added {room.name} for this session — start with --account NAME to keep found rooms",
                severity="warning",
                timeout=10,
            )
            return
        try:
            config_file.add_room(self.config.config_path, self.config.account, room)
        except (OSError, config_file.ConfigFileError) as e:
            self.notify(
                f"Added {room.name}, but couldn't save it: {e}", severity="warning", timeout=10
            )
            return
        self.notify(f"Added {room.name} to your room list ({self.config.config_path})")

    def on_calendar_view_find_room_requested(self, event: CalendarView.FindRoomRequested) -> None:
        def _book(result: dict | None) -> None:
            if result is None:
                return
            rooms = result["rooms"]  # one room, or several from a visual selection
            names = ", ".join(r.name for r in rooms)

            def _on_event(details: dict | None) -> None:
                if details is None:
                    return
                if details.get(
                    "teams"
                ):  # a Teams meeting in the room(s): invited as attendees, which books them
                    self._schedule_in_teams(
                        details["subject"],
                        details["start"],
                        details["end"],
                        attendees=[*details["attendees"], *[r.email for r in rooms]],
                        location=details["location"],
                        content=details["notes"],
                    )
                    return
                try:
                    self.calendar_client.create_event(
                        subject=details["subject"],
                        start=details["start"],
                        end=details["end"],
                        location=details["location"],
                        body=details["notes"],
                        resources=[r.email for r in rooms],
                        attendees=details["attendees"] or None,
                    )
                except Exception as e:  # noqa: BLE001 - surface any EWS error
                    self.notify(f"Booking failed: {e}", severity="error", timeout=10)
                    return
                them = "it" if len(rooms) == 1 else "each room"
                self.notify(f"Invite sent to {names} — {them} will accept or decline shortly")
                self.load_calendar_range()

            event_screen = NewEventScreen(
                default_start=result["start"],
                default_end=result["end"],
                default_location=names,
                title=f"New event in {names}",
                free_busy=self.calendar_client.people_free_busy,
                attendees=result.get("attendees"),
                attendee_names=result.get("attendee_names"),
            )
            self._give_people_lookup(event_screen)
            self.push_screen(event_screen, _on_event)

        finder = FindRoomScreen(
            self.config.rooms,
            self.calendar_client.rooms_day,
            search=self.calendar_client.search_rooms,
            on_room_added=self._save_found_room,
            free_busy=self.calendar_client.people_free_busy,
            me=getattr(self.mail_client, "my_address", "") or self.config.email or "",
        )
        self._give_people_lookup(finder)  # attendees: Tab / Ctrl+Space look a name up
        self.push_screen(finder, _book)

    @ews_guard("Opening the event in Teams")
    def on_calendar_view_teams_requested(self, event: CalendarView.TeamsRequested) -> None:
        """T: an event with a Teams meeting: join it in Teams. Without one:
        Teams' New meeting form filled in from the event (Teams can't make
        an existing Exchange event a Teams meeting, so it's a new one)."""
        self._join_or_schedule_in_teams(self.calendar_client.get_event(event.event_id))

    @ews_guard("Opening the event in Teams")
    def _join_or_schedule_in_teams(self, detail: EventDetail) -> None:
        """Join the event's Teams meeting, or open Teams' New meeting form
        filled in from it when it has none.

        Parameters
        ----------
        detail : EventDetail
            The event in full (its description holds any join link).
        """
        link = teams.find_join_link(f"{detail.body_text}\n{detail.location}")
        if link:
            where = teams.join_meeting(link)
            self.notify(
                f"Opening the Teams meeting “{detail.subject}” in {'Teams' if where == 'app' else 'your browser'}"
            )
            return
        self._schedule_in_teams(
            detail.subject,
            detail.start,
            detail.end,
            attendees=[*detail.attendees, *detail.resources],
            location=detail.location,
            content=detail.body_text,
        )
        self.notify(
            "That event has no Teams meeting: this is a new one in Teams — the old event stays (d deletes it)",
            timeout=10,
        )

    @ews_guard("Deleting the event")
    def on_calendar_view_delete_event_requested(
        self, event: CalendarView.DeleteEventRequested
    ) -> None:
        self.calendar_client.delete_event(event.event_id)
        self.notify("Event deleted")
        self.load_calendar_range()

    def on_calendar_view_date_jump_requested(self, event: CalendarView.DateJumpRequested) -> None:
        self._show_calendar_date(event.day)

    def on_calendar_view_go_to_date_requested(self, event: CalendarView.GoToDateRequested) -> None:
        """D: the go-to-date popup, starting on the week shown."""

        def _picked(day: date | None) -> None:
            if day is not None:
                self._show_calendar_date(day)

        shown = self.calendar_range_start.date()
        today = date.today()
        start = today if shown <= today < shown + timedelta(days=7) else shown
        self.push_screen(GoToDateScreen(start), _picked)

    def _show_calendar_date(self, day: date) -> None:
        """Show the working week of `day` (the coming one at the weekend),
        with the week grid's cursor on it.

        Parameters
        ----------
        day : date
            The day to go to.
        """
        self.calendar_range_start = datetime.combine(working_week_start(day), time.min)
        self.load_calendar_range()
        self.query_one("#calendar-week", WeekGrid).show_day(day)
        if day.weekday() >= 5:
            self.notify(f"{day:%a %d %b} is a weekend day: showing the week after")

    def on_calendar_view_range_shift_requested(
        self, event: CalendarView.RangeShiftRequested
    ) -> None:
        self.calendar_range_start += timedelta(weeks=event.direction)
        self.load_calendar_range()

    # -- global actions -----------------------------------------------

    # Hotkeys just move the mode bar; the actual view switch happens in
    # on_tabs_tab_activated, so clicking a tab and pressing 1/2/3 share
    # one code path and the highlighted tab can't drift from the view.
    def action_show_mail(self) -> None:
        self.query_one("#modes", Tabs).active = "mode-mail"

    def action_show_priority(self) -> None:
        self.query_one("#modes", Tabs).active = "mode-priority"

    def action_show_calendar(self) -> None:
        self.query_one("#modes", Tabs).active = "mode-calendar"

    # -- header + status bar -------------------------------------------------

    def _set_mode_status(self, mode: str) -> None:
        self.query_one(StatusBar).mode = mode.upper()
        self._update_status()

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        self._update_status()

    def _update_status(self) -> None:
        """Hints for the focused pane; counts for the visible view."""
        try:
            status, top = self.query_one(StatusBar), self.query_one(TopBar)
        except NoMatches:  # focus events can arrive while the app is shutting down
            return
        mode = status.mode.lower()
        # The main view's focus, even while a popup (help, links, …) has its
        # own: the hints describe the view underneath and stay put.
        focused = self.screen_stack[0].focused
        pane = {
            FolderList: "folders",
            MessageTable: "messages",
            PreviewPane: "preview",
            WeekGrid: "calendar-week",
        }.get(type(focused), mode)
        if focused is not None and any(
            isinstance(a, EventFromEmailPanel) for a in focused.ancestors_with_self
        ):
            pane = "event"
        if isinstance(focused, SearchBar):
            pane = "find-folder" if focused.scope == "folders" else "search"
        # The message list opens into the pane to its right ("l") in the
        # columns layout, but into the one below it ("o") when stacked; the
        # folder pane always opens rightwards.
        open_key = "o" if pane == "messages" and self.config.layout == "stacked" else "l"
        status.hints = STATUS_HINTS.get(pane, STATUS_HINTS.get(mode, "")).format(open=open_key)
        if (
            pane == "messages"
            and self.current_folder_id
            and self.current_folder_id == getattr(self, "_drafts_id", None)
        ):
            status.hints = status.hints.replace(f"{open_key} open", f"{open_key} edit draft", 1)
        if pane == "folders" and focused.moving is not None:
            status.hints = STATUS_HINTS["moving"]
        table = self.query_one("#messages", MessageTable)
        if pane in ("messages", "preview"):
            current = table._by_id.get(self.current_message_id or "")
            invite_hint = INVITE_HINTS.get(getattr(current, "kind", "mail"))
            if invite_hint:  # the email shown is an invite / cancellation
                status.hints = f"{invite_hint} · {status.hints}"
        if mode == "mail" and table.in_visual_mode:
            status.hints = STATUS_HINTS["visual"].format(count=len(table.selected_ids()))
        if mode == "mail":
            table = self.query_one("#messages", MessageTable)
            messages = table._messages
            unread = sum(not m.is_read for m in messages)
            summary = next(
                (
                    f
                    for f in self.query_one("#folders", FolderList).folders
                    if f.id == self.current_folder_id
                ),
                None,
            )
            folder = summary.name if summary else ""
            loaded = sum(m.folder_id == self.current_folder_id for m in messages)
            count = f"{len(messages)} messages"
            if summary and summary.total_count > loaded:  # older ones not loaded yet (G loads them)
                count = (
                    f"{len(messages)} of {summary.total_count + len(messages) - loaded} messages"
                )
            items = [(folder, "normal"), (count, "dim")]
            if unread:
                items.append((f"{unread} unread", "accent"))
            if table.threaded:
                items.append(("threads", "dim"))
            if table.unprioritized_only:
                items.append((f"{len(table.shown_messages())} without a priority", "accent"))
            if self._search_scope == "folder":
                found = len(table.shown_messages()) if table.search else 0
                items = [
                    (f"Search {folder}", "normal"),
                    (f"“{table.search}”" if table.search else "type to search", "accent"),
                    (f"{found} found", "dim"),
                ]
            top.items = tuple(items)
            status.info = f"{len(messages)} messages"
        elif mode == "priority":
            n = len(self.priority_store.list_entries(email_only=True))
            # Name the file, so it's obvious which todo.txt ewstui writes (the
            # full path is in the add/remove notices; it'd crowd the header).
            top.items = (
                ("Priority list", "normal"),
                (self.config.priority_file.name, "dim"),
                (f"{n} items", "dim"),
            )
            status.info = f"{n} items"
        else:
            end = self.calendar_range_start + timedelta(days=self.calendar_range_days - 1)
            top.items = (
                ("Calendar", "normal"),
                (f"{self.calendar_range_start:%d %b} – {end:%d %b}", "dim"),
                ("week grid" if self.config.calendar_view == "week" else "agenda", "dim"),
            )
            status.info = ""

    def on_tabs_tab_activated(self, event: Tabs.TabActivated) -> None:
        mode = event.tab.id.removeprefix("mode-")
        if mode != "mail":  # the event-from-email panel belongs to the email view
            for panel in self.screen.query(EventFromEmailPanel):
                panel.remove()
        views = {"mail": "#main", "priority": "#priority", "calendar": "#calendar"}
        for name, selector in views.items():
            self.query_one(selector).set_class(name != mode, "hidden")
        self._show_calendar_widget(mode == "calendar")
        self._set_mode_status(mode)
        if mode == "mail":
            self.query_one("#messages", MessageTable).focus()
            if self._pending_jump is not None:  # from the priority view (Enter/o)
                pending, self._pending_jump = self._pending_jump, None
                self._jump_to_entry(*pending)
        elif mode == "priority":
            self.load_priority_list()
            self.query_one("#priority", PriorityView).focus()
        else:
            self.load_calendar_range()
            self._find_calendar_widget().focus()

    def _show_calendar_widget(self, visible: bool) -> None:
        """Show the calendar tab's widget in use (agenda or week grid) and
        hide the other.

        Parameters
        ----------
        visible : bool
            Whether the calendar tab is the one shown.
        """
        week = self.config.calendar_view == "week"
        self.query_one("#calendar", CalendarView).set_class(not (visible and not week), "hidden")
        self.query_one("#calendar-week", WeekGrid).set_class(not (visible and week), "hidden")

    def on_calendar_view_view_toggle_requested(
        self, event: CalendarView.ViewToggleRequested
    ) -> None:
        """v: switch the calendar between the agenda list and the week grid,
        keeping the cursor's event, and remember the choice in the profile.

        Parameters
        ----------
        event : CalendarView.ViewToggleRequested
            The request.
        """
        agenda, grid = (
            self.query_one("#calendar", CalendarView),
            self.query_one("#calendar-week", WeekGrid),
        )
        if self.config.calendar_view == "week":
            current = grid.find_cursor_event()
            self.config.calendar_view = "agenda"
            if current is not None:
                agenda.move_to_event(current.id)
        else:
            current_id = agenda.find_cursor_event_id()
            self.config.calendar_view = "week"
            if current_id is not None:
                grid.move_to_event(current_id)
        self._show_calendar_widget(True)
        self._find_calendar_widget().focus()
        self._update_status()
        if self.config.account and self.config.config_path:
            try:
                config_file.save_calendar_view(
                    self.config.config_path, self.config.account, self.config.calendar_view
                )
            except (OSError, config_file.ConfigFileError) as e:
                self.notify(f"Couldn't save the calendar view: {e}", severity="warning", timeout=8)

    def action_undo(self) -> None:
        if self._pending_removal:
            n = sum(self._in_flight.values())
            self.notify(
                f"Still working on {n} message(s) — undo once that's done", severity="warning"
            )
            return
        if not self.undo_stack:
            self.notify("Nothing to undo")
            return
        entry = self.undo_stack.pop()
        if isinstance(entry, list):  # a whole visual-selection batch
            self.notify(f"Restoring {len(entry)} messages…", timeout=3)
            self._undo_batch(entry)
            return
        try:
            restored = self.mail_client.move_message(
                entry.moved.folder_id, entry.moved.message_id, entry.original_folder_id
            )
        except Exception as e:  # noqa: BLE001 - e.g. already purged from Deleted Items
            self.notify(f"Undo failed: {e}", severity="error", timeout=10)
            return
        if entry.was_unread:
            self._note_own_unread_arrival(restored.folder_id)
        self.priority_store.relocate(
            entry.moved.message_id, restored.folder_id, restored.message_id
        )
        self.notify(f"Restored {entry.verb} message: {entry.subject}")
        table = self.query_one("#messages", MessageTable)
        # In thread view a restored Sent Items reply shows up in this folder's
        # threads too, so reload whenever threads are on.
        if table.threaded or self.current_folder_id in (
            entry.original_folder_id,
            entry.moved.folder_id,
        ):
            self.select_folder(self.current_folder_id)
            try:
                table.move_cursor(row=table.get_row_index(restored.message_id))
            except RowDoesNotExist:
                pass  # not listed here (older than the loaded page, or another folder)

    async def action_quit_or_close(self) -> None:
        """Ctrl+Q: in the compose view, save to Drafts and close it; with a
        compose view open under a popup, nothing (no text is thrown away);
        else quit."""
        if isinstance(self.screen, ComposeScreen):
            self.screen.action_cancel()
        elif any(isinstance(s, ComposeScreen) for s in self.screen_stack):
            self.bell()
        else:
            await self.action_quit()

    async def action_quit(self) -> None:
        """q / Ctrl+Q. While an email is still being sent (or saved to
        Drafts) in the background, quitting would lose it: warn first, and
        quit on the second press."""
        if self._unsent() and not self._quit_confirmed:
            self._quit_confirmed = True
            self.notify(
                f"Still sending {self._unsent()} email(s) — wait for it, or quit again to quit anyway "
                "(the email is lost)",
                severity="warning",
                timeout=10,
            )
            return
        await super().action_quit()

    def _unsent(self) -> int:
        """Emails being sent or saved to Drafts in the background."""
        return self._in_flight["sending"] + self._in_flight["saving draft"]

    def action_compose_new(self) -> None:
        def _send(result: dict) -> None:
            self.mail_client.send_mail(
                to=_split_addresses(result["to"]),
                subject=result["subject"],
                body=result["body"],
                cc=_split_addresses(result["cc"]) or None,
            )

        def _save_draft(result: dict) -> None:
            self.mail_client.save_draft(
                to=_split_addresses(result["to"]),
                subject=result["subject"],
                body=result["body"],
                cc=_split_addresses(result["cc"]) or None,
            )

        self._compose_and_send(
            ComposeScreen(), _send, sent_message="Message sent", save_draft=_save_draft
        )

    # -- links in the current email (U) ----------------------------------------

    def action_toggle_recipients(self) -> None:
        """e (or a click on "+N more"): show every To/Cc recipient of the
        email in the reading pane, one per line with address; e folds again."""
        if self.query_one(StatusBar).mode != "MAIL":
            return
        self.query_one("#preview", PreviewPane).toggle_recipients()

    def action_show_links(self) -> None:
        """List the links in the email shown in the reading pane; the chosen
        one opens in the default browser."""
        if self.query_one(StatusBar).mode != "MAIL" or not self.current_message_id:
            return
        message_id = self.current_message_id
        detail = self._previewed(message_id)
        if detail is not None:
            self._pick_link(detail)
            return
        self._fetch_for_links(self._folder_of(message_id), message_id)

    @work(thread=True, exclusive=True, group="links")
    def _fetch_for_links(self, folder_id: str, message_id: str) -> None:
        try:
            detail = self.mail_client.get_message(folder_id, message_id)
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(
                self.notify, f"Couldn't load the message: {e}", severity="error", timeout=10
            )
            return
        self.call_from_thread(self._pick_link, detail)

    def _pick_link(self, detail) -> None:
        links = extract_links(detail.body_text or "")
        if not links:
            self.notify("No links in this email")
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

        self.push_screen(LinkPickerScreen(detail.subject, links), _open)

    def action_show_help(self) -> None:
        # Help for the view you're in (the status bar's mode chip).
        self.push_screen(HelpScreen(self.query_one(StatusBar).mode.lower()))
