"""`ewstui move`: move emails by Message-ID to a folder (cli_move.py)."""

from __future__ import annotations

import pytest

from ewstui import __main__ as entry
from ewstui import cli_move
from ewstui.demo_backend import DemoMailClient
from ewstui.export import folder_paths

M2 = "<m2@demo.corp.example>"  # in the Inbox; its conversation has s1 in Sent Items
M3 = "<m3@demo.corp.example>"


def list_ids(client: DemoMailClient, folder_id: str) -> list[str]:
    """List the ids of a folder's emails.

    Parameters
    ----------
    client : DemoMailClient
        The demo mailbox.
    folder_id : str
        The folder.

    Returns
    -------
    list[str]
        The emails' ids, newest first.
    """
    return [m.id for m in client.list_messages(folder_id)]


def make_client_with_archived_reply() -> DemoMailClient:
    """Make a demo mailbox whose EWS conversation also has an email in Archive.

    Returns
    -------
    DemoMailClient
        m2 (Inbox), s1 (Sent Items) and a1 (Archive) share a conversation.
    """
    client = DemoMailClient()
    client.get_message("archive", "a1").conversation_id = "conv-ews"
    return client


def test_moves_emails_by_message_id_from_any_folder() -> None:
    client = DemoMailClient()
    result = cli_move.move_emails(client, [M2, "<s2@demo.corp.example>"], "archive")
    assert result.dest_path == "Archive"
    assert [(e.message.id, e.folder_path) for e in result.moved] == [
        ("m2", "Inbox"),
        ("s2", "Sent Items"),
    ]
    assert set(list_ids(client, "archive")) == {"a1", "m2", "s2"}
    assert "m2" not in list_ids(client, "inbox") and "s2" not in list_ids(client, "sent")


def test_thread_moves_the_conversation_but_not_sent_items() -> None:
    client = make_client_with_archived_reply()
    cli_move.move_emails(client, ["<a1@demo.corp.example>"], "Inbox", thread=True)
    assert "a1" in list_ids(client, "inbox")
    assert "s1" in list_ids(client, "sent")  # your own reply stays in Sent Items


def test_thread_with_include_sent_moves_your_replies_too() -> None:
    client = DemoMailClient()
    result = cli_move.move_emails(client, [M2], "Archive", thread=True, include_sent=True)
    assert sorted(e.message.id for e in result.moved) == ["m2", "s1"]
    assert set(list_ids(client, "archive")) == {"a1", "m2", "s1"}


def test_without_thread_only_the_email_itself_moves() -> None:
    client = make_client_with_archived_reply()
    result = cli_move.move_emails(client, [M2], "Deleted Items")
    assert [e.message.id for e in result.moved] == ["m2"]
    assert list_ids(client, "archive") == ["a1"]


def test_emails_already_in_the_folder_are_skipped() -> None:
    client = make_client_with_archived_reply()
    result = cli_move.move_emails(client, [M2], "Archive", thread=True)
    assert [e.message.id for e in result.moved] == ["m2"]
    assert [e.message.id for e in result.already_there] == ["a1"]


def test_create_makes_the_folder_then_moves() -> None:
    client = DemoMailClient()
    result = cli_move.move_emails(client, [M2, M3], "archive/Projects/PreCoD", create=True)
    assert result.plan.list_new_paths() == ["Archive/Projects", "Archive/Projects/PreCoD"]
    dest = folder_paths(client.list_folders())["Archive/Projects/PreCoD"]
    assert list_ids(client, dest.id) == ["m2", "m3"]


def test_dry_run_changes_nothing() -> None:
    client = DemoMailClient()
    folders_before = list(folder_paths(client.list_folders()))
    inbox_before = list_ids(client, "inbox")
    result = cli_move.move_emails(
        client, [M2], "Archive/New", thread=True, include_sent=True, create=True, dry_run=True
    )
    assert sorted(e.message.id for e in result.moved) == ["m2", "s1"]
    assert result.plan.list_new_paths() == ["Archive/New"]
    assert list(folder_paths(client.list_folders())) == folders_before
    assert list_ids(client, "inbox") == inbox_before and "s1" in list_ids(client, "sent")
    lines = cli_move.format_move_lines(result, dry_run=True)
    assert lines[0] == "Would create folder: Archive/New"
    assert lines[-1] == "Would move 2 emails to Archive/New (dry run: nothing changed)"


def test_unknown_message_id_moves_nothing_and_creates_nothing() -> None:
    client = DemoMailClient()
    folders_before = list(folder_paths(client.list_folders()))
    with pytest.raises(cli_move.MoveError, match="<nope@x>"):
        cli_move.move_emails(client, [M2, "<nope@x>"], "Archive/New", create=True)
    assert "m2" in list_ids(client, "inbox")
    assert list(folder_paths(client.list_folders())) == folders_before


def test_unknown_folder_without_create_suggests_it() -> None:
    with pytest.raises(cli_move.MoveError, match="add --create"):
        cli_move.move_emails(DemoMailClient(), [M2], "Archiv")


@pytest.fixture
def demo_client(monkeypatch: pytest.MonkeyPatch) -> DemoMailClient:
    """Give every subcommand run in the test the same demo mailbox.

    Parameters
    ----------
    monkeypatch : pytest.MonkeyPatch
        To replace ``_open_mail_client``.

    Returns
    -------
    DemoMailClient
        The mailbox the commands use.
    """
    client = DemoMailClient()
    monkeypatch.setattr(entry, "_open_mail_client", lambda cfg: (client, client.my_address))
    return client


def run_move(tmp_path, *args: str) -> int:
    """Run ``ewstui move`` against the demo mailbox.

    Parameters
    ----------
    tmp_path : pathlib.Path
        Where the (empty) config file goes.
    *args : str
        The arguments after ``move``.

    Returns
    -------
    int
        The exit code.
    """
    return entry.main(["move", *args, "--demo", "--config", str(tmp_path / "config.toml")])


def test_command_line_prints_each_email_with_its_old_folder(tmp_path, capsys, demo_client) -> None:
    assert run_move(tmp_path, "--message", M2, "--thread", "--to", "Archive/New", "--create") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "Created folder: Archive/New"
    assert lines[1].startswith("Moved: ") and "Re: EWS bridge project" in lines[1]
    assert lines[1].endswith("(from Inbox)")
    assert lines[-1] == "Moved 1 email to Archive/New"
    assert "m2" not in list_ids(demo_client, "inbox")


def test_command_line_dry_run_changes_nothing(tmp_path, capsys, demo_client) -> None:
    assert run_move(tmp_path, "--message", M2, "--to", "Archive", "--dry-run") == 0
    assert "Would move: " in capsys.readouterr().out
    assert "m2" in list_ids(demo_client, "inbox")


def test_command_line_errors(tmp_path, capsys, demo_client) -> None:
    assert run_move(tmp_path, "--message", "<nope@x>", "--to", "Archive") == 1
    assert "not found in the mailbox" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        run_move(tmp_path, "--to", "Archive")  # no --message
    with pytest.raises(SystemExit):
        run_move(tmp_path, "--message", M2, "--to", "Archive", "--include-sent")  # without --thread
