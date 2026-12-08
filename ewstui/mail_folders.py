"""
Creating mail folders by path (`ewstui folders --create`, `ewstui move
--create` and "New folder…" in the `m` picker): like ``mkdir -p``, the
folders of the path that are missing are created, top down.

Works on the MailClient interface only (list_folders, create_folder), so
the demo backend stands in for tests.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .ews_client import FolderSummary
from .export import folder_paths

# The top-level folders of a mailbox's other kinds of items (in English and
# Danish): never created in or under. They aren't in list_folders(), which
# lists mail folders only, so they are refused by name; the live client
# also refuses a name that's already taken at its level by any folder.
NON_MAIL_FOLDER_NAMES = frozenset(
    {
        "calendar",
        "contacts",
        "tasks",
        "notes",
        "journal",
        "kalender",
        "kontakter",
        "kontaktpersoner",
        "opgaver",
        "noter",
    }
)


class FolderError(Exception):
    """A folder path that can't be created (the message says why)."""


@dataclass
class FolderPlan:
    """What creating a folder path takes.

    Attributes
    ----------
    path : str
        The whole path: the existing part as the mailbox spells it, then the
        new folders' names as given.
    parent : FolderSummary or None
        The deepest folder of the path that already exists (None: the
        mailbox root, i.e. a new top-level folder).
    parent_path : str
        Its path ("" for the mailbox root).
    to_create : list[str]
        The names of the folders to create below it, top down (empty if the
        whole path exists).
    created : list[FolderSummary]
        Filled in by ``create_folder_path``: the folders created.
    """

    path: str
    parent: FolderSummary | None
    parent_path: str
    to_create: list[str]
    created: list[FolderSummary] = field(default_factory=list)

    @property
    def exists(self) -> bool:
        """Whether the whole path already exists."""
        return not self.to_create

    def list_new_paths(self) -> list[str]:
        """List the path of each folder to create, top down.

        Returns
        -------
        list[str]
            E.g. ``["Projects/New", "Projects/New/Sub"]``.
        """
        paths, current = [], self.parent_path
        for name in self.to_create:
            current = f"{current}/{name}" if current else name
            paths.append(current)
        return paths


def split_folder_path(path: str) -> list[str]:
    """Split a ``/``-separated folder path into its folder names.

    Parameters
    ----------
    path : str
        E.g. ``"Projects/0 - Proposals/PreCoD"``; surrounding slashes and
        spaces around each name are ignored.

    Returns
    -------
    list[str]
        The names, top down.

    Raises
    ------
    FolderError
        If the path is empty or has an empty name (``a//b``).
    """
    names = [n.strip() for n in path.strip().strip("/").split("/")]
    if not path.strip().strip("/") or not all(names):
        raise FolderError(f"not a folder path: {path!r}")
    return names


def plan_folder_path(folders: list[FolderSummary], path: str) -> FolderPlan:
    """Work out which folders of a path exist and which to create.

    Existing folders are matched case-insensitively, as ``ewstui export``
    and ``search --folder`` match them.

    Parameters
    ----------
    folders : list[FolderSummary]
        The mail folders, as ``list_folders()`` returns them.
    path : str
        The folder path to create.

    Returns
    -------
    FolderPlan
        The existing part and the folders to create.

    Raises
    ------
    FolderError
        If the path is empty, is under Calendar/Contacts/Tasks/..., or has
        more than one level but its top-level folder doesn't exist (so a
        typo can't start a new folder tree; create the top level on its own
        first).
    """
    names = split_folder_path(path)
    if names[0].casefold() in NON_MAIL_FOLDER_NAMES:
        raise FolderError(
            f"{names[0]!r} is not a mail folder: folders can't be created in or under it"
        )
    by_path = {p.casefold(): (p, f) for p, f in folder_paths(folders).items()}
    parent, parent_path, depth = None, "", 0
    for i in range(len(names), 0, -1):
        found = by_path.get("/".join(names[:i]).casefold())
        if found:
            parent_path, parent = found
            depth = i
            break
    to_create = names[depth:]
    if depth == 0 and len(names) > 1:
        raise FolderError(
            f"there's no top-level mail folder {names[0]!r} (see `ewstui folders`). To start a new "
            f"top-level folder, create it on its own first: ewstui folders --create {names[0]!r}"
        )
    full = "/".join([parent_path, *to_create] if parent_path else to_create)
    return FolderPlan(path=full, parent=parent, parent_path=parent_path, to_create=to_create)


def create_folder_path(client, path: str, dry_run: bool = False) -> FolderPlan:
    """Create a folder path's missing folders, as ``mkdir -p`` would.

    Parameters
    ----------
    client : MailClient or DemoMailClient
        The mailbox.
    path : str
        The folder path (see ``plan_folder_path``).
    dry_run : bool
        Only work out what would be created.

    Returns
    -------
    FolderPlan
        The plan, with ``created`` filled in (empty for a dry run or a
        folder that exists already).

    Raises
    ------
    FolderError
        If the path is refused (see ``plan_folder_path``) or Exchange
        refuses to create a folder (those before it stay created).
    """
    plan = plan_folder_path(client.list_folders(), path)
    if dry_run:
        return plan
    parent_id = plan.parent.id if plan.parent else None
    for name in plan.to_create:
        try:
            folder = client.create_folder(parent_id, name)
        except FolderError:
            raise
        except Exception as e:  # noqa: BLE001 - report whatever Exchange says
            raise FolderError(f"couldn't create {name!r}: {e}") from e
        plan.created.append(folder)
        parent_id = folder.id
    return plan


def find_created_folder(plan: FolderPlan) -> FolderSummary | None:
    """Find the folder at the end of a plan's path, once it exists.

    Parameters
    ----------
    plan : FolderPlan
        From ``create_folder_path``.

    Returns
    -------
    FolderSummary or None
        The last folder created, or the existing folder if nothing needed
        creating; None after a dry run that would create folders.
    """
    if plan.created:
        return plan.created[-1]
    return plan.parent if plan.exists else None
