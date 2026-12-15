"""
`ewstui export`: copy one mail folder (export_folder), a folder and every
folder under it (export_tree, `--recursive`), or selected emails and their
threads from any folder (export_messages, `--message`), to plain files,
for reading and searching outside ewstui (grep, scripts, an AI assistant).

    <out>/index.json                       where it came from + one record per email
    <out>/<date>_<subject>_<hash>.md       the email as text
    <out>/attachments/<same stem>/<file>   its file attachments

A tree export is one such directory per folder, at the folder's path
relative to the top folder, plus <out>/index.json listing them.

Works on the MailClient interface only (list_folders, list_messages,
get_message, list_attachments, save_attachment, sent_folder_id,
find_message, find_conversation, find_in_conversations), so the
demo backend stands in for tests. Re-running adds what's new and rewrites
what changed (by change key); emails already exported stay as they are.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path

from .ews_client import FolderSummary, MessageDetail, MessageSummary, safe_filename

FORMAT = "ewstui-export/1"
INDEX = "index.json"
PAGE = 100
# --with-sent: how far before the folder's oldest email to look for your
# replies in Sent Items (a conversation can start before what was filed).
SENT_LOOKBACK = timedelta(days=30)
# --recursive: the subdirectory for the top folder's own emails (the other
# folders' subdirectories are their paths relative to it).
TREE_TOP = "_root"


class ExportError(RuntimeError):
    pass


class ProgressPrinter:
    """Show an export's progress, as the ``progress(done, total)`` callback.

    On a terminal, a counter rewritten in place. Otherwise (run in the
    background, piped, by an agent) plain lines, each flushed at once: one
    when a folder starts, then one every `every` emails and at the end for
    folders that big.

    Parameters
    ----------
    stream : file or None
        Where to write (``sys.stderr`` if None).
    every : int
        Without a terminal: a line every this many emails.
    tty : bool or None
        Whether `stream` is a terminal (asked if None).

    Attributes
    ----------
    label : str
        What is being exported (e.g. a folder path), shown on each line;
        set it before each folder.
    """

    def __init__(self, stream=None, every: int = 50, tty: bool | None = None):
        import sys

        self.stream = stream or sys.stderr
        self.every = every
        self.tty = self.stream.isatty() if tty is None else tty
        self.label = ""

    def __call__(self, done: int, total: int) -> None:
        if not total:
            return
        prefix = f"{self.label}: " if self.label else ""
        if self.tty:
            print(
                f"\r{prefix}{done}/{total} emails",
                end="" if done < total else "\n",
                file=self.stream,
                flush=True,
            )
            return
        if done == 0:
            line = f"{prefix}{total} emails"
        elif total >= self.every and (done % self.every == 0 or done == total):
            line = f"{prefix}{done}/{total} emails"
        else:
            return
        print(line, file=self.stream, flush=True)


@dataclass
class Stats:
    folder_total: int = 0  # emails in the folder now
    exported: int = 0  # records in index.json still in the folder (or Sent Items)
    new: int = 0
    updated: int = 0  # changed on the server since the last run, rewritten
    unchanged: int = 0
    from_sent: int = 0  # your replies from Sent Items (--with-sent)
    attachments: int = 0
    skipped_embedded: int = 0  # forwarded emails etc. attached as items, not files


def folder_paths(
    folders: list[FolderSummary], include_hidden: bool = True
) -> dict[str, FolderSummary]:
    """Map each folder's path to the folder.

    Parameters
    ----------
    folders : list[FolderSummary]
        As ``list_folders()`` returns them: depth-first, each folder
        following its parent one level deeper.
    include_hidden : bool
        Also include folders hidden by default (Sync Issues etc.) and
        everything under them.

    Returns
    -------
    dict[str, FolderSummary]
        E.g. ``"Projects/0 - Proposals/SBEP"`` -> folder, in the order given.
    """
    out, stack, hidden = {}, [], []
    for f in folders:
        del stack[f.depth :]
        del hidden[f.depth :]
        parent_hidden = hidden[-1] if hidden else False
        stack.append(f.name)
        hidden.append(f.hidden_by_default or parent_hidden)
        if include_hidden or not hidden[-1]:
            out["/".join(stack)] = f
    return out


def folder_records(
    folders: list[FolderSummary], include_hidden: bool = False, text: str | None = None
) -> list[dict]:
    """List folders for ``ewstui folders``.

    Parameters
    ----------
    folders : list[FolderSummary]
        As ``list_folders()`` returns them.
    include_hidden : bool
        Also list folders hidden by default and everything under them.
    text : str or None
        Only list folders whose path contains this (any case).

    Returns
    -------
    list[dict]
        One record per folder, in the mailbox's order: path (as
        ``ewstui export FOLDER`` takes it), name, depth, total, unread, hidden.
    """
    wanted = (text or "").casefold()
    return [
        {
            "path": path,
            "name": f.name,
            "depth": f.depth,
            "total": f.total_count,
            "unread": f.unread_count,
            "hidden": f.hidden_by_default,
        }
        for path, f in folder_paths(folders, include_hidden=include_hidden).items()
        if wanted in path.casefold()
    ]


def subtree(folders: list[FolderSummary], path: str) -> list[tuple[str, str, FolderSummary]]:
    """Find a folder and every folder under it (not those hidden by default).

    Parameters
    ----------
    folders : list[FolderSummary]
        As ``list_folders()`` returns them.
    path : str
        The top folder's path (any case).

    Returns
    -------
    list[tuple[str, str, FolderSummary]]
        (path as the mailbox spells it, path relative to the top folder,
        folder), the top folder first with relative path ``""``.

    Raises
    ------
    ExportError
        If there's no folder at `path`.
    """
    top, _ = find_folder(folders, path)
    out = []
    for p, f in folder_paths(folders, include_hidden=_is_hidden_path(folders, top)).items():
        if p == top:
            out.append((p, "", f))
        elif p.startswith(top + "/"):
            out.append((p, p[len(top) + 1 :], f))
    return out


def _is_hidden_path(folders: list[FolderSummary], path: str) -> bool:
    """Whether the folder at `path` (as the mailbox spells it) is hidden by
    default, itself or through a parent: then its subtree is listed as well."""
    return path not in folder_paths(folders, include_hidden=False)


def describe_subfolders(folders: list[FolderSummary], path: str) -> tuple[int, int]:
    """Count the non-empty folders under a folder, and the emails in them.

    Parameters
    ----------
    folders : list[FolderSummary]
        As ``list_folders()`` returns them.
    path : str
        The folder's path.

    Returns
    -------
    tuple[int, int]
        (subfolders holding emails, emails in them), from the folders'
        item counts.
    """
    below = [f for _, rel, f in subtree(folders, path) if rel and f.total_count]
    return len(below), sum(f.total_count for f in below)


def find_folder(folders: list[FolderSummary], path: str) -> tuple[str, FolderSummary]:
    """The folder at `path` (case-insensitive, surrounding slashes ignored)
    with its path as the mailbox spells it."""
    paths = folder_paths(folders)
    wanted = "/".join(p.strip() for p in path.strip("/").split("/")).casefold()
    for p, f in paths.items():
        if p.casefold() == wanted:
            return p, f
    close = difflib.get_close_matches(wanted, [p.casefold() for p in paths], n=5, cutoff=0.4)
    spelled = {p.casefold(): p for p in paths}
    hint = "".join(f"\n  {spelled[c]}" for c in close) or "\n  (no similar folder paths)"
    raise ExportError(f"no folder {path!r}. Closest:{hint}")


def iter_all(client, folder_id: str):
    """Every message in the folder, newest first, a page at a time."""
    offset = 0
    while True:
        page = client.list_messages(folder_id, offset=offset, limit=PAGE)
        yield from page
        if len(page) < PAGE:
            return
        offset += len(page)


def _local(dt: datetime | None) -> datetime | None:
    """Exchange times are tz-aware (UTC); show them in local time."""
    if dt is None or dt.tzinfo is None:
        return dt
    return dt.astimezone()


def _iso(dt: datetime | None) -> str | None:
    dt = _local(dt)
    return dt.isoformat(timespec="seconds") if dt else None


def _slug(subject: str, width: int = 40) -> str:
    s = re.sub(r"^((re|sv|fw|fwd|vs|aw|wg)\s*:\s*)+", "", subject.strip(), flags=re.I)
    s = re.sub(r"[^\w]+", "-", s.casefold()).strip("-_")
    return s[:width].rstrip("-_") or "no-subject"


def message_key(detail: MessageDetail) -> str:
    """What identifies an email across runs: its Internet Message-ID,
    which survives moves (the EWS item id doesn't)."""
    return detail.internet_message_id or f"ews:{detail.id}"


def filename(detail: MessageDetail) -> str:
    when = _local(detail.received)
    stamp = when.strftime("%Y-%m-%d_%H%M") if when else "undated"
    digest = hashlib.sha1(message_key(detail).encode()).hexdigest()[:8]
    return f"{stamp}_{_slug(detail.subject)}_{digest}.md"


def _person(address: str, names: dict[str, str]) -> str:
    name = names.get(address)
    return f"{name} <{address}>" if name else address


def read_body_text(detail: MessageDetail) -> str:
    """Get the text of an email's body for a file.

    Exchange's plain-text version flattens tables to one cell per line,
    so an email whose HTML has a table is converted from the HTML to
    Markdown instead, which keeps the table as a table. Other emails use
    the plain-text body.

    Parameters
    ----------
    detail : MessageDetail
        The email.

    Returns
    -------
    str
        The body text, with no trailing whitespace.
    """
    if detail.body_html and re.search(r"<table\b", detail.body_html, re.IGNORECASE):
        from .compose_markdown import convert_html_to_markdown

        return convert_html_to_markdown(detail.body_html).rstrip()
    return (detail.body_text or "").rstrip()


def message_text(detail: MessageDetail, attachments: list[str]) -> str:
    """The email as a small text file: headers, then its body (see `read_body_text`)."""
    lines = [
        f"Subject: {detail.subject}",
        f"From: {_person(detail.sender, detail.names)}",
        f"To: {', '.join(_person(a, detail.names) for a in detail.to)}",
    ]
    if detail.cc:
        lines.append(f"Cc: {', '.join(_person(a, detail.names) for a in detail.cc)}")
    lines.append(f"Date: {_iso(detail.received) or '(none)'}")
    lines.append(f"Message-ID: {detail.internet_message_id or '(none)'}")
    if attachments:
        lines.append(f"Attachments: {', '.join(attachments)}")
    return "\n".join(lines) + "\n\n" + read_body_text(detail) + "\n"


def email_record(
    summary: MessageSummary,
    detail: MessageDetail,
    folder_id: str,
    source_folder: str,
    file: str,
    attachments: list[str],
) -> dict:
    def person(address):
        return {"name": detail.names.get(address), "address": address}

    return {
        "file": file,
        "date": _iso(detail.received),
        "subject": detail.subject,
        "from": person(detail.sender),
        "to": [person(a) for a in detail.to],
        "cc": [person(a) for a in detail.cc],
        "source_folder": source_folder,
        "present": True,
        "message_id": detail.internet_message_id,
        "ews_item_id": summary.id,
        "ews_folder_id": folder_id,
        "changekey": summary.changekey,
        "conversation_id": summary.conversation_id,
        "attachments": attachments,
    }


def load_index(out_dir: Path) -> dict | None:
    path = Path(out_dir) / INDEX
    if not path.exists():
        return None
    try:
        index = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ExportError(f"can't read {path}: {e}") from e
    if index.get("format") != FORMAT:
        raise ExportError(f"{path} isn't an {FORMAT} index (format: {index.get('format')!r})")
    return index


def write_index(out_dir: Path, index: dict) -> None:
    """Via a temporary file and a rename: an interrupted run leaves the
    previous index, never half of one."""
    path = Path(out_dir) / INDEX
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def describe_source(source: dict) -> str:
    """Describe what an export is a copy of, for messages to the user.

    Parameters
    ----------
    source : dict
        The ``source`` of an index.json.

    Returns
    -------
    str
        E.g. ``'Projects/SBEP' in you@corp.example`` or ``3 selected emails in you@corp.example``.
    """
    if source.get("kind") == "messages":
        what = f"{len(source.get('message_ids', []))} selected emails" + (
            " (+ threads)" if source.get("thread") else ""
        )
    elif source.get("kind") == "tree":
        what = f"the folder tree {source.get('folder_path')!r}"
    elif source.get("kind") == "search":
        what = f"a search for {', '.join(map(repr, source.get('queries', [])))}"
    else:
        what = repr(source.get("folder_path"))
    return f"{what} in {source.get('mailbox')}"


def check_source(existing: dict | None, source: dict, out_dir: Path) -> None:
    """Refuse to mix another source into an export directory.

    One folder of one mailbox per directory, or selected emails of one
    mailbox (more emails can be added to those).

    Parameters
    ----------
    existing : dict or None
        The directory's current index.json, if any.
    source : dict
        The ``source`` of the export about to be written.
    out_dir : Path
        The export directory (for the error message).

    Raises
    ------
    ExportError
        If the directory holds an export of something else.
    """
    if not existing:
        return
    old = existing.get("source", {})
    # Exports made before `--message` existed have no "kind": folders.
    old_kind, new_kind = old.get("kind", "folder"), source.get("kind", "folder")
    same = old.get("mailbox") == source.get("mailbox") and old_kind == new_kind
    if same and new_kind in ("folder", "tree"):
        same = old.get("folder_id") == source.get("folder_id")
    if not same:
        raise ExportError(
            f"{Path(out_dir) / INDEX} is an export of {describe_source(old)}, "
            f"not {describe_source(source)}. Use another --out directory."
        )


def git_commit() -> str | None:
    """The ewstui checkout's commit, if it's run from one ("-dirty" with
    uncommitted changes)."""
    try:
        out = subprocess.run(
            ["git", "-C", str(Path(__file__).resolve().parent), "describe", "--always", "--dirty"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def _save_attachments(
    client, folder_id: str, summary: MessageSummary, out_dir: Path, stem: str, stats: Stats
) -> list[str]:
    """Download the email's file attachments (an existing copy of the same
    name is kept, not downloaded again). Paths relative to `out_dir`."""
    dest = out_dir / "attachments" / stem
    saved = []
    for att in client.list_attachments(folder_id, summary.id):
        if not att.is_file:
            stats.skipped_embedded += 1
            continue
        path = dest / safe_filename(att.name)
        if not path.exists():
            path = client.save_attachment(folder_id, summary.id, att.id, dest)
        saved.append(path.relative_to(out_dir).as_posix())
    return saved


def _sent_replies(
    client, folder_messages: list[MessageSummary]
) -> tuple[str, list[MessageSummary]]:
    """Find your replies in Sent Items to a folder's conversations.

    Matched on conversation id, going back to SENT_LOOKBACK before the
    folder's oldest email, with a server-side restriction on Sent Items
    (``find_in_conversations``) rather than paging through it.

    Parameters
    ----------
    client : MailClient or DemoMailClient
        The mailbox.
    folder_messages : list[MessageSummary]
        The emails in the folder being exported.

    Returns
    -------
    tuple[str, list[MessageSummary]]
        The Sent Items folder id, and the replies, newest first.
    """
    sent_id = client.sent_folder_id()
    conversations = sorted({m.conversation_id for m in folder_messages if m.conversation_id})
    dates = [m.received for m in folder_messages if m.received]
    if not conversations or not dates:
        return sent_id, []
    cutoff = min(dates) - SENT_LOOKBACK
    return sent_id, client.find_in_conversations(sent_id, conversations, since=cutoff)


def _prepare_export(out_dir: Path, source: dict) -> tuple[dict | None, dict[str, dict]]:
    """Check an export directory and read the records already in it.

    Parameters
    ----------
    out_dir : Path
        The export directory (created if needed).
    source : dict
        The ``source`` of the export about to be written.

    Returns
    -------
    tuple[dict or None, dict[str, dict]]
        The existing index.json (if any), and its email records by
        ``message_key``, all marked ``present: False`` until seen again.
    """
    existing = load_index(out_dir)
    check_source(existing, source, out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    records = {
        r["message_id"] or f"ews:{r['ews_item_id']}": r for r in (existing or {}).get("emails", [])
    }
    for r in records.values():
        r["present"] = False  # until seen in this run
    return existing, records


def _export_items(
    client,
    todo: list[tuple[MessageSummary, str, str]],
    out_dir: Path,
    records: dict[str, dict],
    stats: Stats,
    attachments: bool,
    progress,
) -> None:
    """Write each email (and its attachments) unless it's unchanged since the last run.

    Parameters
    ----------
    client : MailClient or DemoMailClient
        Where the emails are fetched from.
    todo : list[tuple[MessageSummary, str, str]]
        (summary, folder id, folder name) of each email to export.
    out_dir : Path
        The export directory.
    records : dict[str, dict]
        The index records by ``message_key``; updated in place.
    stats : Stats
        Counts of new / updated / unchanged emails; updated in place.
    attachments : bool
        Whether to download file attachments.
    progress : callable or None
        Called as ``progress(0, total)`` first, then ``progress(done, total)``
        after each email.
    """
    by_item = {r["ews_item_id"]: r for r in records.values()}
    if progress:
        progress(0, len(todo))
    for done, (summary, folder_id, folder_name) in enumerate(todo, 1):
        known = by_item.get(summary.id)
        if known and known["changekey"] == summary.changekey and (out_dir / known["file"]).exists():
            known["present"] = True
            stats.unchanged += 1
        else:
            detail = client.get_message(folder_id, summary.id)
            previous = records.get(message_key(detail))
            file = previous["file"] if previous else filename(detail)
            saved = []
            if attachments and summary.has_attachments:
                saved = _save_attachments(
                    client, folder_id, summary, out_dir, Path(file).stem, stats
                )
            (out_dir / file).write_text(message_text(detail, saved), encoding="utf-8")
            records[message_key(detail)] = email_record(
                summary, detail, folder_id, folder_name, file, saved
            )
            if previous:
                stats.updated += 1
            else:
                stats.new += 1
        if progress:
            progress(done, len(todo))


def _write_export_index(
    out_dir: Path,
    existing: dict | None,
    records: dict[str, dict],
    stats: Stats,
    *,
    source: dict,
    exported_by: dict,
    description: str,
    now: datetime | None,
) -> None:
    """Fill in the totals in `stats` and write index.json.

    Parameters
    ----------
    out_dir : Path
        The export directory.
    existing : dict or None
        The previous index.json, for ``first_synced``.
    records : dict[str, dict]
        All email records, present or not.
    stats : Stats
        This run's counts; ``attachments`` and ``exported`` are set here.
    source, exported_by : dict
        Written into index.json as they are.
    description : str
        The index's human-readable ``description``.
    now : datetime or None
        The sync time (now if None).
    """
    stats.attachments = sum(len(r["attachments"]) for r in records.values() if r["present"])
    stats.exported = sum(1 for r in records.values() if r["present"])
    synced = _iso(now or datetime.now().astimezone())
    write_index(
        out_dir,
        {
            "format": FORMAT,
            "description": description,
            "source": source,
            "exported_by": exported_by,
            "first_synced": (existing or {}).get("first_synced") or synced,
            "last_synced": synced,
            "counts": {
                k: v for k, v in asdict(stats).items() if k not in ("new", "updated", "unchanged")
            },
            "emails": sorted(records.values(), key=lambda r: r["date"] or "", reverse=True),
        },
    )


def export_folder(
    client,
    folder: FolderSummary,
    out_dir: Path,
    *,
    source: dict,
    exported_by: dict,
    with_sent: bool = False,
    attachments: bool = True,
    now=None,
    progress=None,
) -> Stats:
    """Export `folder` into `out_dir` (see the module docstring); returns
    what happened. `source` and `exported_by` go into index.json as they
    are; `progress(done, total)` is called after each email."""
    out_dir = Path(out_dir)
    existing, records = _prepare_export(out_dir, source)

    stats = Stats()
    in_folder = list(iter_all(client, folder.id))
    stats.folder_total = len(in_folder)
    todo = [(m, folder.id, folder.name) for m in in_folder]
    if with_sent:
        sent_id, replies = _sent_replies(client, in_folder)
        todo += [(m, sent_id, "Sent Items") for m in replies]
        stats.from_sent = len(replies)

    _export_items(client, todo, out_dir, records, stats, attachments, progress)
    _write_export_index(
        out_dir,
        existing,
        records,
        stats,
        source=source,
        exported_by=exported_by,
        now=now,
        description=(
            f"Copy of the Exchange folder {source.get('folder_path')!r} in {source.get('mailbox')}, made with "
            "`ewstui export`. A read-only snapshot: changes here don't reach Exchange. Emails no longer in the "
            "folder are kept with present: false. Refresh with: ewstui export --update <this directory>"
        ),
    )
    return stats


def _tree_dir(rel: str) -> str:
    """The subdirectory of a tree export for a folder.

    Parameters
    ----------
    rel : str
        The folder's path relative to the top folder (``""`` for the top folder).

    Returns
    -------
    str
        E.g. ``"Past/Bob"``, each part made safe as a file name;
        TREE_TOP for the top folder's own emails.
    """
    return "/".join(safe_filename(part) for part in rel.split("/")) if rel else TREE_TOP


def _in_subfolders(rel: str, subfolders: list[str]) -> bool:
    """Whether a folder (path relative to the top folder) is one of
    `subfolders` (relative paths, any case) or under one."""
    rel = rel.casefold()
    return any(rel == s or rel.startswith(s + "/") for s in (_norm_rel(s) for s in subfolders))


def _norm_rel(path: str) -> str:
    return "/".join(p.strip() for p in path.strip("/").split("/")).casefold()


def _add_stats(total: Stats, stats: Stats) -> None:
    for k, v in asdict(stats).items():
        setattr(total, k, getattr(total, k) + v)


def _stored_subfolders(old_source: dict | None, run: list[str] | None) -> list[str] | None:
    """The part of the tree an export directory covers after this run.

    Parameters
    ----------
    old_source : dict or None
        The tree index's ``source`` before this run (None on the first run).
    run : list[str] or None
        This run's ``--subfolder`` restriction (None: the whole tree).

    Returns
    -------
    list[str] or None
        None for the whole tree, else the subfolders named in any run.
    """
    if old_source is None:
        return list(run) if run else None
    old = old_source.get("subfolders")
    if old is None or not run:
        return None
    return list(dict.fromkeys([*old, *run]))


def export_tree(
    client,
    path: str,
    out_dir: Path,
    *,
    source: dict,
    exported_by: dict,
    with_sent: bool = False,
    attachments: bool = True,
    subfolders: list[str] | None = None,
    now=None,
    progress=None,
    on_folder=None,
) -> tuple[list[dict], Stats]:
    """Export a folder and every folder under it, each into its own subdirectory.

    Each folder holding emails (or exported before) goes to
    ``out_dir/<path relative to the top folder>/`` (the top folder's own
    emails to ``out_dir/TREE_TOP/``) as ``export_folder`` writes it, so
    each stays refreshable on its own. ``out_dir/index.json``
    (``source.kind: "tree"``) lists the folders, so that refreshing the
    tree also picks up folders created since.

    Parameters
    ----------
    client : MailClient or DemoMailClient
        The mailbox.
    path : str
        The top folder's path (any case).
    out_dir : Path
        The export directory (created if needed).
    source : dict
        Mailbox, account, EWS URL (written into each index.json).
    exported_by : dict
        Written into each index.json as it is.
    with_sent, attachments : bool
        As for ``export_folder``.
    subfolders : list[str] or None
        Only export these folders (paths relative to the top folder, any
        case) and the folders under them. None: the whole tree.
    now : datetime or None
        The sync time (now if None).
    progress : callable or None
        ``progress(done, total)`` after each email; its ``label``
        attribute, if it has one, is set to each folder's path.
    on_folder : callable or None
        Called as ``on_folder(entry, stats)`` after each folder, with its
        entry in the tree index and its Stats.

    Returns
    -------
    tuple[list[dict], Stats]
        The tree index entries of the folders exported in this run, and
        their Stats added up.

    Raises
    ------
    ExportError
        If the folder or a subfolder isn't found, or `out_dir` holds
        another export.
    """
    out_dir = Path(out_dir)
    folders = client.list_folders()
    tree = subtree(folders, path)
    top_path, _, top = tree[0]
    source = {
        **source,
        "kind": "tree",
        "folder_path": top_path,
        "folder_id": top.id,
        "with_sent": with_sent,
        "attachments": attachments,
    }
    existing = load_index(out_dir)
    check_source(existing, source, out_dir)
    if subfolders:
        relative = {rel.casefold() for _, rel, _ in tree if rel}
        unknown = [s for s in subfolders if _norm_rel(s) not in relative]
        if unknown:
            raise ExportError(
                f"no subfolder {unknown[0]!r} under {top_path!r}. "
                f"List them with: ewstui folders --filter {top_path!r}"
            )
        tree = [t for t in tree if t[1] and _in_subfolders(t[1], subfolders)]
    out_dir.mkdir(parents=True, exist_ok=True)

    known = {f["folder_id"]: f for f in (existing or {}).get("folders", [])}
    used = {f["dir"]: fid for fid, f in known.items()}
    entries, total = [], Stats()
    for full, rel, folder in tree:
        before = known.get(folder.id)
        if not folder.total_count and not before:
            continue
        if before:
            sub = before["dir"]
        else:
            sub, n = _tree_dir(rel), 1
            while used.get(sub, folder.id) != folder.id:  # two names made the same by safe_filename
                n += 1
                sub = f"{_tree_dir(rel)}_{n}"
        used[sub] = folder.id
        if hasattr(progress, "label"):
            progress.label = full
        sub_source = {k: v for k, v in source.items() if k != "kind"} | {
            "folder_path": full,
            "folder_id": folder.id,
        }
        stats = export_folder(
            client,
            folder,
            out_dir / sub,
            source=sub_source,
            exported_by=exported_by,
            with_sent=with_sent,
            attachments=attachments,
            now=now,
            progress=progress,
        )
        _add_stats(total, stats)
        entry = {
            "path": full,
            "dir": sub,
            "folder_id": folder.id,
            "present": True,
            "counts": {
                k: getattr(stats, k)
                for k in ("folder_total", "from_sent", "exported", "attachments")
            },
        }
        entries.append(entry)
        if on_folder:
            on_folder(entry, stats)

    on_server = {f.id for _, _, f in subtree(folders, top_path)}
    _write_tree_index(
        out_dir,
        entries,
        on_server,
        source=source,
        subfolders=subfolders,
        exported_by=exported_by,
        now=now,
    )
    return entries, total


def _write_tree_index(
    out_dir: Path,
    entries: list[dict],
    on_server: set[str],
    *,
    source: dict,
    subfolders: list[str] | None,
    exported_by: dict,
    now: datetime | None,
) -> None:
    """Write a tree export's index.json, merged with the one on disk.

    The index is read again just before writing, so runs restricted to
    different ``--subfolder``s into the same directory keep each other's
    folders.

    Parameters
    ----------
    out_dir : Path
        The export directory.
    entries : list[dict]
        The folders exported in this run.
    on_server : set[str]
        Ids of every folder in the tree now; earlier folders not among
        them get ``present: false``.
    source : dict
        The tree's ``source``, without ``subfolders`` (set here).
    subfolders : list[str] or None
        This run's ``--subfolder`` restriction.
    exported_by : dict
        Written as it is.
    now : datetime or None
        The sync time (now if None).
    """
    existing = load_index(out_dir)
    folders = {f["folder_id"]: f for f in (existing or {}).get("folders", [])}
    for f in folders.values():
        if f["folder_id"] not in on_server:
            f["present"] = False
    folders.update({e["folder_id"]: e for e in entries})
    source = {
        **source,
        "subfolders": _stored_subfolders((existing or {}).get("source"), subfolders),
    }
    present = [f for f in folders.values() if f["present"]]
    synced = _iso(now or datetime.now().astimezone())
    write_index(
        out_dir,
        {
            "format": FORMAT,
            "description": (
                f"Copy of the Exchange folder {source['folder_path']!r} and the folders under it in "
                f"{source.get('mailbox')}, made with `ewstui export --recursive`. Each folder is a separate export "
                "in the subdirectory named in `folders` (with its own index.json); the top folder's own emails are "
                f"in {TREE_TOP}/. A read-only snapshot. Refresh all with: ewstui export --update <this directory>"
            ),
            "source": source,
            "exported_by": exported_by,
            "first_synced": (existing or {}).get("first_synced") or synced,
            "last_synced": synced,
            "counts": {
                "folders": len(present),
                **{
                    k: sum(f["counts"][k] for f in present)
                    for k in ("folder_total", "from_sent", "exported", "attachments")
                },
            },
            "folders": sorted(folders.values(), key=lambda f: f["path"].casefold()),
        },
    )


def search_todo(
    client, hits: list[MessageSummary], thread: bool = False
) -> list[tuple[MessageSummary, str, str]]:
    """Turn search hits into the emails to export, optionally with their threads.

    Parameters
    ----------
    client : MailClient or DemoMailClient
        The mailbox.
    hits : list[MessageSummary]
        The hits, each with its folder as ``folder_id``.
    thread : bool
        Also include every email in each hit's conversation, in any
        folder. Each conversation is looked up once, however many hits
        are in it.

    Returns
    -------
    list[tuple[MessageSummary, str, str]]
        (summary, folder id, folder name) of each email, without duplicates.
    """
    names = {f.id: f.name for f in client.list_folders()}
    found: dict[str, MessageSummary] = {}
    looked_up = set()
    for m in hits:
        found.setdefault(m.id, m)
        if thread and m.conversation_id and m.conversation_id not in looked_up:
            looked_up.add(m.conversation_id)
            for t in client.find_conversation(m.conversation_id):
                found.setdefault(t.id, t)
    return [(m, m.folder_id, names.get(m.folder_id, "?")) for m in found.values()]


def export_search(
    client,
    out_dir: Path,
    *,
    source: dict,
    exported_by: dict,
    queries: list[str],
    folders: list[str],
    limit: int,
    thread: bool = False,
    exclude_subject: list[str] | None = None,
    attachments: bool = True,
    now=None,
    progress=None,
) -> tuple[int, Stats]:
    """Export the emails a search finds (optionally with their threads).

    The search is recorded in index.json (``source.kind: "search"``), so
    refreshing runs it again and adds new hits. Emails found by an
    earlier run but not this one stay as they were: a search export
    only grows (a search's newest-first ``limit`` alone would otherwise
    drop older hits as new mail arrives).

    Parameters
    ----------
    client : MailClient or DemoMailClient
        The mailbox.
    out_dir : Path
        The export directory (created if needed).
    source : dict
        Mailbox, account, EWS URL; the search is added here.
    exported_by : dict
        Written into index.json as it is.
    queries : list[str]
        Searched for one by one; added to those of earlier runs into `out_dir`.
    folders : list[str]
        Folder paths as ``ewstui search --folder`` takes them (``["all"]``
        for every folder, empty for the Inbox and Sent Items).
    limit : int
        The most hits per query.
    thread : bool
        Also export every email in each hit's conversation.
    exclude_subject : list[str] or None
        Drop hits whose subject contains any of these (any case).
    attachments : bool
        Whether to download file attachments.
    now : datetime or None
        The sync time (now if None).
    progress : callable or None
        Called as ``progress(done, total)`` after each email.

    Returns
    -------
    tuple[int, Stats]
        The number of hits, and what happened (``folder_total`` is the
        number of emails selected, threads included).

    Raises
    ------
    ExportError
        If `out_dir` holds another kind of export, or a folder isn't found.
    """
    from . import cli_search

    out_dir = Path(out_dir)
    source = {**source, "kind": "search"}
    before = load_index(out_dir)
    was_present = {
        r["message_id"] or f"ews:{r['ews_item_id']}": r["present"]
        for r in (before or {}).get("emails", [])
    }
    existing, records = _prepare_export(out_dir, source)
    old = (existing or {}).get("source", {})
    queries = list(dict.fromkeys([*old.get("queries", []), *queries]))
    exclude_subject = list(exclude_subject or [])
    source = {
        **source,
        "queries": queries,
        "folders": list(folders),
        "limit": limit,
        "thread": thread,
        "exclude_subject": exclude_subject,
        "attachments": attachments,
    }

    hits = cli_search.search_queries(
        client,
        queries,
        cli_search.resolve_search_folders(client, folders),
        limit=limit,
        exclude_subject=exclude_subject,
    )
    todo = search_todo(client, hits, thread=thread)
    stats = Stats(folder_total=len(todo))
    _export_items(client, todo, out_dir, records, stats, attachments, progress)
    for key, r in records.items():
        if not r["present"] and was_present.get(key):
            r["present"] = True  # found by an earlier run: kept as it was
    _write_export_index(
        out_dir,
        existing,
        records,
        stats,
        source=source,
        exported_by=exported_by,
        now=now,
        description=(
            f"Copy of the emails found by searching {source.get('mailbox')} for {queries!r}"
            f"{' and their threads' if thread else ''} (source), made with `ewstui search --export`. A read-only "
            "snapshot: changes here don't reach Exchange. Emails found once are kept. Refresh (re-runs the "
            "search, adds new hits) with: ewstui export --update <this directory>"
        ),
    )
    return len(hits), stats


def find_messages(
    client, message_ids: list[str], thread: bool = False
) -> list[tuple[MessageSummary, str, str]]:
    """Look up emails by Internet Message-ID, optionally with their whole threads.

    Parameters
    ----------
    client : MailClient or DemoMailClient
        Where to look (all mail folders).
    message_ids : list[str]
        Internet Message-IDs (``<...@host>``), as ``ewstui search`` prints them.
    thread : bool
        Also include every email in each one's conversation, in any folder.

    Returns
    -------
    list[tuple[MessageSummary, str, str]]
        (summary, folder id, folder name) of each email, without duplicates.

    Raises
    ------
    ExportError
        If any of the Message-IDs isn't found in the mailbox.
    """
    names = {f.id: f.name for f in client.list_folders()}
    found: dict[str, tuple[MessageSummary, str, str]] = {}
    missing = []
    for message_id in message_ids:
        where = client.find_message(message_id)
        if where is None:
            missing.append(message_id)
            continue
        detail = client.get_message(where.folder_id, where.message_id)
        found.setdefault(detail.id, (detail, where.folder_id, names.get(where.folder_id, "?")))
        if thread and detail.conversation_id:
            for m in client.find_conversation(detail.conversation_id):
                found.setdefault(m.id, (m, m.folder_id, names.get(m.folder_id, "?")))
    if missing:
        raise ExportError(f"not found in the mailbox: {', '.join(missing)}")
    return list(found.values())


def export_messages(
    client,
    message_ids: list[str],
    out_dir: Path,
    *,
    source: dict,
    exported_by: dict,
    thread: bool = False,
    attachments: bool = True,
    now=None,
    progress=None,
) -> Stats:
    """Export selected emails (optionally with their threads) into `out_dir`.

    Re-running into the same directory adds the new Message-IDs to the
    ones exported before and refreshes them all, so one directory can
    collect the emails about one topic from any folder.

    Parameters
    ----------
    client : MailClient or DemoMailClient
        Where the emails are fetched from.
    message_ids : list[str]
        Internet Message-IDs of the emails to export.
    out_dir : Path
        The export directory (created if needed).
    source : dict
        Written into index.json (``kind: "messages"``); its
        ``message_ids`` become those of earlier runs plus `message_ids`.
    exported_by : dict
        Written into index.json as it is.
    thread : bool
        Also export every email in each one's conversation.
    attachments : bool
        Whether to download file attachments.
    now : datetime or None
        The sync time (now if None).
    progress : callable or None
        Called as ``progress(done, total)`` after each email.

    Returns
    -------
    Stats
        What happened (``folder_total`` is the number of emails selected).

    Raises
    ------
    ExportError
        If the directory holds another kind of export, or a Message-ID isn't found.
    """
    out_dir = Path(out_dir)
    source = {**source, "kind": "messages"}
    existing, records = _prepare_export(out_dir, source)
    old = (existing or {}).get("source", {})
    all_ids = list(dict.fromkeys([*old.get("message_ids", []), *message_ids]))
    thread = thread or bool(old.get("thread"))
    source = {**source, "message_ids": all_ids, "thread": thread}

    stats = Stats()
    todo = find_messages(client, all_ids, thread=thread)
    stats.folder_total = len(todo)
    _export_items(client, todo, out_dir, records, stats, attachments, progress)
    _write_export_index(
        out_dir,
        existing,
        records,
        stats,
        source=source,
        exported_by=exported_by,
        now=now,
        description=(
            f"Copy of selected emails{' and their threads' if thread else ''} in {source.get('mailbox')} "
            "(source.message_ids), made with `ewstui export --message`. A read-only snapshot: changes here don't "
            "reach Exchange. Emails no longer found are kept with present: false. Refresh with: "
            "ewstui export --update <this directory>; add emails with: ewstui export --message <id> --out <this directory>"
        ),
    )
    return stats
