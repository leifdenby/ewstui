"""
Single source of truth for the vim-ish bindings, used by the help
overlay (press `?`) and the status bar hints. The actual key -> action
wiring lives on each widget/screen (Textual's BINDINGS), since that's how
Textual scopes key handling — this module is documentation, not a
dispatch table.
"""

GLOBAL_KEYS = [
    ("j / k", "move down / up"),
    ("g / G", "top / bottom"),
    ("o / Enter", "open folder / email"),
    ("l / h", "next / previous pane"),
    ("Tab / S-Tab", "next / previous pane"),
    ("1 / 2 / 3", "mail / priority / calendar"),
    ("Ctrl+l", "refresh (also every few minutes)"),
    ("w", "compose a new message"),
    ("u", "undo delete / archive / move"),
    ("Esc", "cancel / close"),
    ("?", "this help"),
    ("q", "quit"),
]

MAIL_KEYS = [
    ("r / R", "reply / reply all"),
    ("f", "forward (with its attachments)"),
    ("d", "delete (to Deleted Items)"),
    ("A", "archive"),
    ("m", "move to folder (type to filter)"),
    ("Space", "toggle read / unread"),
    ("t", "thread view on / off"),
    ("{ / }", "previous / next date group (Today, Yesterday, ...)"),
    ("v", "attachments: save + open"),
    ("U", "open a link from the email in the browser"),
    ("e", "all To / Cc recipients (e again folds)"),
    ("i", "answer an invite / remove a cancelled meeting"),
    ("c", "calendar event from the email: save-the-dates, or a meeting with everyone on it"),
    ("C", "ask an LLM agent (Claude) to do something with the email, in a new tab"),
    ("/", "search this folder (fuzzy, as you type)"),
    ("p / P", "add to priority list (+ note, ↑/↓ priority / none); p on a listed one edits both"),
    ("F", "only emails without a priority on / off"),
    ("V", "select several (j/k), then d/A/m/Space/P"),
    ("Esc", "cancel the selection"),
]

PREVIEW_KEYS = [
    ("j / k", "scroll a line"),
    ("Ctrl+d / u", "half a page down / up"),
    ("Ctrl+f / b", "page down / up (Space too)"),
    ("g / G", "top / bottom of the message"),
    ("h", "back to the message list"),
    ("U", "links in this email"),
    ("e", "all To / Cc recipients"),
    ("H", "formatted (HTML) / plain text"),
    ("mouse drag", "select text (double-click: all)"),
    ("y / Ctrl+c", "copy the selected text"),
    ("Y", "copy the whole email text"),
    ("r R f", "reply / all, forward"),
    ("d A m", "delete, archive, move"),
    ("P / p v", "priority (+ note), attachments"),
    ("i", "answer the invite"),
    ("c", "calendar event / meeting from the email"),
    ("C", "ask an LLM agent to do something with it"),
]

CALENDAR_KEYS = [
    ("Enter / o", "event details: who's invited, answers, description"),
    ("  then i", "accept / tentative / decline (or change your answer)"),
    ("  then a", "all attendees of a big meeting (folded to 6)"),
    ("n", "new event, after the one under the cursor"),
    ("d", "delete event"),
    ("[ / ]", "previous / next week"),
    ("D", "go to a date: browse months ([ ]) or type one (14 feb, +8w, in 2 months)"),
    ("t", "back to today"),
    ("f", "find a free meeting room"),
    ("T", "join its Teams meeting / make it one in Teams"),
    ("v", "agenda list / week grid (remembered with --account)"),
]

WEEK_GRID_KEYS = [
    ("h / l", "previous / next day"),
    ("j / k", "next / previous event that day"),
    ("g / G", "the day's first / last event"),
    ("Ctrl+u / d", "earlier / later in the day (mouse wheel too)"),
]

ROOM_KEYS = [
    ("[ / ]", "previous / next day"),
    ("h / l", "earlier / later slot"),
    ("j / k", "room"),
    ("v", "select rooms × times"),
    ("Enter", "book cell or selection"),
    ("/", "find more rooms"),
    ("a", "add an attendee: type the address, Enter (or a name, Tab to look it up)"),
    ("x", "remove the attendee under the cursor"),
    ("r", "refresh availability"),
    ("t", "today"),
]

PRIORITY_KEYS = [
    ("A-Z", "set priority (current or selection)"),
    ("V", "visual selection, then a letter"),
    ("Esc", "cancel the selection"),
    ("x", "toggle complete"),
    ("d", "remove from the list"),
    ("Enter / o", "jump to the email"),
]

FOLDER_KEYS = [
    ("V", "pick up a folder: j/k move it, Enter/V put down"),
    ("Esc", "put it back where it was"),
    ("H", "hide / unhide the folder"),
    ("/", "find a folder by name"),
    (".", "show hidden folders (dimmed)"),
]

COMPOSE_KEYS = [
    ("Tab", "next field (To / Cc: a name is looked up first)"),
    ("Ctrl+s", "send / save"),
    ("Cmd+Enter", "send (if the terminal passes Cmd)"),
    ("Ctrl+Q / :wq", "save to Drafts and close"),
    (":q / :q!", "close if nothing written / throw it away"),
    ("Esc", "vim normal mode (never closes)"),
    ("Ctrl+Space", "To / Cc: look the line up (if macOS lets it through)"),
    ("Ctrl+O", "your calendar beside the email"),
    ("Ctrl+B / F", "calendar: earlier / later weeks"),
]

# The help overlay's two columns (tuxedo-style), per view: the view's own
# keys on the left (first, when stacked on a narrow terminal), the keys
# that work everywhere on the right.
HELP_COLUMNS = {
    "mail": [
        [("MAIL", MAIL_KEYS), ("READING PANE", PREVIEW_KEYS)],
        [("GLOBAL", GLOBAL_KEYS), ("FOLDERS", FOLDER_KEYS), ("COMPOSE", COMPOSE_KEYS)],
    ],
    "priority": [
        [("PRIORITY", PRIORITY_KEYS)],
        [("GLOBAL", GLOBAL_KEYS)],
    ],
    "calendar": [
        [("CALENDAR", CALENDAR_KEYS), ("WEEK GRID", WEEK_GRID_KEYS), ("FIND A ROOM", ROOM_KEYS)],
        [("GLOBAL", GLOBAL_KEYS)],
    ],
}

# Put in front of the mail hints when the email shown is a meeting item.
INVITE_HINTS = {"invite": "i answer invite", "cancellation": "i remove from calendar"}

# Short hints for the status bar, by what has focus.
STATUS_HINTS = {
    # {open}: the key the layout makes natural — "l" (right) when the next
    # pane is to the right, "o" when the email sits below the list.
    "folders": "j/k folder · {open} open · / find a folder · V move · H hide · . show hidden · ? help",
    "moving": "moving folder · j/k move it · Enter/V put down · Esc cancel",
    "search": "type to search · Enter/↓ to the results · Esc end the search",
    "find-folder": "type part of a folder's name · Enter open the top match · ↓ choose · Esc all folders",
    "event": "new event · h/l j/k [ ] pick a day · v select days · n next date · Tab next field · Ctrl+S create / invite · Ctrl+R room · Ctrl+E notes · Ctrl+T in Teams · Esc close",
    "messages": "{open} open · r reply · f forward · d delete · m move · A archive · / search · t threads · ? help",
    "preview": "j/k scroll · Ctrl+d/u half page · r reply · m move · A archive · P priority · y/Y copy · h back · ? help",
    "calendar": "j/k event · Enter details · n new · f find a room · T open in Teams · [ ] earlier/later · D go to date · t today · v week grid · ? help",
    "calendar-week": "h/l day · j/k event · Enter details · n new · f room · T Teams · [ ] week · D go to date · t today · Ctrl+u/d hours · v agenda · ? help",
    "priority": "A-Z priority · V select · x done · Enter jump to email · ? help",
    "visual": "{count} selected · j/k extend · d delete · A archive · m move · Space read · P priority · Esc cancel",
}
