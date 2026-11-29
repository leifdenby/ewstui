"""tuxedo-style chrome: themes, header (TopBar) and status bar."""

from __future__ import annotations

import pytest
import tomlkit

from ewstui import __main__ as entry
from ewstui.app import EwstuiApp
from ewstui.config import config_from_args
from ewstui.demo_backend import DemoCalendarClient, DemoMailClient
from ewstui.widgets.chrome import StatusBar, TopBar


def make_app(tmp_path, *extra) -> EwstuiApp:
    cfg = config_from_args(["--demo", "--priority-file", str(tmp_path / "p.todo.txt"), *extra])
    return EwstuiApp(DemoMailClient(), DemoCalendarClient(), cfg)


def top(app) -> str:
    return app.query_one(TopBar).render().plain


def status(app) -> str:
    return app.query_one(StatusBar).render().plain


# -- themes ----------------------------------------------------------------------


async def test_muted_slate_is_the_default_theme(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        assert app.theme == "muted-slate"
        assert app.get_css_variables()["background"].lower() == "#1a1d23"


@pytest.mark.parametrize(
    ("name", "expected"), [("nord", "nord"), ("Muted", "muted-slate"), ("slate", "muted-slate")]
)
def test_theme_names_and_aliases(name, expected):
    assert config_from_args(["--demo", "--theme", name]).theme == expected


async def test_nord_theme_applies(tmp_path):
    app = make_app(tmp_path, "--theme", "nord")
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        assert app.theme == "nord" and app.get_css_variables()["accent"].lower() == "#88c0d0"


def test_unknown_theme_and_saving_with_account(tmp_path, monkeypatch):
    with pytest.raises(SystemExit, match="unknown theme 'dracula'"):
        config_from_args(["--demo", "--theme", "dracula"])
    path = tmp_path / "config.toml"
    path.write_text('[accounts.work]\nemail = "me@corp.example"\n')
    monkeypatch.setattr(entry.EwstuiApp, "run", lambda self: None)
    entry.main(["--config", str(path), "--account", "work", "--demo", "--theme", "nord"])
    assert tomlkit.parse(path.read_text())["accounts"]["work"]["theme"] == "nord"
    assert config_from_args(["--config", str(path)]).theme == "nord"


# -- header -------------------------------------------------------------------------


async def test_header_shows_logo_account_folder_and_counts(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        text = top(app)
        assert text.startswith("▶▮◀ ewstui  demo")
        assert "Inbox  •  4 messages  •  2 unread" in text
        await pilot.press("t")  # thread view is noted
        await pilot.pause()
        assert "•  threads" in top(app)


async def test_header_follows_the_mode(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        await pilot.press("3")
        await pilot.pause()
        assert "Calendar  •  " in top(app)
        await pilot.press("2")
        await pilot.pause()
        text = top(app)
        assert "Priority list  •  " in text and "p.todo.txt" in text and "•  0 items" in text


async def test_header_truncates_on_a_narrow_terminal(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=(40, 20)) as pilot:
        await pilot.pause()
        assert len(top(app)) <= 40 - 2  # padding 0 1


# -- status bar -----------------------------------------------------------------------


async def test_status_bar_mode_chip_and_hints_follow_focus(tmp_path):
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        assert status(app).startswith(" MAIL ") and "r reply" in status(app)  # message list focused
        await pilot.press("l")  # into the reading pane
        await pilot.pause()
        assert "j/k scroll" in status(app)
        await pilot.press("h", "h")  # folder pane
        await pilot.pause()
        assert "j/k folder" in status(app)
        await pilot.press("3")
        await pilot.pause()
        assert status(app).startswith(" CALENDAR ") and "f find a room" in status(app)


@pytest.mark.parametrize("popup_key", ["question_mark", "U"])
async def test_status_bar_hints_survive_a_popup(tmp_path, popup_key):
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        await pilot.press("j", "j")  # the IT email (has links, for U)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        before = status(app)
        assert "r reply" in before
        await pilot.press(popup_key)
        await pilot.pause()
        assert status(app) == before  # not blanked while the popup is open
        await pilot.press("escape")
        await pilot.pause()
        assert status(app) == before


async def test_status_bar_offers_i_on_invites(tmp_path):
    cfg = config_from_args(["--demo", "--priority-file", str(tmp_path / "p.todo.txt")])
    app = EwstuiApp(DemoMailClient(with_invites=True), DemoCalendarClient(), cfg)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        assert "i " not in status(app)
        await pilot.press("j", "j", "j", "j")  # the invite
        await pilot.pause()
        assert "i answer invite" in status(app)
        await pilot.press("o")  # in the reading pane too
        await pilot.pause()
        assert "i answer invite" in status(app)
        await pilot.press("h", "j")  # the cancellation
        await pilot.pause()
        assert "i remove from calendar" in status(app)
        await pilot.press("g")
        await pilot.pause()
        assert "i answer" not in status(app) and "i remove" not in status(app)


async def test_status_bar_right_side_shows_counts_and_version(tmp_path):
    from ewstui import __version__

    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        assert status(app).rstrip().endswith(f"4 messages · v{__version__.split('+')[0]}")


async def test_a_dev_version_is_shown_without_its_commit(tmp_path, monkeypatch):
    from ewstui.widgets import chrome

    monkeypatch.setattr(chrome, "__version__", "0.2.1.dev3+g1a2b3c4.d20261129")
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        assert status(app).rstrip().endswith("4 messages · v0.2.1.dev3")
