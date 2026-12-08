"""
`ewstui move`: move emails, by Internet Message-ID as `ewstui search`
prints them, from whatever folder they are in to a folder given by path
(created first with --create).

Works on the MailClient interface only (list_folders, find_message,
get_message, find_conversation, move_message, create_folder,
sent_folder_id, drafts_folder_id), so the demo backend stands in for tests.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import export, mail_folders
from .cli_search import _format_date
from .ews_client import FolderSummary, MessageSummary


class MoveError(Exception):
    """Emails that can't be moved, or a destination that can't be used."""


@dataclass
class EmailToMove:
    """One email to move, and where it is now."""

    message: MessageSummary
    folder_id: str
    folder_path: str


@dataclass
class MoveResult:
    """What ``move_emails`` did (or, for a dry run, would do).

    Attributes
    ----------
    dest_path : str
        The destination folder's path.
    plan : mail_folders.FolderPlan or None
        With ``create``: the folders created (or to be created) for it.
    moved : list[EmailToMove]
        The emails moved, each with the folder it was in.
    already_there : list[EmailToMove]
        The emails that were in the destination folder already.
    """

    dest_path: str
    plan: mail_folders.FolderPlan | None = None
    moved: list[EmailToMove] = field(default_factory=list)
    already_there: list[EmailToMove] = field(default_factory=list)


def find_emails_to_move(
    client, message_ids: list[str], thread: bool = False, include_sent: bool = False
) -> list[EmailToMove]:
    """Look up the emails to move (with ``export --message``'s lookup).

    Parameters
    ----------
    client : MailClient or DemoMailClient
        The mailbox.
    message_ids : list[str]
        Internet Message-IDs (``<...@host>``).
    thread : bool
        Also move the rest of each email's conversation, from any mail
        folder but Drafts (and Sent Items, unless `include_sent`).
    include_sent : bool
        With `thread`: also your own emails of the conversation in Sent Items.

    Returns
    -------
    list[EmailToMove]
        The emails, without duplicates.

    Raises
    ------
    MoveError
        If any of the Message-IDs isn't in the mailbox (nothing is moved).
    """
    skip = {client.drafts_folder_id()}
    if not include_sent:
        skip.add(client.sent_folder_id())
    try:
        found = export.find_messages(
            client, message_ids, thread=thread, skip_thread_folder_ids=frozenset(skip)
        )
    except export.ExportError as e:
        raise MoveError(str(e)) from e
    paths = {f.id: p for p, f in export.folder_paths(client.list_folders()).items()}
    return [
        EmailToMove(message=m, folder_id=folder_id, folder_path=paths.get(folder_id, name))
        for m, folder_id, name in found
    ]


def resolve_destination(
    client, path: str, create: bool = False, dry_run: bool = False
) -> tuple[str, FolderSummary | None, mail_folders.FolderPlan | None]:
    """Find (or, with `create`, create) the folder to move emails to.

    Parameters
    ----------
    client : MailClient or DemoMailClient
        The mailbox.
    path : str
        The folder's path (any case).
    create : bool
        Create the folder (and any missing parents) if it isn't there.
    dry_run : bool
        With `create`: don't create anything, only plan it.

    Returns
    -------
    tuple[str, FolderSummary or None, mail_folders.FolderPlan or None]
        The folder's path as the mailbox spells it, the folder (None if it
        is still to be created, in a dry run) and, with `create`, the plan.

    Raises
    ------
    MoveError
        If there's no such folder (without `create`), or it can't be created.
    """
    if not create:
        try:
            dest_path, dest = export.find_folder(client.list_folders(), path)
        except export.ExportError as e:
            raise MoveError(f"{e}\n(add --create to create {path!r})") from e
        return dest_path, dest, None
    try:
        plan = mail_folders.create_folder_path(client, path, dry_run=dry_run)
    except mail_folders.FolderError as e:
        raise MoveError(str(e)) from e
    return plan.path, mail_folders.find_created_folder(plan), plan


def move_emails(
    client,
    message_ids: list[str],
    to: str,
    thread: bool = False,
    include_sent: bool = False,
    create: bool = False,
    dry_run: bool = False,
) -> MoveResult:
    """Move emails to a folder, from whatever folder each is in.

    The emails are looked up before anything is created or moved, so an
    unknown Message-ID changes nothing.

    Parameters
    ----------
    client : MailClient or DemoMailClient
        The mailbox.
    message_ids : list[str]
        Internet Message-IDs (``<...@host>``), as ``ewstui search`` prints them.
    to : str
        The destination folder's path (any case).
    thread : bool
        Also move the rest of each email's conversation (see
        ``find_emails_to_move``).
    include_sent : bool
        With `thread`: also your own emails in Sent Items.
    create : bool
        Create the destination folder first, if it isn't there.
    dry_run : bool
        Change nothing; return what would be done.

    Returns
    -------
    MoveResult
        The emails moved and those already in the folder.

    Raises
    ------
    MoveError
        If an email isn't found, or the destination isn't there (and
        isn't to be created) or can't be created.
    """
    if not create:  # an unknown folder is reported before the lookups
        resolve_destination(client, to)
    emails = find_emails_to_move(client, message_ids, thread=thread, include_sent=include_sent)
    dest_path, dest, plan = resolve_destination(client, to, create=create, dry_run=dry_run)
    result = MoveResult(dest_path=dest_path, plan=plan)
    for email in emails:
        if dest is not None and email.folder_id == dest.id:
            result.already_there.append(email)
            continue
        if not dry_run:
            client.move_message(email.folder_id, email.message.id, dest.id)
        result.moved.append(email)
    return result


def format_move_lines(result: MoveResult, dry_run: bool = False) -> list[str]:
    """Format what ``move_emails`` did for the terminal.

    Parameters
    ----------
    result : MoveResult
        From ``move_emails``.
    dry_run : bool
        Word it as what would be done.

    Returns
    -------
    list[str]
        The lines, without newlines: any folders created, each email
        moved (date, sender, subject, and the folder it was in), and a
        summary.
    """
    lines = []
    if result.plan is not None:
        lines += format_plan_lines(result.plan, dry_run=dry_run)
    verb = "Would move" if dry_run else "Moved"
    for email in result.moved:
        m = email.message
        lines.append(
            f"{verb}: {_format_date(m.received)}  {m.sender:<32.32}  {m.subject}"
            f"  (from {email.folder_path})"
        )
    for email in result.already_there:
        m = email.message
        lines.append(f"Already there: {_format_date(m.received)}  {m.sender:<32.32}  {m.subject}")
    n = len(result.moved)
    lines.append(
        f"{'Would move' if dry_run else 'Moved'} {n} email{'' if n == 1 else 's'} "
        f"to {result.dest_path}"
        + (f" ({len(result.already_there)} already there)" if result.already_there else "")
        + (" (dry run: nothing changed)" if dry_run else "")
    )
    return lines


def format_plan_lines(plan: mail_folders.FolderPlan, dry_run: bool = False) -> list[str]:
    """Format what creating a folder path did, for the terminal.

    Parameters
    ----------
    plan : mail_folders.FolderPlan
        From ``mail_folders.create_folder_path``.
    dry_run : bool
        Word it as what would be created.

    Returns
    -------
    list[str]
        One line per folder created (or to be created), or one saying the
        folder exists already.
    """
    if plan.exists:
        return [f"Folder exists already: {plan.path}"]
    verb = "Would create folder" if dry_run else "Created folder"
    return [f"{verb}: {path}" for path in plan.list_new_paths()]
