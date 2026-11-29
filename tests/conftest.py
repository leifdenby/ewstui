from __future__ import annotations

import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError

from ewstui import keychain


class MemoryKeyring(KeyringBackend):
    priority = 1

    def __init__(self):
        super().__init__()
        self.items: dict[tuple[str, str], str] = {}

    def get_password(self, service, username):
        return self.items.get((service, username))

    def set_password(self, service, username, password):
        self.items[(service, username)] = password

    def delete_password(self, service, username):
        if self.items.pop((service, username), None) is None:
            raise PasswordDeleteError(username)


class FakePresence:
    """Stands in for the Touch ID dialog; records each prompt."""

    def __init__(self):
        self.allow = True
        self.prompts: list[str] = []

    def __call__(self, reason: str) -> bool:
        self.prompts.append(reason)
        return self.allow


class FakeQuery:
    """`folder.all()` for a fake folder: `.only(...)` is ignored and
    `.get(id=...)` answers from `get`."""

    def __init__(self, get):
        self._get = get

    def only(self, *fields):
        return self

    def get(self, id):
        return self._get(id)


def fake_folder(get, **attrs):
    """A stand-in exchangelib folder whose items come from `get(id)`."""
    from types import SimpleNamespace

    return SimpleNamespace(get=lambda id: get(id), all=lambda: FakeQuery(get), **attrs)


@pytest.fixture(autouse=True)
def detail_fields_for_fake_folders(monkeypatch):
    """MailClient._detail_fields needs a real exchangelib folder; the fake
    folders in tests just get a placeholder field list."""
    from exchangelib.folders import BaseFolder

    from ewstui.ews_client import MailClient

    real = MailClient._detail_fields
    monkeypatch.setattr(
        MailClient,
        "_detail_fields",
        lambda self, folder: real(self, folder) if isinstance(folder, BaseFolder) else ("subject",),
    )


def fake_protocol(**attrs):
    """Stand-in for exchangelib's Protocol, with the session-pool methods
    connection.harden() wraps."""
    from types import SimpleNamespace

    defaults = dict(
        TIMEOUT=120,
        get_session=lambda: SimpleNamespace(usage_count=0),
        release_session=lambda session: None,
        close_session=lambda session: None,
        create_session=lambda: SimpleNamespace(usage_count=0),
        retire_session=lambda session: None,
    )
    return SimpleNamespace(**(defaults | attrs))


@pytest.fixture(autouse=True)
def fresh_connection_monitor(monkeypatch):
    """The status-bar connection monitor is a module singleton; give each
    test its own so one test's (fake) connection doesn't show in another."""
    from ewstui import connection

    monkeypatch.setattr(connection, "MONITOR", connection.ConnectionMonitor())


@pytest.fixture(autouse=True)
def isolated_config_dir(tmp_path, monkeypatch):
    """Never read or write the user's real ~/.config/ewstui/config.toml."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))


@pytest.fixture(autouse=True)
def isolated_log_file(tmp_path, monkeypatch):
    """Never create or write the user's real log (e.g. ~/Library/Logs/ewstui)."""
    monkeypatch.setenv("EWSTUI_LOG_FILE", str(tmp_path / "logs" / "ewstui.log"))


@pytest.fixture(autouse=True)
def memory_keyring(monkeypatch):
    """Never touch the real Keychain or pop a real Touch ID dialog in tests."""
    backend = MemoryKeyring()
    previous = keyring.get_keyring()
    keyring.set_keyring(backend)
    monkeypatch.setattr(keychain, "available", lambda: True)
    yield backend
    keyring.set_keyring(previous)


@pytest.fixture(autouse=True)
def system_clipboard(monkeypatch) -> list[str]:
    """Never touch the real clipboard (pbcopy) in tests; returns what was
    copied, in order."""
    from ewstui import clipboard

    copied: list[str] = []

    def copy_to_system_clipboard(text: str) -> bool:
        copied.append(text)
        return True

    monkeypatch.setattr(clipboard, "copy_to_system_clipboard", copy_to_system_clipboard)
    return copied


@pytest.fixture(autouse=True)
def touch_id(monkeypatch) -> FakePresence:
    presence = FakePresence()
    monkeypatch.setattr(keychain, "require_user_presence", presence)
    return presence
