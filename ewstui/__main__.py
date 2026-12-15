from __future__ import annotations

import logging
import sys
import traceback
from pathlib import Path

from .app import EwstuiApp
from .config import Config, config_from_args
from .log_file import ensure_log_dir


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["export"]:
        return _export(argv[1:])
    if argv[:1] == ["search"]:
        return _search(argv[1:])
    if argv[:1] == ["folders"]:
        return _folders(argv[1:])
    if argv[:1] == ["calendar"]:
        return _calendar(argv[1:])
    if argv[:1] == ["draft"]:
        return _draft(argv[1:])
    if argv[:1] == ["contacts"]:
        return _contacts(argv[1:])
    cfg = config_from_args(argv)
    _setup_logging(cfg)
    _sync_contacts_at_startup(cfg)

    if cfg.demo:
        from .demo_backend import DEMO_ROOMS, DemoCalendarClient, DemoMailClient

        calendar_client = DemoCalendarClient()
        mail_client = DemoMailClient(
            page_size=cfg.page_size, calendar=calendar_client, with_invites=True
        )
        cfg.rooms = cfg.rooms or list(DEMO_ROOMS)  # so "find a room" (f) has something to show
    else:
        from .ews_client import CalendarClient, MailClient

        if cfg.forget_password:
            return _forget_password(cfg)
        account = _connect(cfg)
        if account is None:
            return 1
        _offer_to_save_password(cfg, account)
        mail_client = MailClient(account, page_size=cfg.page_size)
        calendar_client = CalendarClient(account)

    # Only now, after a working connection, so typos never get persisted.
    _save_account_updates(cfg)
    app = EwstuiApp(mail_client, calendar_client, cfg)
    app.run()
    return 0


def _setup_logging(cfg: Config) -> None:
    """Send logging to ``cfg.log_file``, creating its directory if needed.

    exchangelib is chatty at INFO; keep it quiet unless the user wants
    verbose diagnostics. Logging goes to a file, never stdout/stderr,
    since Textual owns the terminal once the app starts.

    Parameters
    ----------
    cfg : Config
        From ``config_from_args``; its ``log_file`` and ``debug`` are used.

    Raises
    ------
    OSError
        If the log directory can't be created.
    """
    ensure_log_dir(cfg.log_file)
    logging.basicConfig(
        filename=cfg.log_file,
        level=logging.DEBUG if cfg.debug else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    from . import __version__

    logging.getLogger("ewstui").info("ewstui %s", __version__)


def _connect(cfg):
    """Log in and check the connection (probe, then one Inbox fetch).
    The exchangelib Account, or None after printing why it failed."""
    from . import auth

    if cfg.debug:
        print(f"Debug logging to {cfg.log_file.resolve()}", file=sys.stderr)
    offered = None  # auth schemes the server advertises, once probed
    try:
        if cfg.ews_url:
            offered = auth.probe_endpoint(
                cfg.ews_url, verify_ssl=cfg.verify_ssl, auth_type=auth.password_auth_type(cfg)
            )
        account = auth.get_account(cfg)
        auth.verify_account(account, offered=offered)
    except Exception as e:  # noqa: BLE001 - report anything, never start a blank TUI
        reason = str(e) if isinstance(e, auth.AuthError) else auth.explain_error(e)
        print(f"\nConnection failed: {reason}", file=sys.stderr)
        if cfg.debug:
            traceback.print_exc()
        else:
            print(
                f"Re-run with --debug for a traceback and full EWS traffic in the log ({cfg.log_file}).",
                file=sys.stderr,
            )
        _handle_rejected_stored_password(cfg, e, offered)
        return None
    return account


def _split_positionals(p, argv: list[str]) -> tuple:
    """Parse a subcommand's own options and separate its positional
    arguments from ewstui's connection options.

    The positionals are what's left once ewstui's own options (and their
    values) are taken out: only that parser knows which options take a value.

    Parameters
    ----------
    p : argparse.ArgumentParser
        The subcommand's parser (its own options only).
    argv : list[str]
        The arguments after the subcommand name.

    Returns
    -------
    tuple[argparse.Namespace, list[str], list[str]]
        The subcommand's options, its positional arguments, and the
        remaining (connection) arguments for ``config_from_args``.
    """
    from .config import build_arg_parser

    ns, rest = p.parse_known_args(argv)
    _, leftover = build_arg_parser().parse_known_args(rest)
    unknown = [arg for arg in leftover if arg.startswith("-") and arg != "-"]  # "-" is stdin
    if unknown:
        p.error(f"unrecognized arguments: {' '.join(unknown)}")
    for arg in leftover:
        rest.remove(arg)
    return ns, leftover, rest


def _open_mail_client(cfg) -> tuple | None:
    """Connect for a non-interactive subcommand (`export`, `search`).

    Parameters
    ----------
    cfg : Config
        From ``config_from_args``; ``--demo`` gives the demo mailbox.

    Returns
    -------
    tuple[MailClient or DemoMailClient, str] or None
        The client and the mailbox address, or None if the connection
        failed (the reason has been printed).
    """
    _setup_logging(cfg)
    if cfg.demo:
        from .demo_backend import DemoMailClient

        return DemoMailClient(), DemoMailClient.my_address
    from .ews_client import MailClient

    account = _connect(cfg)
    if account is None:
        return None
    return MailClient(account), cfg.email


def _export(argv: list[str]) -> int:
    """`ewstui export FOLDER --out DIR`, `ewstui export --message ID --out DIR`
    or `ewstui export --update DIR`: copy a mail folder, or selected emails,
    to files (see export.py). Any other options are the usual
    connection/account ones."""
    import argparse

    from . import __version__, export

    p = argparse.ArgumentParser(
        prog="ewstui export",
        usage="ewstui export FOLDER --out DIR [options]\n"
        "       ewstui export FOLDER --recursive [--subfolder NAME ...] --out DIR [options]\n"
        "       ewstui export --message ID [--message ID ...] [--thread] --out DIR [options]\n"
        "       ewstui export --update DIR [options]",
        description="Copy a mail folder (or a folder and those under it), or selected emails, to text files + "
        'index.json (re-runs add what\'s new). FOLDER is its path, e.g. "Projects/0 - Proposals/SBEP" (any '
        "case; `ewstui folders` lists them). Message-IDs are as `ewstui search` prints them. Connection "
        "options (--account, --email, --auth, ...) are as for ewstui itself.",
    )
    p.add_argument("--out", type=Path, help="Directory to export into (created if needed)")
    p.add_argument(
        "--update",
        type=Path,
        metavar="DIR",
        help="Refresh an earlier export: folder/emails, account and options are read from DIR/index.json",
    )
    p.add_argument(
        "--message",
        action="append",
        default=[],
        metavar="ID",
        help="Export this email (its Internet Message-ID, <...@host>) from whichever folder it is in; "
        "repeat for more. Re-running into the same --out adds to it",
    )
    p.add_argument(
        "--thread",
        action="store_true",
        help="With --message: also export the rest of each email's "
        "conversation, from any folder (incl. your replies in Sent Items)",
    )
    p.add_argument(
        "--with-sent",
        action="store_true",
        help="With FOLDER: also export your replies from Sent Items to the folder's conversations",
    )
    p.add_argument(
        "--recursive",
        action="store_true",
        help="With FOLDER: also export every folder under it, each into its own subdirectory of DIR "
        f"(the folder's own emails into {export.TREE_TOP}/)",
    )
    p.add_argument(
        "--subfolder",
        action="append",
        default=[],
        metavar="NAME",
        help="With --recursive: only this subfolder (path relative to FOLDER) and those under it; "
        "repeat for more",
    )
    p.add_argument("--no-attachments", action="store_true", help="Don't download attachments")
    ns, positionals, rest = _split_positionals(p, argv)
    if len(positionals) > 1:
        p.error(f"unrecognized arguments: {' '.join(positionals[1:])}")
    ns.folder = positionals[0] if positionals else None
    if ns.thread and not ns.message and not ns.update:
        p.error("--thread goes with --message")
    if ns.message and ns.folder:
        p.error("give either a FOLDER or --message, not both")
    if ns.recursive and not ns.folder:
        p.error("--recursive goes with FOLDER")
    if ns.subfolder and not ns.recursive and not ns.update:
        p.error("--subfolder goes with --recursive")

    try:
        if ns.update:
            index = export.load_index(ns.update)
            if index is None:
                p.error(f"no {export.INDEX} in {ns.update}: nothing to update")
            source = saved = index["source"]
            out_dir = ns.update
            kind = source.get("kind", "folder")
            if ns.message and kind != "messages":
                p.error("--message adds to an export of selected emails, not this one")
            folder_path = source.get("folder_path")
            message_ids = [*source.get("message_ids", []), *ns.message]
            thread = ns.thread or source.get("thread", False)
            with_sent = ns.with_sent or source.get("with_sent", False)
            attachments = source.get("attachments", True) and not ns.no_attachments
            subfolders = ns.subfolder or source.get("subfolders")
            if ns.subfolder and kind != "tree":
                p.error("--subfolder goes with a --recursive export")
            if source.get("account") and "--account" not in rest:
                rest = ["--account", source["account"], *rest]
        else:
            saved = {}
            if not (ns.folder or ns.message) or not ns.out:
                p.error("give a FOLDER or --message ID, and --out DIR (or --update DIR)")
            out_dir, folder_path, message_ids = ns.out, ns.folder, ns.message
            kind = "messages" if ns.message else "tree" if ns.recursive else "folder"
            thread, with_sent, attachments = ns.thread, ns.with_sent, not ns.no_attachments
            subfolders = ns.subfolder or None
    except export.ExportError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    cfg = config_from_args(rest)
    opened = _open_mail_client(cfg)
    if opened is None:
        return 1
    client, mailbox = opened

    progress = export.ProgressPrinter()
    exported_by = {
        "tool": "ewstui",
        "version": __version__,
        "git_commit": export.git_commit(),
        "command": ["ewstui", "export", *argv],
    }
    if kind == "search":  # made by `ewstui search --export`: run the search again
        source = {"mailbox": mailbox, "account": cfg.account, "ews_url": cfg.ews_url}
        return _run_search_export(
            client,
            out_dir,
            source,
            exported_by,
            queries=saved["queries"],
            folders=saved.get("folders", []),
            limit=saved.get("limit", 25),
            thread=thread,
            exclude_subject=saved.get("exclude_subject", []),
            attachments=attachments,
        )
    try:
        if kind == "messages":
            source = {
                "mailbox": mailbox,
                "account": cfg.account,
                "ews_url": cfg.ews_url,
                "kind": "messages",
                "attachments": attachments,
            }
            stats = export.export_messages(
                client,
                message_ids,
                out_dir,
                source=source,
                exported_by=exported_by,
                thread=thread,
                attachments=attachments,
                progress=progress,
            )
            what = f"{stats.folder_total} emails" + (" (with their threads)" if thread else "")
        elif kind == "tree":
            source = {"mailbox": mailbox, "account": cfg.account, "ews_url": cfg.ews_url}

            def on_folder(entry: dict, stats) -> None:
                sent = f"(+{stats.from_sent} sent)" if with_sent else ""
                print(
                    f"{stats.folder_total:5d} {sent:<11} {entry['path']}"
                    if with_sent
                    else f"{stats.folder_total:5d}  {entry['path']}",
                    flush=True,
                )

            entries, stats = export.export_tree(
                client,
                folder_path,
                out_dir,
                source=source,
                exported_by=exported_by,
                with_sent=with_sent,
                attachments=attachments,
                subfolders=subfolders,
                progress=progress,
                on_folder=on_folder,
            )
            top = export.load_index(out_dir)["source"]["folder_path"]
            what = f"{top}: {len(entries)} folders, {stats.folder_total} emails" + (
                f" + {stats.from_sent} of your replies" if with_sent else ""
            )
        else:
            folders = client.list_folders()
            path, folder = export.find_folder(folders, folder_path)
            if not ns.update and not folder.total_count:
                n_sub, n_emails = export.describe_subfolders(folders, path)
                if n_sub:
                    print(
                        f"error: {path!r} holds no emails itself, but {n_sub} of its subfolders hold {n_emails}. "
                        f"Add --recursive to export each into its own subdirectory of {out_dir} "
                        f"(list them with: ewstui folders --filter {path!r})",
                        file=sys.stderr,
                    )
                    return 1
            source = {
                "mailbox": mailbox,
                "account": cfg.account,
                "ews_url": cfg.ews_url,
                "folder_path": path,
                "folder_id": folder.id,
                "with_sent": with_sent,
                "attachments": attachments,
            }
            progress.label = path
            stats = export.export_folder(
                client,
                folder,
                out_dir,
                source=source,
                exported_by=exported_by,
                with_sent=with_sent,
                attachments=attachments,
                progress=progress,
            )
            what = f"{path}: {stats.folder_total} emails in the folder" + (
                f" + {stats.from_sent} of your replies" if with_sent else ""
            )
    except export.ExportError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    _print_export_summary(what, out_dir, stats)
    return 0


def _folders(argv: list[str]) -> int:
    """`ewstui folders [--filter TEXT] [--json]`: every mail folder's path
    with its total and unread counts, spelled as `ewstui export FOLDER`
    takes it. Any other options are the usual connection/account ones.

    Parameters
    ----------
    argv : list[str]
        The arguments after ``folders``.

    Returns
    -------
    int
        Exit code: 0, or 1 if the connection failed.
    """
    import argparse
    import json

    from . import export

    p = argparse.ArgumentParser(
        prog="ewstui folders",
        usage="ewstui folders [--filter TEXT] [--hidden] [--json] [options]",
        description="List the mail folders: total and unread emails, then the folder's path as `ewstui export "
        "FOLDER` and `ewstui search --folder` take it. Counts are of the folder itself, not its subfolders. "
        "Connection options (--account, --email, --auth, ...) are as for ewstui itself.",
    )
    p.add_argument(
        "--filter", metavar="TEXT", help="Only folders whose path contains TEXT (any case)"
    )
    p.add_argument(
        "--hidden",
        action="store_true",
        help="Also list the folders hidden by default (Sync Issues, Conversation History, ...)",
    )
    p.add_argument("--json", action="store_true", help="Print the folders as a JSON list")
    ns, positionals, rest = _split_positionals(p, argv)
    if positionals:
        p.error(f"unrecognized arguments: {' '.join(positionals)}")

    opened = _open_mail_client(config_from_args(rest))
    if opened is None:
        return 1
    client, _ = opened
    records = export.folder_records(client.list_folders(), include_hidden=ns.hidden, text=ns.filter)
    if ns.json:
        print(json.dumps(records, indent=2, ensure_ascii=False))
    elif records:
        print(f"{'total':>6} {'unread':>6}  path")
        for r in records:
            print(f"{r['total']:6d} {r['unread']:6d}  {r['path']}")
    else:
        print("No folders." if not ns.filter else f"No folder path contains {ns.filter!r}.")
    return 0


def _search(argv: list[str]) -> int:
    """`ewstui search QUERY [--folder PATH ...]`: Exchange's text search,
    printed with each hit's Message-ID for `ewstui export --message` (see
    cli_search.py). Any other options are the usual connection/account ones.

    Parameters
    ----------
    argv : list[str]
        The arguments after ``search``.

    Returns
    -------
    int
        Exit code: 0 (also with no hits), 1 on connection or folder errors.
    """
    import argparse
    import json

    from . import __version__, cli_search, export

    p = argparse.ArgumentParser(
        prog="ewstui search",
        usage="ewstui search QUERY [--query QUERY ...] [--folder PATH ...] [--limit N] [--exclude-subject WORD ...] "
        "[--json] [options]\n"
        "       ewstui search QUERY [...] --export DIR [--thread] [--no-attachments] [options]",
        description="Search the mailbox with Exchange's own search (words in the subject, body and people; a "
        "word also matches the start of a longer one), in the Inbox and Sent Items unless --folder says "
        "otherwise. Prints each hit's Message-ID, for `ewstui export --message`, or exports the hits with "
        "--export. Connection options (--account, --email, --auth, ...) are as for ewstui itself.",
    )
    p.add_argument(
        "--query",
        action="append",
        default=[],
        metavar="QUERY",
        help="Also search for this, on its own (e.g. a person's address besides their name); repeat for "
        "more. An email matching any query is a hit",
    )
    p.add_argument(
        "--folder",
        action="append",
        default=[],
        metavar="PATH",
        help="Search this folder (path, any case; repeat for more) instead of Inbox + Sent Items; "
        f'"{cli_search.ALL_FOLDERS}" searches every mail folder',
    )
    p.add_argument(
        "--limit",
        type=int,
        default=25,
        help="At most this many hits per query, newest first (default 25)",
    )
    p.add_argument(
        "--exclude-subject",
        action="append",
        default=[],
        metavar="WORD",
        help="Drop hits whose subject contains WORD (any case); repeat for more",
    )
    p.add_argument("--json", action="store_true", help="Print the hits as a JSON list")
    p.add_argument(
        "--export",
        type=Path,
        metavar="DIR",
        help="Export the hits into DIR (as `ewstui export` does; re-runs add new hits, and "
        "`ewstui export --update DIR` repeats the search)",
    )
    p.add_argument(
        "--thread",
        action="store_true",
        help="With --export: also export the rest of each hit's conversation, from any folder",
    )
    p.add_argument(
        "--no-attachments", action="store_true", help="With --export: don't download attachments"
    )
    ns, positionals, rest = _split_positionals(p, argv)
    queries = [q for q in [" ".join(positionals).strip(), *(q.strip() for q in ns.query)] if q]
    if not queries:
        p.error("give a QUERY")
    if (ns.thread or ns.no_attachments) and not ns.export:
        p.error("--thread and --no-attachments go with --export")
    if ns.json and ns.export:
        p.error("give either --json or --export, not both")

    cfg = config_from_args(rest)
    opened = _open_mail_client(cfg)
    if opened is None:
        return 1
    client, mailbox = opened
    if ns.export:
        exported_by = {
            "tool": "ewstui",
            "version": __version__,
            "git_commit": export.git_commit(),
            "command": ["ewstui", "search", *argv],
        }
        source = {"mailbox": mailbox, "account": cfg.account, "ews_url": cfg.ews_url}
        return _run_search_export(
            client,
            ns.export,
            source,
            exported_by,
            queries=queries,
            folders=ns.folder,
            limit=ns.limit,
            thread=ns.thread,
            exclude_subject=ns.exclude_subject,
            attachments=not ns.no_attachments,
        )
    try:
        folders = cli_search.resolve_search_folders(client, ns.folder)
    except export.ExportError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    hits = cli_search.search_queries(
        client, queries, folders, limit=ns.limit, exclude_subject=ns.exclude_subject
    )
    names = {f.id: f.name for f in folders}
    if ns.json:
        print(
            json.dumps(
                [cli_search.build_hit_record(m, names) for m in hits], indent=2, ensure_ascii=False
            )
        )
    else:
        print("\n".join(cli_search.format_hit_lines(hits, names)) if hits else "No matches.")
        print(f"\n{len(hits)} hits in {', '.join(f.name for f in folders)}", file=sys.stderr)
    return 0


def _run_search_export(client, out_dir: Path, source: dict, exported_by: dict, **search) -> int:
    """Export what a search finds and print the outcome (`search --export`,
    and `export --update` of such an export).

    Parameters
    ----------
    client : MailClient or DemoMailClient
        The mailbox.
    out_dir : Path
        The export directory.
    source : dict
        Mailbox, account and EWS URL.
    exported_by : dict
        Written into index.json as it is.
    **search
        queries, folders, limit, thread, exclude_subject, attachments, as
        ``export.export_search`` takes them.

    Returns
    -------
    int
        Exit code: 0, or 1 on folder errors or another export in `out_dir`.
    """
    from . import export

    try:
        n_hits, stats = export.export_search(
            client,
            out_dir,
            source=source,
            exported_by=exported_by,
            progress=export.ProgressPrinter(),
            **search,
        )
    except export.ExportError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    _print_export_summary(
        f"{n_hits} hits, {stats.folder_total} emails"
        + (" with their threads" if search.get("thread") else ""),
        out_dir,
        stats,
    )
    return 0


def _print_export_summary(what: str, out_dir: Path, stats) -> None:
    """Print what an export did (`what -> DIR`, then the counts).

    Parameters
    ----------
    what : str
        What was exported, e.g. ``Inbox: 4 emails in the folder``.
    out_dir : Path
        The export directory.
    stats : export.Stats
        The run's counts.
    """
    print(
        f"{what} -> {out_dir}\n"
        f"  {stats.new} new, {stats.updated} updated, {stats.unchanged} unchanged; "
        f"{stats.attachments} attachments"
        + (f", {stats.skipped_embedded} embedded items skipped" if stats.skipped_embedded else "")
    )


def _calendar(argv: list[str]) -> int:
    """`ewstui calendar --from DATE [--to DATE] [--json]`: list your calendar
    events over a date range (see cli_calendar.py). Any other options are
    the usual connection/account ones.

    Parameters
    ----------
    argv : list[str]
        The arguments after ``calendar``.

    Returns
    -------
    int
        Exit code: 0, or 1 if the connection failed.
    """
    import argparse
    import json
    from datetime import date, timedelta

    from . import cli_calendar

    if argv[:1] == ["add"]:
        return _calendar_add(argv[1:])
    if argv[:1] == ["invite"]:
        return _calendar_invite(argv[1:])
    p = argparse.ArgumentParser(
        prog="ewstui calendar",
        usage="ewstui calendar --from YYYY-MM-DD [--to YYYY-MM-DD] [--json] [options]\n"
        "       ewstui calendar add --subject TEXT --start DATE[THH:MM] [--end ...] [...] [options]\n"
        "       ewstui calendar invite --subject TEXT --start DATE[THH:MM] [--attendee ...] [...] [options]",
        description="List your calendar events over a date range (both days included), oldest first. "
        "`ewstui calendar add` creates an event (see `ewstui calendar add -h`); `ewstui calendar invite` "
        "adds people and rooms to one (see `ewstui calendar invite -h`). "
        "Connection options (--account, --email, --auth, ...) are as for ewstui itself.",
    )
    p.add_argument(
        "--from",
        dest="start",
        type=date.fromisoformat,
        required=True,
        metavar="YYYY-MM-DD",
        help="First day to list",
    )
    p.add_argument(
        "--to",
        dest="end",
        type=date.fromisoformat,
        default=date.today(),
        metavar="YYYY-MM-DD",
        help="Last day to list (default today)",
    )
    p.add_argument("--json", action="store_true", help="Print the events as a JSON list")
    ns, positionals, rest = _split_positionals(p, argv)
    if positionals:
        p.error(f"unrecognized arguments: {' '.join(positionals)}")
    if ns.end < ns.start:
        p.error("--to is before --from")

    cfg = config_from_args(rest)
    _setup_logging(cfg)
    if cfg.demo:
        from .demo_backend import DemoCalendarClient

        client = DemoCalendarClient()
    else:
        from .ews_client import CalendarClient

        account = _connect(cfg)
        if account is None:
            return 1
        client = CalendarClient(account)
    events = cli_calendar.fetch_events(client, ns.start, ns.end + timedelta(days=1))
    if ns.json:
        print(
            json.dumps(
                [cli_calendar.build_event_record(e) for e in events], indent=2, ensure_ascii=False
            )
        )
    else:
        print("\n".join(cli_calendar.format_event_lines(events)) if events else "No events.")
        print(f"\n{len(events)} events from {ns.start} to {ns.end}", file=sys.stderr)
    return 0


def _calendar_add(argv: list[str]) -> int:
    """`ewstui calendar add --subject TEXT --start WHEN [...]`: create an
    event in your calendar (see cli_calendar_add.py). Any other options are
    the usual connection/account ones.

    Parameters
    ----------
    argv : list[str]
        The arguments after ``calendar add``.

    Returns
    -------
    int
        Exit code: 0 (also when ``--skip-if-exists`` skipped it), 1 if the
        options, the connection or Exchange failed.
    """
    import argparse
    import json

    from . import cli_calendar_add as add

    p = argparse.ArgumentParser(
        prog="ewstui calendar add",
        allow_abbrev=False,  # so e.g. --e can't silently mean --end
        usage="ewstui calendar add --subject TEXT --start WHEN [--end WHEN] [--all-day] [--timezone TZ] "
        "[--location TEXT] [--body TEXT | --body-file FILE.md] [--attendee EMAIL ...] [--send-invites] "
        "[--sensitivity ...] [--show-as ...] [--reminder-minutes N] [--category TEXT ...] "
        "[--repeat daily|weekly [--interval N] (--until DATE | --count N) [--skip DATE ...]] "
        "[--skip-if-exists] [--dry-run] [--json] [options]",
        description="Create an event in your calendar. WHEN is an ISO 8601 date (YYYY-MM-DD: an all-day "
        "event) or date-time (YYYY-MM-DDTHH:MM, in --timezone unless it has an offset). For an all-day event "
        "--end is its last day (included); for a timed one the end time. Nothing is sent to anyone unless "
        "--send-invites is given. With --repeat it is a series starting with that event (weekly: on its "
        "weekday). Connection options (--account, --email, --auth, ...) are as for ewstui itself.",
        epilog="examples:\n"
        '  ewstui calendar add --subject "Dialogue meeting" --start 2027-04-08 --end 2027-04-14 '
        "--location DMI --sensitivity private --show-as tentative --account dmi\n"
        '  ewstui calendar add --subject "Review" --start 2027-01-12T13:00 --end 2027-01-12T14:30 '
        "--attendee jane@corp.example --send-invites\n"
        '  ewstui calendar add --subject "Flight" --start 2027-03-01T07:15 --timezone Europe/Madrid '
        "--body-file trip.md --dry-run\n"
        '  ewstui calendar add --subject "Team meeting" --start 2027-01-04T09:00 --end 2027-01-04T10:00 '
        "--repeat weekly --until 2027-12-20 --skip 2027-03-29 --skip 2027-12-27 --dry-run",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--subject", required=True, metavar="TEXT", help="The event's title")
    p.add_argument("--start", required=True, metavar="WHEN", help="First day, or start time")
    p.add_argument(
        "--end",
        metavar="WHEN",
        help="Last day (included) of an all-day event, or end time "
        "(default: one day / an hour after the start)",
    )
    p.add_argument(
        "--all-day", action="store_true", help="An all-day event (implied by date-only --start)"
    )
    p.add_argument(
        "--timezone",
        metavar="TZ",
        help="IANA timezone of the times, e.g. Europe/Copenhagen (default: this computer's)",
    )
    p.add_argument("--location", default="", metavar="TEXT", help="Where")
    body = p.add_mutually_exclusive_group()
    body.add_argument("--body", metavar="TEXT", help="The event's notes (Markdown)")
    body.add_argument(
        "--body-file", metavar="FILE.md", help="Read the notes (Markdown) from a file ('-': stdin)"
    )
    p.add_argument(
        "--attendee",
        action="append",
        default=[],
        metavar="EMAIL",
        help="Add this person to the event (repeat for more); invited only with --send-invites",
    )
    p.add_argument(
        "--send-invites",
        action="store_true",
        help="Send the attendees invitations (otherwise the meeting is only saved)",
    )
    p.add_argument(
        "--sensitivity",
        choices=list(add.SENSITIVITIES),
        default="normal",
        help="Default normal",
    )
    p.add_argument(
        "--show-as",
        choices=list(add.SHOW_AS),
        default="busy",
        help="Free/busy status (default busy)",
    )
    p.add_argument(
        "--reminder-minutes",
        type=int,
        metavar="N",
        help="Remind N minutes before (default: no reminder)",
    )
    p.add_argument(
        "--category",
        action="append",
        default=[],
        metavar="TEXT",
        help="Outlook category (repeat for more)",
    )
    p.add_argument(
        "--repeat",
        choices=list(add.REPEATS),
        help="Make it a series: every day, or every week on the --start's weekday",
    )
    p.add_argument(
        "--interval",
        type=int,
        default=1,
        metavar="N",
        help="With --repeat: every N days / weeks (default 1)",
    )
    ends = p.add_mutually_exclusive_group()
    ends.add_argument(
        "--until", metavar="DATE", help="With --repeat: the last day the series may fall on"
    )
    ends.add_argument(
        "--count", type=int, metavar="N", help="With --repeat: the number of occurrences"
    )
    p.add_argument(
        "--skip",
        action="append",
        default=[],
        metavar="DATE",
        help="With --repeat: leave out the occurrence on this day, e.g. a holiday (repeat for "
        "more; not with --send-invites)",
    )
    p.add_argument(
        "--skip-if-exists",
        action="store_true",
        help="Don't create it if an event with the same subject and start is already there "
        "(by default that only gives a warning)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the event that would be created, without connecting",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Print the event as `calendar --json` lists events, plus its item id",
    )
    ns, positionals, rest = _split_positionals(p, argv)
    if positionals:
        p.error(f"unrecognized arguments: {' '.join(positionals)}")

    try:
        text = ns.body or ""
        if ns.body_file is not None:
            text = (
                sys.stdin.read()
                if ns.body_file == "-"
                else Path(ns.body_file).read_text(encoding="utf-8")
            )
    except OSError as e:
        print(f"error: can't read {ns.body_file}: {e}", file=sys.stderr)
        return 1
    try:
        spec = add.build_event_spec(
            subject=ns.subject,
            start=ns.start,
            end=ns.end,
            all_day=ns.all_day,
            timezone_name=ns.timezone,
            location=ns.location,
            body=text,
            attendees=ns.attendee,
            sensitivity=ns.sensitivity,
            show_as=ns.show_as,
            reminder_minutes=ns.reminder_minutes,
            categories=ns.category,
            send_invites=ns.send_invites,
            repeat=ns.repeat,
            interval=ns.interval,
            until=ns.until,
            count=ns.count,
            skip=ns.skip,
        )
    except add.EventSpecError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    if ns.dry_run:
        if ns.json:
            print(json.dumps(add.build_created_record(spec, None), indent=2, ensure_ascii=False))
        else:
            print("Would add to your calendar (dry run, nothing saved):")
            print("\n".join(add.format_event_spec_lines(spec)))
        return 0

    cfg = config_from_args(rest)
    _setup_logging(cfg)
    if cfg.demo:
        from .demo_backend import DemoCalendarClient

        client = DemoCalendarClient()
        me = "you@corp.example"
    else:
        from .ews_client import CalendarClient

        account = _connect(cfg)
        if account is None:
            return 1
        client = CalendarClient(account)
        me = cfg.email or ""
    try:
        existing = add.find_matching_events(client, spec)
        if existing and ns.skip_if_exists:
            print(
                f"Already in your calendar, not added: {spec.subject}, {add.format_when(spec)}",
                file=sys.stderr,
            )
            return 0
        if existing:
            print(
                f"warning: your calendar already has {len(existing)} event(s) called "
                f"{spec.subject!r} at this start; adding another (--skip-if-exists to skip)",
                file=sys.stderr,
            )
        item_id = add.save_event(client, spec)
    except Exception as e:  # noqa: BLE001 - Exchange's reason, not a traceback
        print(f"error: adding the event failed: {e}", file=sys.stderr)
        if cfg.debug:
            traceback.print_exc()
        return 1
    if ns.json:
        print(json.dumps(add.build_created_record(spec, item_id, me), indent=2, ensure_ascii=False))
    else:
        print("Added to your calendar:")
        print("\n".join(add.format_event_spec_lines(spec)))
        print(f"  Item id: {item_id}")
    return 0


def _calendar_invite(argv: list[str]) -> int:
    """`ewstui calendar invite --subject TEXT --start WHEN [...]`: add
    people and rooms to an event in your calendar, or its series (see
    cli_calendar_invite.py). Any other options are the usual
    connection/account ones.

    Parameters
    ----------
    argv : list[str]
        The arguments after ``calendar invite``.

    Returns
    -------
    int
        Exit code: 0, or 1 if the options, the lookup, the connection or
        Exchange failed.
    """
    import argparse
    import json

    from . import cli_calendar_add as add
    from . import cli_calendar_invite as inv

    p = argparse.ArgumentParser(
        prog="ewstui calendar invite",
        allow_abbrev=False,
        usage="ewstui calendar invite --subject TEXT --start WHEN [--timezone TZ] [--attendee EMAIL ...] "
        "[--optional-attendee EMAIL ...] [--room ROOM ...] [--location TEXT] [--send-invites] "
        "[--dry-run] [--json] [options]",
        description="Add people and rooms to an event already in your calendar, found by its subject "
        "and start (WHEN as for `calendar add`). If it is an occurrence of a series, the whole series "
        "is changed. Only the attendees, rooms and (if given) location change, so e.g. the Teams "
        "details Outlook put in the event stay. Nobody is sent anything unless --send-invites is "
        "given; then only those added get the invitation. A room is booked by sending it one: it "
        "accepts or declines. Connection options (--account, --email, --auth, ...) are as for ewstui "
        "itself.",
        epilog="examples:\n"
        '  ewstui calendar invite --subject "Team meeting" --start 2027-01-04T09:00 --room "Room 4B" '
        "--dry-run\n"
        '  ewstui calendar invite --subject "Team meeting" --start 2027-01-04T09:00 --room "Room 4B" '
        "--send-invites\n"
        '  ewstui calendar invite --subject "Team meeting" --start 2027-01-04T09:00 '
        "--attendee jane@corp.example --optional-attendee bob@corp.example --send-invites",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--subject", required=True, metavar="TEXT", help="The event's title")
    p.add_argument(
        "--start",
        required=True,
        metavar="WHEN",
        help="Its start (for a series: of any occurrence, e.g. the first)",
    )
    p.add_argument(
        "--timezone",
        metavar="TZ",
        help="IANA timezone of --start, e.g. Europe/Copenhagen (default: this computer's)",
    )
    p.add_argument(
        "--attendee",
        action="append",
        default=[],
        metavar="EMAIL",
        help="Add as a required attendee (repeat for more)",
    )
    p.add_argument(
        "--optional-attendee",
        action="append",
        default=[],
        metavar="EMAIL",
        help="Add as an optional attendee (repeat for more)",
    )
    p.add_argument(
        "--room",
        action="append",
        default=[],
        metavar="ROOM",
        help="Add a room: its address, or a name matching exactly one room (repeat for more)",
    )
    p.add_argument(
        "--location",
        metavar="TEXT",
        help="Set the location (default: the rooms' names if the event has none)",
    )
    p.add_argument(
        "--send-invites",
        action="store_true",
        help="Send those added the invitation (otherwise they're only added to the event)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Find the event and rooms and print the change, without making it",
    )
    p.add_argument("--json", action="store_true", help="Print the change as JSON")
    ns, positionals, rest = _split_positionals(p, argv)
    if positionals:
        p.error(f"unrecognized arguments: {' '.join(positionals)}")
    try:
        spec = inv.build_invite_spec(
            subject=ns.subject,
            start=ns.start,
            timezone_name=ns.timezone,
            attendees=ns.attendee,
            optional_attendees=ns.optional_attendee,
            rooms=ns.room,
            location=ns.location,
            send_invites=ns.send_invites,
        )
    except add.EventSpecError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    cfg = config_from_args(rest)
    _setup_logging(cfg)
    if cfg.demo:
        from .demo_backend import DemoCalendarClient

        client = DemoCalendarClient()
    else:
        from .ews_client import CalendarClient

        account = _connect(cfg)
        if account is None:
            return 1
        client = CalendarClient(account)
    try:
        event = inv.find_target_event(client, spec)
        rooms = inv.resolve_rooms(client, spec.rooms)
        target = client.get_invite_target(event.id)
        plan = inv.plan_invite(target, spec, rooms)
    except add.EventSpecError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 - Exchange's reason, not a traceback
        print(f"error: looking up the event failed: {e}", file=sys.stderr)
        if cfg.debug:
            traceback.print_exc()
        return 1
    lines = inv.format_plan_lines(target, plan, spec.send_invites)
    if plan.is_empty:
        if ns.json:
            print(json.dumps(inv.build_plan_record(target, plan, event.id, False), indent=2))
        else:
            print("Nothing to change:")
            print("\n".join(lines))
        return 0
    if ns.dry_run:
        if ns.json:
            print(json.dumps(inv.build_plan_record(target, plan, event.id, False), indent=2))
        else:
            print("Would change (dry run, nothing saved or sent):")
            print("\n".join(lines))
        return 0
    try:
        inv.apply_invite(client, event.id, plan, spec.send_invites)
    except Exception as e:  # noqa: BLE001 - Exchange's reason, not a traceback
        print(f"error: changing the event failed: {e}", file=sys.stderr)
        if cfg.debug:
            traceback.print_exc()
        return 1
    if ns.json:
        print(json.dumps(inv.build_plan_record(target, plan, event.id, True), indent=2))
    else:
        print("Changed:")
        print("\n".join(lines))
    return 0


def _draft(argv: list[str]) -> int:
    """`ewstui draft FILE [--send]`: a new email, reply or forward written
    elsewhere as Markdown, saved to Drafts or sent (see cli_draft.py). Any
    other options are the usual connection/account ones.

    Parameters
    ----------
    argv : list[str]
        The arguments after ``draft``.

    Returns
    -------
    int
        Exit code: 0, or 1 if the file, the connection or Exchange failed.
    """
    import argparse

    from . import cli_draft
    from .recipients import parse_recipients

    p = argparse.ArgumentParser(
        prog="ewstui draft",
        usage="ewstui draft FILE [--send] [--to ADDR ...] [--subject TEXT] [--in-reply-to ID [--reply-all]] "
        "[--forward ID] [--attach PATH ...] [options]",
        description="Save an email written in a file (Markdown, sent as HTML) to Drafts, or send it. FILE ('-' "
        "for stdin) may start with a header block between --- lines: to, cc, subject, in-reply-to (the "
        "Message-ID of the email answered, as `ewstui search` prints it), reply-all (yes/no), forward (a "
        "Message-ID), quote (yes/no: Exchange adds the original below a reply), attach (files, one per line; "
        "relative to FILE's folder). The options below override the file's headers (--attach adds to its "
        "files). Connection options (--account, --email, --auth, ...) are as for ewstui itself.",
    )
    p.add_argument("--send", action="store_true", help="Send it instead of saving it to Drafts")
    p.add_argument(
        "--to", action="append", default=[], metavar="ADDR", help="Recipient (repeat for more)"
    )
    p.add_argument(
        "--cc", action="append", default=[], metavar="ADDR", help="Cc recipient (repeat for more)"
    )
    p.add_argument(
        "--subject", help="Subject (default for a reply / forward: Re: / Fwd: the original's)"
    )
    p.add_argument("--in-reply-to", metavar="ID", help="Reply to the email with this Message-ID")
    p.add_argument("--reply-all", action="store_true", help="With --in-reply-to: reply to everyone")
    p.add_argument(
        "--forward",
        metavar="ID",
        help="Forward the email with this Message-ID (with its attachments)",
    )
    p.add_argument(
        "--no-quote",
        action="store_true",
        help="With --in-reply-to: send only the text, without Exchange adding the original below",
    )
    p.add_argument(
        "--attach",
        action="append",
        default=[],
        metavar="PATH",
        help="Attach this file (repeat for more; added to the file's attach list)",
    )
    ns, positionals, rest = _split_positionals(p, argv)
    if len(positionals) != 1:
        p.error("give one FILE (or - for stdin)")
    source = positionals[0]

    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    except OSError as e:
        print(f"error: can't read {source}: {e}", file=sys.stderr)
        return 1
    try:
        spec = cli_draft.parse_draft(
            text, base_dir=None if source == "-" else Path(source).absolute().parent
        )
        spec.attachments += [cli_draft.resolve_attachment_path(a) for a in ns.attach]
        if ns.to:
            spec.to = parse_recipients("\n".join(ns.to))
        if ns.cc:
            spec.cc = parse_recipients("\n".join(ns.cc))
        if ns.subject is not None:
            spec.subject = ns.subject
        if ns.in_reply_to:
            spec.in_reply_to = cli_draft.normalize_message_id(ns.in_reply_to)
        if ns.forward:
            spec.forward = cli_draft.normalize_message_id(ns.forward)
        spec.reply_all = spec.reply_all or ns.reply_all
        spec.quote = spec.quote and not ns.no_quote
        cli_draft.check_draft(spec, ns.send)  # before logging in
    except cli_draft.DraftError as e:
        print(f"error: {source}: {e}", file=sys.stderr)
        return 1

    cfg = config_from_args(rest)
    opened = _open_mail_client(cfg)
    if opened is None:
        return 1
    client, mailbox = opened
    me = getattr(client, "my_address", "") or mailbox or ""
    try:
        result = cli_draft.submit_draft(client, spec, send=ns.send, me=me)
    except cli_draft.DraftError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 - Exchange's reason, not a traceback
        print(f"error: {'sending' if ns.send else 'saving to Drafts'} failed: {e}", file=sys.stderr)
        if cfg.debug:
            traceback.print_exc()
        return 1
    print("\n".join(cli_draft.format_result_lines(result, ns.send)))
    return 0


def _sync_contacts_at_startup(cfg: Config) -> None:
    """Bring the address book up to date with its note folders, if any
    note changed since the last sync (see contacts.py). Never stops ewstui
    from starting: problems go to the log.

    Parameters
    ----------
    cfg : Config
        Its ``contacts_path`` and ``contacts_sync_from`` are used.

    Returns
    -------
    None
    """
    from .contacts import sync_contacts_quietly

    if cfg.contacts_path is None or not cfg.contacts_sync_from:
        return
    result = sync_contacts_quietly(cfg.contacts_path, cfg.contacts_sync_from)
    if result is not None and not result.skipped:
        logging.getLogger(__name__).info(
            "address book %s: %d contacts from %d notes (+%d, -%d)",
            cfg.contacts_path,
            result.contacts,
            result.notes,
            len(result.added),
            len(result.removed),
        )


def _contacts(argv: list[str]) -> int:
    """`ewstui contacts sync` / `ewstui contacts find QUERY [--json]`: bring
    your address book up to date with its note folders, or search it as the
    To / Cc lookup does (see contacts.py). Needs no connection.

    Parameters
    ----------
    argv : list[str]
        The arguments after ``contacts``.

    Returns
    -------
    int
        Exit code: 0, or 1 if the address book can't be read or written.
    """
    import argparse
    import json

    from . import contacts

    p = argparse.ArgumentParser(
        prog="ewstui contacts",
        usage="ewstui contacts sync [options]\n       ewstui contacts find QUERY [--json] [options]",
        description="Your address book (contacts.toml next to config.toml), which To / Cc lookups search as "
        "well as the directory. `sync` rebuilds its synced entries from the note folders in config.toml "
        "([contacts] sync_from); `find` searches it (syncing first if a note changed). --config picks "
        "the config file as for ewstui itself.",
    )
    p.add_argument("--json", action="store_true", help="find: print the matches as a JSON list")
    ns, positionals, rest = _split_positionals(p, argv)
    if not positionals or positionals[0] not in ("sync", "find"):
        p.error("give `sync` or `find QUERY`")
    command, words = positionals[0], positionals[1:]
    if command == "sync" and words:
        p.error(f"unrecognized arguments: {' '.join(words)}")
    query = " ".join(words).strip()
    if command == "find" and not query:
        p.error("give a QUERY")

    cfg = config_from_args(["--demo", *rest] if "--demo" not in rest else rest)  # no login needed
    path, folders = cfg.contacts_path, cfg.contacts_sync_from
    try:
        if command == "sync":
            if not folders:
                print(
                    f"No [contacts] sync_from folders in {cfg.config_path}: nothing to sync.",
                    file=sys.stderr,
                )
                return 0
            result = contacts.sync_contacts_from_notes(path, folders, force=True)
            print(
                f"{path}: {result.contacts} contacts from {result.notes} notes in "
                f"{', '.join(contacts.shorten_home(f) for f in folders)}"
            )
            for email in result.added:
                print(f"  + {email}")
            for email in result.removed:
                print(f"  - {email}")
            return 0
        if folders:
            contacts.sync_contacts_from_notes(path, folders)
        found = contacts.find_contacts(contacts.load_contacts(path), query)
    except (OSError, contacts.ContactsError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if ns.json:
        print(
            json.dumps(
                [{"name": name, "email": email} for name, email in found],
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        from .recipients import format_person

        print(
            "\n".join(format_person(name, email) for name, email in found)
            if found
            else "No matches."
        )
    return 0


def _save_account_updates(cfg) -> None:
    from . import config_file

    if not cfg.account or not cfg.pending_account_updates:
        return
    try:
        config_file.save_account(cfg.config_path, cfg.account, cfg.pending_account_updates)
    except (OSError, config_file.ConfigFileError) as e:
        print(f"Couldn't save account {cfg.account!r} to {cfg.config_path}: {e}", file=sys.stderr)
        return
    keys = ", ".join(cfg.pending_account_updates)
    print(f"Saved {keys} to account {cfg.account!r} in {cfg.config_path}", file=sys.stderr)


def _forget_password(cfg) -> int:
    from . import auth, keychain

    username = auth.login_username(cfg)
    if keychain.available() and keychain.delete_password(username, cfg.ews_url):
        print(f"Removed the Keychain password for {username}", file=sys.stderr)
    else:
        print(f"No Keychain password stored for {username}", file=sys.stderr)
    return 0


def _offer_to_save_password(cfg, account) -> None:
    """After a verified login with a typed password, offer to keep it in
    the Keychain. Only asked interactively, and only once it's known good.
    """
    from . import keychain

    if cfg.password_source != "prompt" or not cfg.use_keychain or not keychain.available():
        return
    if cfg.password_op_ref:  # the user chose 1Password for this account
        return
    if not sys.stdin.isatty():
        return
    creds = account.protocol.credentials
    answer = input(
        "Save this password in the macOS Keychain (unlock with Touch ID next time)? [y/N] "
    )
    if answer.strip().lower() not in ("y", "yes"):
        return
    try:
        keychain.save_password(creds.username, cfg.ews_url, creds.password)
    except Exception as e:  # noqa: BLE001 - saving is a convenience; never block startup
        print(f"Couldn't save to the Keychain: {e}", file=sys.stderr)
        return
    print("Saved. Use --forget-password to remove it.", file=sys.stderr)


def _handle_rejected_stored_password(
    cfg, error: Exception, offered: list[str] | None = None
) -> None:
    """A stored password the server rejects (e.g. after a password
    change) would fail on every start — remove it so the next run
    prompts again. Kept if the server doesn't offer the auth method at
    all (`offered`, from the probe): then the password was never tested.
    """
    from exchangelib.errors import UnauthorizedError

    from . import auth, keychain

    if cfg.password_source not in ("keychain", "1password") or not isinstance(
        error.__cause__, UnauthorizedError
    ):
        return
    if auth.not_offered(auth.password_auth_type(cfg), offered):
        return
    if cfg.password_source == "1password":  # read-only: never touch the 1Password item
        print(
            f"The password from 1Password ({cfg.password_op_ref}) was rejected. Update the item in 1Password.",
            file=sys.stderr,
        )
        return
    username = auth.login_username(cfg)
    keychain.delete_password(username, cfg.ews_url)
    print(
        f"The password stored in the Keychain for {username} was rejected and has been removed. "
        "Run again to enter the new one.",
        file=sys.stderr,
    )


if __name__ == "__main__":
    raise SystemExit(main())
