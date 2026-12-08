"""Creating mail folders by path: `ewstui folders --create` (mail_folders.py)."""

from __future__ import annotations

import pytest

from ewstui import __main__ as entry
from ewstui import mail_folders
from ewstui.demo_backend import DemoMailClient
from ewstui.export import folder_paths


def list_paths(client: DemoMailClient) -> list[str]:
    """List the client's folder paths, in pane order.

    Parameters
    ----------
    client : DemoMailClient
        The demo mailbox.

    Returns
    -------
    list[str]
        The paths.
    """
    return list(folder_paths(client.list_folders()))


def test_nested_path_creates_each_missing_folder_top_down() -> None:
    client = DemoMailClient()
    plan = mail_folders.create_folder_path(client, "archive/Projects/0 - Proposals/PreCoD")
    assert (
        plan.path == "Archive/Projects/0 - Proposals/PreCoD"
    )  # existing part as the mailbox spells it
    assert [f.name for f in plan.created] == ["Projects", "0 - Proposals", "PreCoD"]
    assert [f.depth for f in plan.created] == [1, 2, 3]
    paths = list_paths(client)
    assert paths.index("Archive") < paths.index("Archive/Projects/0 - Proposals/PreCoD")
    assert paths.index("Archive/Projects/0 - Proposals/PreCoD") < paths.index("Deleted Items")
    assert mail_folders.find_created_folder(plan).name == "PreCoD"


def test_only_the_missing_part_is_created() -> None:
    client = DemoMailClient()
    mail_folders.create_folder_path(client, "Archive/Projects")
    plan = mail_folders.create_folder_path(client, "ARCHIVE/projects/New")
    assert plan.parent_path == "Archive/Projects"
    assert plan.list_new_paths() == ["Archive/Projects/New"]
    assert [f.name for f in plan.created] == ["New"]


def test_existing_folder_is_left_as_it_is() -> None:
    client = DemoMailClient()
    before = list_paths(client)
    plan = mail_folders.create_folder_path(client, "/sent items/")
    assert plan.exists and plan.created == [] and plan.path == "Sent Items"
    assert mail_folders.find_created_folder(plan).id == "sent"
    assert list_paths(client) == before


def test_single_new_folder_goes_at_the_top_level() -> None:
    client = DemoMailClient()
    plan = mail_folders.create_folder_path(client, "Projects")
    assert plan.parent is None and plan.created[0].depth == 0
    assert list_paths(client)[-1] == "Projects"


@pytest.mark.parametrize(
    ("path", "why"),
    [
        ("Projetcs/PreCoD", "no top-level mail folder 'Projetcs'"),  # a typo can't start a new tree
        ("Calendar", "not a mail folder"),
        ("calendar/Trips", "not a mail folder"),
        ("Kontakter/Ny", "not a mail folder"),
        ("Tasks", "not a mail folder"),
        ("", "not a folder path"),
        ("Archive//New", "not a folder path"),
    ],
)
def test_refused_paths_create_nothing(path: str, why: str) -> None:
    client = DemoMailClient()
    before = list_paths(client)
    with pytest.raises(mail_folders.FolderError, match=why):
        mail_folders.create_folder_path(client, path)
    assert list_paths(client) == before


def test_dry_run_creates_nothing() -> None:
    client = DemoMailClient()
    before = list_paths(client)
    plan = mail_folders.create_folder_path(client, "Archive/A/B", dry_run=True)
    assert plan.list_new_paths() == ["Archive/A", "Archive/A/B"] and plan.created == []
    assert mail_folders.find_created_folder(plan) is None
    assert list_paths(client) == before


def test_demo_client_refuses_a_name_taken_at_its_level() -> None:
    client = DemoMailClient()
    with pytest.raises(mail_folders.FolderError, match="already"):
        client.create_folder(None, "inbox")
    client.create_folder("archive", "Inbox")  # fine one level down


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


def run_folders(tmp_path, *args: str) -> int:
    """Run ``ewstui folders`` against the demo mailbox.

    Parameters
    ----------
    tmp_path : pathlib.Path
        Where the (empty) config file goes.
    *args : str
        The arguments after ``folders``.

    Returns
    -------
    int
        The exit code.
    """
    return entry.main(["folders", *args, "--demo", "--config", str(tmp_path / "config.toml")])


def test_command_line_prints_each_folder_created(tmp_path, capsys, demo_client) -> None:
    assert run_folders(tmp_path, "--create", "Archive/Projects/PreCoD") == 0
    assert capsys.readouterr().out.splitlines() == [
        "Created folder: Archive/Projects",
        "Created folder: Archive/Projects/PreCoD",
    ]
    assert run_folders(tmp_path, "--create", "archive/projects/precod") == 0
    assert capsys.readouterr().out.strip() == "Folder exists already: Archive/Projects/PreCoD"


def test_command_line_dry_run_and_refusal(tmp_path, capsys, demo_client) -> None:
    before = list_paths(demo_client)
    assert run_folders(tmp_path, "--create", "Archive/X/Y", "--dry-run") == 0
    assert capsys.readouterr().out.splitlines() == [
        "Would create folder: Archive/X",
        "Would create folder: Archive/X/Y",
    ]
    assert run_folders(tmp_path, "--create", "Calendar/Trips") == 1
    assert "not a mail folder" in capsys.readouterr().err
    assert list_paths(demo_client) == before


def test_command_line_option_clashes(tmp_path) -> None:
    with pytest.raises(SystemExit):
        run_folders(tmp_path, "--dry-run")
    with pytest.raises(SystemExit):
        run_folders(tmp_path, "--create", "Archive/X", "--json")
