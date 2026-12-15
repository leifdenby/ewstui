# Changelog

All notable changes to ewstui. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the version
numbers [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- `ewstui calendar add --repeat daily|weekly` creates a series: every
  `--interval N` days or weeks, ending `--until DATE` or after
  `--count N`, and without the occurrences given with `--skip DATE`
  (e.g. holidays). `--dry-run` shows how many occurrences it has.
  [\#44](https://github.com/leifdenby/ewstui/pull/44), @leifdenby
- `ewstui calendar invite` adds required and optional attendees and
  rooms to an event already in your calendar, or to its whole series,
  leaving the rest (e.g. Outlook's Teams details) as it is. Rooms can be
  given by name; only those added get the invitation, and only with
  `--send-invites`.
  [\#44](https://github.com/leifdenby/ewstui/pull/44), @leifdenby
- `c` (event from an email) invites everyone on the email by default:
  its sender, To and Cc (without you) fill a new invite field, and
  Ctrl+S sends them invitations (empty the field for an event in your
  calendar only). Ctrl+R opens the room finder from the panel, with
  them as attendees, and the room and time picked there are booked with
  the meeting. A meeting's notes start as a short "Re: <subject>" rather
  than the whole email, and Ctrl+E edits them.
  [\#41](https://github.com/leifdenby/ewstui/pull/41), @leifdenby
- Calendar: `D` goes to a date — browse a month calendar (`[`/`]` a
  month) or type one (`14 feb`, `+8w`, `in 2 months`) — e.g. to see if
  you're free two months from now; `t` goes back to today. Works in the
  agenda list and the week grid (cursor on the day).
  [\#42](https://github.com/leifdenby/ewstui/pull/42), @leifdenby
- An email with a table is handed to the agent (and written by `ewstui export`)
  with the table as a Markdown table, instead of one cell per line as in
  Exchange's plain-text version.
  [\#43](https://github.com/leifdenby/ewstui/pull/43), @leifdenby
- Tables in an email show as aligned columns in the reading pane (header
  cells bold), also when each cell holds paragraphs as Outlook writes
  them, instead of every cell on its own line.
  [\#43](https://github.com/leifdenby/ewstui/pull/43), @leifdenby
- Attendees can be looked up by name like an email's To / Cc, both in
  the new-event screen and in the room finder (after `a`): type a name
  and press Tab (or Ctrl+Space) to find the person in your address book
  and the directory (pick one if several match); they're added to the
  list, shown with their name.
  [\#35](https://github.com/leifdenby/ewstui/pull/35), @leifdenby
- The room finder always lists you as the first attendee row, with your
  free/busy for the day, so you see at a glance when you're free too. It
  can't be removed, and you aren't added to the invite (you're the
  organiser).
  [\#35](https://github.com/leifdenby/ewstui/pull/35), @leifdenby
- The calendar beside an email you're writing (Ctrl+O) shows each week's
  ISO week number (`w49`), as the week grid does.
  [\#33](https://github.com/leifdenby/ewstui/pull/33), @leifdenby
- `ewstui calendar add` creates a calendar event from the command line:
  all-day (`--start`/`--end` dates, end included) or timed (in
  `--timezone`), with location, Markdown notes, attendees, sensitivity,
  show-as, reminder and categories. It only saves the event: invitations
  go out only with `--send-invites`. `--dry-run` prints the event without
  saving it, `--json` prints it with its item id, and `--skip-if-exists`
  skips an event with the same subject and start.
  [\#34](https://github.com/leifdenby/ewstui/pull/34), @leifdenby

### Fixed

- A meeting invite's card (and the respond popup, `i`) now lists
  all-day events in your calendar (holidays, out of office) among its
  clashes, one clash per line ("all day Holiday", "10:00–10:15 Standup").
  An all-day invite now shows what it clashes with on every day it covers,
  instead of only "Clash: all-day meeting".
  [\#38](https://github.com/leifdenby/ewstui/pull/38), @leifdenby
- All-day events that span several days now show on their last day too
  (calendar week and month views, the new-event panel's clashes, invite
  cards). exchangelib gives an all-day event's last day as its end, and
  ewstui read that as an exclusive end. All-day events made with `c` on an
  email were also saved one day too long in Exchange: since their end was
  given as a date, exchangelib added another day to it. That is fixed too,
  but events already created that way stay a day too long and need
  correcting in Outlook. `ewstui calendar add` was not affected, and
  `ewstui calendar` output is unchanged (an all-day event's end is still
  its last day).
  [\#39](https://github.com/leifdenby/ewstui/pull/39), @leifdenby
- The new-event-from-email panel (`c`) now lists every event in your
  calendar that the new event clashes with, one per line, on every day it
  covers. All-day events are included. Before, an all-day event (the
  default for a save-the-date with no times) only said "Clash: all-day
  meeting", and a range of days showed only the first day.
  [\#37](https://github.com/leifdenby/ewstui/pull/37), @leifdenby
- Archiving, deleting or moving an unread email (and undoing that) no
  longer brings up a "New mail" notification for the folder it landed in;
  only mail that actually arrives is announced.
  [\#31](https://github.com/leifdenby/ewstui/pull/31), @leifdenby
- A reply to a meeting invite that was later updated (e.g. an acceptance
  of the first version) no longer nests under the newer re-send, so it no
  longer jumps to the top of the thread under the wrong date heading.
  [\#32](https://github.com/leifdenby/ewstui/pull/32), @leifdenby

## [0.2.0] — 2026-11-30

Calendar events open in full (attendees, answers, description) and can be
answered from there; a week grid next to the agenda; `C` works in
Alacritty; folder trees and searches can be exported. Nothing to do on
upgrade: existing config files keep working.

### Added

- Paths in `config.toml` (account paths such as `priority_file` and
  `attachment_dir`, `[contacts]` paths, `[llm-agent] workdir`) expand
  environment variables (`$HOME`, `${XDG_DATA_HOME}`, ...) as well as
  `~`, so one config file works on machines with different home
  directories. Saving an account keeps the variable as written.
  [\#22](https://github.com/leifdenby/ewstui/pull/22), @leifdenby
- `ewstui folders [--filter TEXT] [--hidden] [--json]` lists every mail
  folder's path, as `ewstui export` takes it, with its total and unread
  counts.
  [\#21](https://github.com/leifdenby/ewstui/pull/21), @leifdenby
- `ewstui export FOLDER --recursive --out DIR` exports every non-empty
  folder under FOLDER into its own subdirectory `DIR/<relative path>/`
  (each a normal, separately refreshable export) and lists them in
  `DIR/index.json` (`source.kind: "tree"`), so `--update DIR` refreshes
  the whole tree, including subfolders created since. Prints one line
  per folder; `--subfolder NAME` (repeatable) restricts a run to part of
  the tree.
  [\#21](https://github.com/leifdenby/ewstui/pull/21), @leifdenby
- `ewstui search QUERY --export DIR [--thread] [--no-attachments]`
  exports the hits; with `--thread` each conversation is looked up once.
  The search is recorded in `index.json` (`source.kind: "search"`), so
  `ewstui export --update DIR` runs it again and adds new hits.
  [\#21](https://github.com/leifdenby/ewstui/pull/21), @leifdenby
- `ewstui search --query QUERY` (repeatable) searches for several
  things in one run (e.g. a name and an address), and
  `--exclude-subject WORD` (repeatable) drops hits by subject.
  [\#21](https://github.com/leifdenby/ewstui/pull/21), @leifdenby
- Calendar: Enter (or `o` / `l`) on an event opens it in full: when, where,
  the organizer, your own answer, who's invited and whether they
  accepted, declined or haven't answered, the rooms, and the
  description. It opens at once, and the attendees and description are
  filled in from the server in the background. In the popup, `i`
  accepts, tentatively accepts or declines the meeting, or changes the
  answer you gave (with a note, sent or only in your calendar, and a new
  time to propose, as for an invite in the mail). `U` opens a link from
  the description, `Y` copies the description, `T` joins its Teams
  meeting and `d` deletes it.
  [\#23](https://github.com/leifdenby/ewstui/pull/23), @leifdenby
- Calendar: a week grid, like Outlook's week view. `v` switches the
  Calendar tab between the agenda list and the grid: a column per day
  (Monday-Friday), half-hour rows labelled on the hour, events as blocks
  over their rows (overlapping ones side by side, the bar on the left
  coloured by busy / tentative / out of office / free), all-day events in
  a strip above, and a red line at the time now. It shows 08:00-18:00
  (more on a tall terminal); `Ctrl+u` / `Ctrl+d` or the mouse wheel
  scroll the hours, and ↑N / ↓N in a day's header count events out of
  view. `h` / `l` move between days, `j` / `k` between the day's events
  (scrolling to them), `g` / `G` the first / last; Enter or `o` opens the
  event, and `n`, `f`, `d`, `T`, `[` / `]` work as in the agenda. On a
  narrow terminal fewer days are shown, around the cursor. With
  `--account` the choice is remembered (`calendar_view = "week"` in the
  profile).
  [\#24](https://github.com/leifdenby/ewstui/pull/24), @leifdenby
- Calendar: in the event popup, a meeting with more than 8 attendees
  lists only the first 6 and how many more (the counts of who accepted
  or declined still cover everyone); `a` shows them all, and folds them
  again.
  [\#25](https://github.com/leifdenby/ewstui/pull/25), @leifdenby

### Fixed

- Calendar: moving the cursor no longer fetches the whole week from the
  server on every step, which froze the calendar on slow servers. It
  was being drawn into the mail reading pane, which is hidden in the
  Calendar tab, so nothing was visible anyway.
  [\#23](https://github.com/leifdenby/ewstui/pull/23), @leifdenby
- `C` (hand an email to an agent) works in Alacritty. On macOS it opens
  a new Alacritty tab (ewstui presses Cmd+T, as Alacritty can't be asked
  for a tab from outside; this needs Alacritty allowed under Privacy &
  Security → Accessibility) and types a short line that starts the
  agent in your own shell. If macOS refuses, and on Linux, it opens a
  new Alacritty window instead and says why. Alacritty is found on PATH
  or in `/Applications/Alacritty.app`.
  [\#26](https://github.com/leifdenby/ewstui/pull/26), @leifdenby

### Changed

- The version comes from the git tag (hatch-vcs) instead of being written
  by hand in `pyproject.toml`, and is `ewstui.__version__`. New:
  `ewstui --version`, and the version is the first line in the log.
  Between releases it's a dev version (`0.2.1.dev3+g1a2b3c4`), shown in
  the status bar without the `+…` part. Building from source now needs
  the git history (a tarball from PyPI has the version baked in).
  [\#27](https://github.com/leifdenby/ewstui/pull/27), @leifdenby
- Calendar: `n` (new event) fills in the start from the cursor: when the
  event under it ends, or, on an all-day event or a day with nothing on,
  that day at 09:00 (today: the next half hour). It used to be today at
  midnight, wherever the cursor was. In the agenda and the week grid.
  [\#28](https://github.com/leifdenby/ewstui/pull/28), @leifdenby
- `ewstui export FOLDER` refuses a folder that holds no emails itself
  while its subfolders do, and says how many subfolders and emails there
  are (pointing to `--recursive`), instead of quietly writing an empty
  export.
  [\#21](https://github.com/leifdenby/ewstui/pull/21), @leifdenby
- `ewstui export --with-sent` finds your replies with one Sent Items
  search per 50 of the folder's conversations, instead of paging through
  Sent Items back to the folder's oldest email. The same replies are
  found, but a folder with mail from years ago no longer takes minutes.
  `scripts/time_with_sent.py` times both ways against a real mailbox.
  [\#21](https://github.com/leifdenby/ewstui/pull/21), @leifdenby
- `ewstui export` shows progress when stderr isn't a terminal too: a
  plain line when each folder starts and every 50 emails in bigger ones,
  flushed at once, instead of nothing until the end.
  [\#21](https://github.com/leifdenby/ewstui/pull/21), @leifdenby

## [0.1.0] — 2026-11-20

First release. A terminal email + calendar client for Microsoft Exchange
that talks **EWS directly**, for servers where IMAP is switched off and
you'd rather not run a DavMail-style gateway. Vim-style keys, built on
Textual and exchangelib. Install with `uv tool install ewstui` (or
`pipx install ewstui`); try it without a server: `ewstui --demo`.

### Mail

- Three panes (folders · list · reading pane, side by side or stacked),
  thread view, Today / Yesterday / … date groups with `{` `}` to jump
  between them, fuzzy search as you type plus Exchange's own search.
- Formatted HTML emails in the reading pane, links (`U`), copy text with
  the mouse or `y` / `Y`.
- Reply / reply all / forward written in Markdown; replies keep the
  original's formatting; drafts saved and edited; To / Cc look people up
  in the directory and in your own address book (`contacts.toml`, synced
  from person notes).
- Delete, archive, move (one email or a visual selection, `V`), all
  undoable with `u`.
- Attachments: open, or save one or several to any folder, with download
  progress.
- Invites: accept / tentative / decline with a note or a proposed new
  time, see your calendar for that day beside it, remove cancelled
  meetings.

### Priority list (`2`)

- Turn emails into todo.txt entries with a priority (A/B/C), a note and
  `due:` / `t:` dates; `F` shows only emails not on the list yet; changes
  made to the file elsewhere show up live.

### Calendar (`3`)

- Week view, new events (also from an email, `c`), Teams meetings (`T`),
  and a room finder: free rooms × times, select and book.

### Hand an email to an LLM agent (`C`)

- Type what you want done; the email and its attachments go in a folder,
  and Claude Code (or another agent CLI) starts in a new terminal tab,
  working on your mailbox through ewstui's command line. Configured in
  `[llm-agent]`.

### Command line

- `ewstui export` (folders or single emails to text + index.json),
  `search`, `calendar`, `contacts`, and `draft` (an email written in
  Markdown, new, reply or forward, with attachments, saved to Drafts or
  sent).

### Login & connection

- OAuth2, NTLM, Basic and Kerberos (`ewstui[kerberos]`), with `auto`
  falling back from modern auth.
- Password from `EWSTUI_PASSWORD`, **1Password** (`password_op_ref`, via
  the `op` CLI), the macOS Keychain with Touch ID, or a prompt.
- Named accounts in `~/.config/ewstui/config.toml`; colour themes.
- Made for slow or flaky gateways: short timeouts, keepalive, reconnect
  after sleep, a connection indicator in the status bar, and slow work
  (delete / archive / move, sending, attachment downloads) in the
  background so the UI doesn't freeze.

Requires Python 3.10+. MIT licence.

[Unreleased]: https://github.com/leifdenby/ewstui/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/leifdenby/ewstui/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/leifdenby/ewstui/releases/tag/v0.1.0
