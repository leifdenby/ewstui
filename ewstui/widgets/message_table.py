from __future__ import annotations

from datetime import date, datetime

from rich.text import Text
from textual.binding import Binding
from textual.coordinate import Coordinate
from textual.geometry import Region
from textual.message import Message
from textual.widgets import DataTable
from textual.widgets.data_table import CellDoesNotExist, RowDoesNotExist

from ..date_groups import build_date_group_label
from ..ews_client import MessageSummary
from ..search import rank
from ..threads import build_threads, topic, tree_rows

MEETING_TAGS = {"invite": "invite · ", "cancellation": "cancelled · "}
# Keep this share of the visible rows in view above and below the cursor.
SCROLL_MARGIN_FRACTION = 0.25


def _fmt_when(dt, now: datetime | None = None) -> str:
    """Compact local date + time: 'Thu 25 Sep 14:05', or '25 Sep 2025 14:05'
    for another year. EWS gives UTC; convert to the machine's timezone.
    """
    if dt is None:
        return ""
    if dt.tzinfo is not None:
        dt = dt.astimezone()  # system local time
    now = now or datetime.now()
    return dt.strftime("%a %d %b %H:%M" if dt.year == now.year else "%d %b %Y %H:%M")


class MessageTable(DataTable):
    """Middle pane: messages in the current folder."""

    BINDINGS = [
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("g", "cursor_top", "Top", show=False),
        Binding("G", "cursor_bottom", "Bottom", show=False),
        Binding("left_curly_bracket", "previous_group", "Previous date group", show=False),
        Binding("right_curly_bracket", "next_group", "Next date group", show=False),
        Binding("l", "select_cursor", "Open", show=False),
        Binding("o", "select_cursor", "Open", show=False),
        Binding("h", "focus_folders", "Focus folders", show=False),
        Binding("r", "reply", "Reply"),
        Binding("R", "reply_all", "Reply all"),
        Binding("f", "forward", "Forward"),
        Binding("d", "delete", "Delete"),
        Binding("space", "toggle_read", "Toggle read", show=False),
        Binding("P", "add_to_priority", "Add to priority (unset)"),
        Binding("p", "add_to_priority_with_note", "Add to priority + note"),
        Binding("A", "archive", "Archive"),
        Binding("m", "move", "Move"),
        Binding("t", "toggle_threads", "Threads"),
        Binding("F", "toggle_unprioritized", "Only emails without a priority", show=False),
        Binding("v", "view_attachments", "Attachments"),
        Binding("C", "ask_agent", "Ask agent", show=False),
        Binding("V", "toggle_visual", "Select", show=False),
        Binding("escape", "cancel_visual", "Cancel selection", show=False),
    ]

    class MessageOpened(Message):
        def __init__(self, message_id: str, explicit: bool = False) -> None:
            self.message_id = message_id
            # True only when the user explicitly opened the message
            # (Enter/l) — false when this fires just from moving the
            # cursor with j/k, which should update the preview pane's
            # *content* without stealing keyboard focus away from the
            # list you're still navigating.
            self.explicit = explicit
            super().__init__()

    class ReplyRequested(Message):
        def __init__(self, message_id: str, reply_all: bool) -> None:
            self.message_id = message_id
            self.reply_all = reply_all
            super().__init__()

    class ForwardRequested(Message):
        def __init__(self, message_id: str) -> None:
            self.message_id = message_id
            super().__init__()

    class DeleteRequested(Message):
        def __init__(self, message_id: str) -> None:
            self.message_id = message_id
            super().__init__()

    class ToggleReadRequested(Message):
        def __init__(self, message_id: str) -> None:
            self.message_id = message_id
            super().__init__()

    class AddToPriorityRequested(Message):
        def __init__(self, message_id: str) -> None:
            self.message_id = message_id
            super().__init__()

    class AddToPriorityWithNoteRequested(Message):
        def __init__(self, message_id: str) -> None:
            self.message_id = message_id
            super().__init__()

    class ArchiveRequested(Message):
        def __init__(self, message_id: str) -> None:
            self.message_id = message_id
            super().__init__()

    class ThreadsToggled(Message):
        """t: the app refetches (threads need your Sent Items replies) and
        re-renders with `threaded`, keeping the cursor on `message_id`."""

        def __init__(self, threaded: bool, message_id: str | None) -> None:
            self.threaded = threaded
            self.message_id = message_id
            super().__init__()

    class UnprioritizedToggled(Message):
        """F: the list now shows only emails without a priority (or all again)."""

        def __init__(self, only: bool) -> None:
            self.only = only
            super().__init__()

    class MoveRequested(Message):
        def __init__(self, message_id: str) -> None:
            self.message_id = message_id
            super().__init__()

    class ViewAttachmentsRequested(Message):
        def __init__(self, message_id: str) -> None:
            self.message_id = message_id
            super().__init__()

    class AskAgentRequested(Message):
        """C: hand this email to an LLM agent with a typed instruction."""

        def __init__(self, message_id: str) -> None:
            self.message_id = message_id
            super().__init__()

    class FocusFoldersRequested(Message):
        """h: move keyboard focus back to the folder pane."""

    class MoreRequested(Message):
        """The cursor hit the last loaded row: j wants the next page, G
        (`to_end`) the whole folder, ending on its oldest email."""

        def __init__(self, to_end: bool) -> None:
            self.to_end = to_end
            super().__init__()

    class BulkRequested(Message):
        """An action on every message of a visual selection (V): `action`
        is "delete", "archive", "move", "toggle_read" or "add_to_priority"."""

        def __init__(self, action: str, message_ids: list[str]) -> None:
            self.action = action
            self.message_ids = message_ids
            super().__init__()

    class SearchCancelled(Message):
        """Esc on search results (no selection going): end the search."""

    class VisualChanged(Message):
        """Visual selection started, changed size or ended (status bar)."""

        def __init__(self, count: int) -> None:
            self.count = count  # selected messages; 0 = not in visual mode
            super().__init__()

    def __init__(self, *args, threaded: bool = False, date_groups: bool = True, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.threaded = threaded
        # Separator rows ("Today", "Yesterday", ...) between the emails; the
        # cursor never stops on them. Not in search results (ranked, not by date).
        self.date_groups = date_groups
        # What each row is, top to bottom: a message id, or None for a separator.
        self._row_ids: list[str | None] = []
        self._messages, self._by_id = [], {}
        self._priorities: dict[
            str, str | None
        ] = {}  # message id -> priority letter (see _pri_cell)
        # F: hide emails that have a priority letter (A-Z); those not on the
        # list and those on it without a priority yet ("-") stay.
        self.unprioritized_only = False
        # Visual selection (V): the row where it started; the selection is
        # every row between it and the cursor.
        self._anchor: int | None = None
        self._row_cells: dict[str, tuple] = {}  # message id -> cells as added (to un-highlight)
        self._painted: set[str] = set()  # rows currently drawn as selected
        # Search (/): the fuzzy filter on the rows, and matches Exchange's
        # search found beyond the loaded rows.
        self.search = ""
        self._extra: list[MessageSummary] = []
        # Ids Exchange's search returned: shown even when the words were in
        # the text rather than the subject/sender (after the fuzzy matches).
        self.server_matches: set[str] = set()

    def on_mount(self) -> None:
        self.cursor_type = "row"
        # Date before From/Subject, so it isn't pushed off the pane by a
        # long subject. P: the email's priority on the todo.txt list.
        self.add_column(" ")
        self.add_column("P", key="pri")
        self.add_columns("Received", "From", "Subject")

    def _pri_cell(self, message_id: str) -> str:
        """'A'-'Z' for a prioritized email, '-' for one on the list without
        a priority yet, blank if it isn't on the list."""
        if message_id not in self._priorities:
            return ""
        return self._priorities[message_id] or "-"

    def set_priorities(self, priorities: dict[str, str | None]) -> None:
        """Update the P column (cursor and everything else untouched).

        With the F filter on, an email that just got a priority leaves the
        list; the cursor goes on to the next email still shown.

        Parameters
        ----------
        priorities : dict of str to str or None
            Message id -> priority letter, None for one on the list
            without a priority yet.

        Returns
        -------
        None
        """
        self._priorities = dict(priorities)
        if self.unprioritized_only and any(
            self._is_prioritized(mid) for mid in self._row_ids if mid
        ):
            self._refill_keeping_place()
            return
        for m in self._messages:
            # Only emails with a row: a search or the F filter hides the
            # rest, and Textual raises CellDoesNotExist for a missing row.
            if m.id not in self._row_cells:
                continue
            cells = list(self._row_cells[m.id])
            cells[1] = self._pri_cell(m.id)
            self._row_cells[m.id] = tuple(cells)
            try:
                self.update_cell(m.id, "pri", cells[1])
            except (CellDoesNotExist, RowDoesNotExist, KeyError):
                pass

    def _is_prioritized(self, message_id: str) -> bool:
        """True if the email has a priority letter (not just "-" or blank).

        Parameters
        ----------
        message_id : str
            A message id.

        Returns
        -------
        bool
            Whether the F filter hides it.
        """
        return bool(self._priorities.get(message_id))

    def _filter_unprioritized(self, messages: list[MessageSummary]) -> list[MessageSummary]:
        """`messages` without the prioritized ones while the F filter is on.

        Parameters
        ----------
        messages : list of MessageSummary
            Messages in display order.

        Returns
        -------
        list of MessageSummary
            The same list (copied) when the filter is off.
        """
        if not self.unprioritized_only:
            return list(messages)
        return [m for m in messages if not self._is_prioritized(m.id)]

    def _refill_keeping_place(self) -> None:
        """Re-fill the rows (the filter changed what's shown) keeping the
        cursor on its email, or if that's gone on the next email below it
        (above, at the end) that's still shown; the preview follows then.

        Returns
        -------
        None
        """
        current = self._current_message_id()
        candidates = [mid for mid in self._row_ids if mid is not None]
        if current in candidates:  # nearest first: below, then above
            i = candidates.index(current)
            candidates = [current, *candidates[i + 1 :], *reversed(candidates[:i])]
        shown = {m.id for m in self.shown_messages()}
        target = next((mid for mid in candidates if mid in shown), None)
        self._render(target)
        if target is not None and target != current:
            self.post_message(self.MessageOpened(target))  # the preview follows

    def action_toggle_unprioritized(self) -> None:
        """F: show only emails without a priority letter, or all again.

        Returns
        -------
        None
        """
        self.unprioritized_only = not self.unprioritized_only
        self._refill_keeping_place()
        self.post_message(self.UnprioritizedToggled(self.unprioritized_only))

    # -- rows: flat list, or threads ------------------------------------------
    #
    # Thread view: every message is still its own row (so every action
    # applies to exactly the row you're on), but grouped by conversation:
    # each thread is a tree — its first message, replies nested under the
    # message they answer with ├─/└─ guides — and threads are placed in the
    # newest-first order by their most recent message.

    threaded = False
    _messages: list[MessageSummary]
    _by_id: dict[str, MessageSummary]
    _home_folder: str | None = None

    def set_messages(
        self,
        messages: list[MessageSummary],
        keep_cursor_on: str | None = None,
        home_folder_id: str | None = None,
        priorities: dict[str, str | None] | None = None,
    ) -> None:
        """Replace the rows. With `keep_cursor_on` (a message id), the
        cursor stays on that message (if still listed) and no MessageOpened
        is posted, so a background refresh doesn't refetch/reset the preview.
        `priorities` (message id -> letter) fills the P column; omitted, the
        last one given is kept.
        """
        self._messages = list(messages)
        listed = {m.id for m in messages}
        self._extra = [m for m in self._extra if m.id not in listed]
        self._by_id = {m.id: m for m in [*messages, *self._extra]}
        if home_folder_id is not None:
            self._home_folder = home_folder_id
        if priorities is not None:
            self._priorities = dict(priorities)
        self._render(keep_cursor_on)

    def remove_messages(self, message_ids: set[str]) -> None:
        """Drop these rows right away (they're being deleted / archived /
        moved in the background), the cursor going to the next email below
        (above, at the end) and the preview following; the list stays
        scrolled where it was."""
        if not any(mid in self._by_id for mid in message_ids):
            return
        scroll_y = self.scroll_y
        self._messages = [m for m in self._messages if m.id not in message_ids]
        self._extra = [m for m in self._extra if m.id not in message_ids]
        self._by_id = {m.id: m for m in [*self._messages, *self._extra]}
        self._refill_keeping_place()
        self.keep_scroll(scroll_y)

    def set_search(self, query: str, extra: list[MessageSummary] | None = None) -> None:
        """Show only the rows matching `query`, best first ("" shows all
        again). `extra`: more matches (from Exchange's search) to include
        than the loaded rows. The cursor goes to the best match."""
        self.search = query
        if extra is not None:
            listed = {m.id for m in self._messages}
            self._extra = [m for m in extra if m.id not in listed]
        if not query:
            self._extra = []
            self.server_matches = set()
        self._by_id = {m.id: m for m in [*self._messages, *self._extra]}
        self._render(None)

    def shown_messages(self) -> list[MessageSummary]:
        """The rows, in order: all, or the matches while searching (without
        the prioritized ones while the F filter is on)."""
        if not self.search:
            return self._filter_unprioritized(self._messages)
        candidates = self._filter_unprioritized([*self._messages, *self._extra])
        ranked = rank(candidates, self.search)
        shown = {m.id for m in ranked}
        return ranked + [m for m in candidates if m.id in self.server_matches and m.id not in shown]

    def _render(self, keep: str | None = None) -> None:
        if keep is None:
            self._fill()
            return
        with self.prevent(DataTable.RowHighlighted):
            self._fill()
            try:
                self.move_cursor(row=self.get_row_index(keep), animate=False)
            except RowDoesNotExist:
                pass  # gone (deleted/moved elsewhere); cursor stays at the top

    def _fill(self) -> None:
        self._row_ids = []
        self.clear()
        self._row_cells, self._painted = {}, set()
        if self._anchor is not None:  # the rows changed under the selection: drop it
            self._anchor = None
            self.post_message(self.VisualChanged(0))
        if self.search:  # search results: a flat list, best match first
            for m in self.shown_messages():
                self._add_message_row(m, m.subject)
            return
        today = date.today()
        group: str | None = None  # the label of the last separator added
        messages = self.shown_messages()
        if not self.threaded:
            for m in messages:
                group = self._add_separator_if_new_group(m, group, today)
                self._add_message_row(m, m.subject)
            return
        for thread in build_threads(messages):
            # Upside-down tree: newest message on top, the original at the bottom.
            for i, (m, prefix) in enumerate(tree_rows(thread, newest_on_top=True)):
                if i == 0:  # a thread goes under the day of its newest message
                    group = self._add_separator_if_new_group(m, group, today)
                # The top row (newest) and the original show the subject; a
                # reply in between with the thread's own topic shows only its
                # tree guide (mutt-style); a changed subject is shown in full.
                show = i == 0 or not prefix or topic(m.subject) != thread.topic
                self._add_message_row(m, prefix + (m.subject if show else ""))

    def _add_separator_if_new_group(
        self, m: MessageSummary, group: str | None, today: date
    ) -> str | None:
        """Add a separator row ("Today", "Yesterday", ...) above `m` if it
        falls in a different date group than the rows before it.

        Parameters
        ----------
        m : MessageSummary
            The message about to be added (the newest of its thread in
            thread view).
        group : str or None
            The label of the separator above the rows so far (None at the top).
        today : date
            The local date the groups count from.

        Returns
        -------
        str or None
            The label of the group `m` is in (`group` unchanged when date
            groups are off).
        """
        if not self.date_groups:
            return group
        label = build_date_group_label(m.received, today)
        if label == group:
            return group
        style = f"bold {self.app.theme_variables.get('accent', '')}".strip()
        self._row_ids.append(None)  # before add_row: it re-validates the cursor
        self.add_row("", "", Text(label, style=style), "", "", key=f"day:{len(self._row_ids)}")
        return label

    def _add_message_row(self, m: MessageSummary, subject: str) -> None:
        flag = "" if m.is_read else "●"
        if self._home_folder and m.folder_id and m.folder_id != self._home_folder:
            # A thread reply from Sent Items; after a bare tree guide ("└─ ")
            # no extra space is needed.
            subject += "(sent)" if subject.endswith(" ") else " (sent)"
        tag = MEETING_TAGS.get(getattr(m, "kind", "mail"))
        if tag:  # invites and cancellations: after any tree guide, before the subject
            guide = subject[: len(subject) - len(subject.lstrip("│├└┌─ "))]
            subject = Text.assemble(
                guide, (tag, "dim"), subject[len(guide) :], end="", no_wrap=True
            )
        cells = (flag, self._pri_cell(m.id), _fmt_when(m.received), m.sender, subject)
        self._row_cells[m.id] = cells
        self._row_ids.append(m.id)
        self.add_row(*cells, key=m.id)

    # -- separators: the cursor steps over them ----------------------------------

    def _is_separator(self, row: int) -> bool:
        """True if `row` is a date separator rather than an email.

        Parameters
        ----------
        row : int
            A row index.

        Returns
        -------
        bool
            Whether that row is a separator (False for an index out of range).
        """
        return 0 <= row < len(self._row_ids) and self._row_ids[row] is None

    def find_message_row(self, row: int, step: int) -> int:
        """`row`, or if it's a separator the nearest email row going in
        direction `step`, or the other way if there's none that way.

        Parameters
        ----------
        row : int
            The row the cursor is heading for.
        step : int
            +1 to look down first, -1 to look up first.

        Returns
        -------
        int
            An email's row (or `row` itself if there are no emails).
        """
        for direction in (step, -step):
            r = row
            while 0 <= r < len(self._row_ids):
                if self._row_ids[r] is not None:
                    return r
                r += direction
        return row

    def validate_cursor_coordinate(self, value: Coordinate) -> Coordinate:
        """Keep the cursor off separators, whatever moved it (j/k, g/G, page
        keys, a click, move_cursor): step on in the direction it was going.

        Parameters
        ----------
        value : Coordinate
            Where the cursor is being moved to.

        Returns
        -------
        Coordinate
            That place, clamped to the table and moved off any separator.
        """
        value = super().validate_cursor_coordinate(value)
        if not self._is_separator(value.row):
            return value
        step = -1 if value.row < self.cursor_coordinate.row else 1
        return Coordinate(self.find_message_row(value.row, step), value.column)

    def list_message_ids_after(self, message_id: str, count: int) -> list[str]:
        """The ids of the next `count` emails below `message_id` (separators
        skipped), e.g. to fetch them ahead of time.

        Parameters
        ----------
        message_id : str
            The email to start below.
        count : int
            How many to return at most.

        Returns
        -------
        list of str
            Message ids, top to bottom; empty if `message_id` isn't listed.
        """
        if message_id not in self._row_ids:
            return []
        start = self._row_ids.index(message_id) + 1
        return [mid for mid in self._row_ids[start:] if mid is not None][:count]

    # -- visual selection (V) ---------------------------------------------------

    @property
    def in_visual_mode(self) -> bool:
        return self._anchor is not None

    def selected_ids(self) -> list[str]:
        """Message ids of the selected rows, top to bottom (empty if not in
        visual mode)."""
        if self._anchor is None or not self.row_count:
            return []
        lo, hi = sorted((self._anchor, self.cursor_row))
        return [
            self.coordinate_to_cell_key((row, 0)).row_key.value
            for row in range(lo, min(hi, self.row_count - 1) + 1)
            if not self._is_separator(row)
        ]

    def action_toggle_visual(self) -> None:
        if self._anchor is None and self.row_count:
            self._anchor = self.cursor_row
        else:
            self._anchor = None
        self._paint()

    def action_cancel_visual(self) -> None:
        if self._anchor is not None:
            self._anchor = None
            self._paint()
        elif self.search:  # Esc on search results: back to the whole folder
            self.post_message(self.SearchCancelled())

    def _paint(self) -> None:
        """Draw the selected rows highlighted; restore rows that left the
        selection. Tells the app how many are selected (status bar)."""
        wanted = set(self.selected_ids())
        colour = self.app.get_css_variables().get("input-selection-background", "blue")
        for message_id in wanted ^ self._painted:
            cells = self._row_cells.get(message_id)
            if cells is None:
                continue
            for column_key, value in zip(list(self.columns), cells):
                shown = (
                    Text(str(value), style=f"bold on {colour}") if message_id in wanted else value
                )
                try:
                    self.update_cell(message_id, column_key, shown)
                except (CellDoesNotExist, RowDoesNotExist, KeyError):
                    pass
        self._painted = wanted
        self.post_message(self.VisualChanged(len(wanted)))

    def _bulk(self, action: str) -> bool:
        """In visual mode: end the selection and ask the app to apply
        `action` to all of it. False when not selecting (single-row action)."""
        if self._anchor is None:
            return False
        ids = self.selected_ids()
        self._anchor = None
        self._paint()
        if ids:
            self.post_message(self.BulkRequested(action, ids))
        return True

    # -- scrolling: keep emails in view around the cursor ------------------------

    def scroll_margin(self) -> int:
        """Rows kept visible above and below the cursor (vim's scrolloff):
        a quarter of the rows on screen, fewer on a very short pane."""
        visible = self.scrollable_content_region.height - self._get_fixed_offset().top
        if visible < 5:
            return 0
        return min(max(2, int(visible * SCROLL_MARGIN_FRACTION)), (visible - 1) // 2)

    def _scroll_cursor_into_view(self, animate: bool = False) -> None:
        # DataTable scrolls just enough to show the cursor's row; scroll far
        # enough to show `scroll_margin` more rows past it as well.
        if self.cursor_type != "row":
            super()._scroll_cursor_into_view(animate=animate)
            return
        fixed = self._get_fixed_offset()
        _, y, width, height = self._get_row_region(self.cursor_row)
        margin = self.scroll_margin()
        region = Region(
            int(self.scroll_x) + fixed.left, y - margin, width - fixed.left, height + 2 * margin
        )
        self.scroll_to_region(region, animate=animate, spacing=fixed, force=True)

    def keep_scroll(self, scroll_y: float) -> None:
        """Put the list back at `scroll_y` once the rows are laid out (after
        a refill, e.g. an email deleted), keeping the cursor in view."""

        def restore() -> None:
            self.scroll_to(y=scroll_y, animate=False, force=True)
            self._scroll_cursor_into_view()

        self.call_after_refresh(restore)

    def _current_message_id(self) -> str | None:
        if self.row_count == 0 or self._is_separator(self.cursor_row):
            return None
        try:
            cell_key = self.coordinate_to_cell_key(self.cursor_coordinate)
        except Exception:
            return None
        return cell_key.row_key.value

    def folder_of(self, message_id: str) -> str | None:
        """The folder a listed message lives in (Sent Items for thread extras)."""
        m = self._by_id.get(message_id)
        return m.folder_id if m else None

    def action_cursor_top(self) -> None:
        if self.row_count:
            self.move_cursor(row=0)

    def action_cursor_bottom(self) -> None:
        if self.row_count:
            self.move_cursor(row=self.row_count - 1)
        if not self.search:
            self.post_message(self.MoreRequested(to_end=True))

    def list_group_start_rows(self) -> list[int]:
        """The row of the first email under each separator, top to bottom.

        Returns
        -------
        list of int
            Row indices; empty when there are no separators (date groups
            off, or search results).
        """
        return [
            row + 1
            for row, mid in enumerate(self._row_ids)
            if mid is None and row + 1 < len(self._row_ids) and self._row_ids[row + 1] is not None
        ]

    def action_next_group(self) -> None:
        """}: to the first email of the next date group (bell on the last one).

        Returns
        -------
        None
        """
        later = [row for row in self.list_group_start_rows() if row > self.cursor_row]
        if later:
            self.move_cursor(row=later[0])
        else:
            self.app.bell()

    def action_previous_group(self) -> None:
        """{: to the first email of this date group, or of the one before if
        already there (bell at the top).

        Returns
        -------
        None
        """
        earlier = [row for row in self.list_group_start_rows() if row < self.cursor_row]
        if earlier:
            self.move_cursor(row=earlier[-1])
        else:
            self.app.bell()

    def action_cursor_down(self) -> None:
        if self.row_count and self.cursor_row == self.row_count - 1 and not self.search:
            self.post_message(self.MoreRequested(to_end=False))
        super().action_cursor_down()

    def action_select_cursor(self) -> None:
        mid = self._current_message_id()
        if mid:
            self.post_message(self.MessageOpened(mid, explicit=True))

    def action_toggle_threads(self) -> None:
        self.post_message(self.ThreadsToggled(not self.threaded, self._current_message_id()))

    def action_reply(self) -> None:
        mid = self._current_message_id()
        if mid:
            self.post_message(self.ReplyRequested(mid, reply_all=False))

    def action_reply_all(self) -> None:
        mid = self._current_message_id()
        if mid:
            self.post_message(self.ReplyRequested(mid, reply_all=True))

    def action_forward(self) -> None:
        mid = self._current_message_id()
        if mid:
            self.post_message(self.ForwardRequested(mid))

    def action_delete(self) -> None:
        if self._bulk("delete"):
            return
        mid = self._current_message_id()
        if mid:
            self.post_message(self.DeleteRequested(mid))

    def action_toggle_read(self) -> None:
        if self._bulk("toggle_read"):
            return
        mid = self._current_message_id()
        if mid:
            self.post_message(self.ToggleReadRequested(mid))

    def action_add_to_priority(self) -> None:
        if self._bulk("add_to_priority"):
            return
        mid = self._current_message_id()
        if mid:
            self.post_message(self.AddToPriorityRequested(mid))

    def action_add_to_priority_with_note(self) -> None:
        if self.in_visual_mode:  # one note for many emails doesn't make sense; P adds them all
            self.app.bell()
            return
        mid = self._current_message_id()
        if mid:
            self.post_message(self.AddToPriorityWithNoteRequested(mid))

    def action_archive(self) -> None:
        if self._bulk("archive"):
            return
        mid = self._current_message_id()
        if mid:
            self.post_message(self.ArchiveRequested(mid))

    def action_move(self) -> None:
        if self._bulk("move"):
            return
        mid = self._current_message_id()
        if mid:
            self.post_message(self.MoveRequested(mid))

    def action_ask_agent(self) -> None:
        mid = self._current_message_id()
        if mid:
            self.post_message(self.AskAgentRequested(mid))

    def action_view_attachments(self) -> None:
        mid = self._current_message_id()
        if mid:
            self.post_message(self.ViewAttachmentsRequested(mid))

    def action_focus_folders(self) -> None:
        self.post_message(self.FocusFoldersRequested())

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        # Used by the app to drive the preview pane as you move j/k
        # through the list (mutt/aerc-style live preview).
        if (
            event.row_key is not None
            and event.row_key.value
            and not event.row_key.value.startswith("day:")
        ):
            self.post_message(self.MessageOpened(event.row_key.value))
        if self._anchor is not None:  # j/k grow or shrink the selection
            self._paint()
