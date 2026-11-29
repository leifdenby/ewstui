"""C: hand an email to an LLM agent — the email and its attachments go in
a folder under the agent's workdir, and the agent starts in a new tab."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from ewstui import ask_agent
from ewstui.app import EwstuiApp
from ewstui.ask_agent import AgentConfigError, AgentSettings, NoTerminal, parse_settings
from ewstui.config import config_from_args
from ewstui.demo_backend import DemoCalendarClient, DemoMailClient
from ewstui.screens import AskAgentScreen

NOW = datetime(2026, 11, 20, 15, 32)
DETAIL = SimpleNamespace(
    subject="Re: Q3 budget — numbers?", internet_message_id="<abc@corp.example>"
)


# -- settings ----------------------------------------------------------------------


def test_defaults():
    s = parse_settings({})
    assert s.command == "claude" and s.email_subdir == "emails/{date}-{slug}"
    assert s.workdir == Path("~/.local/state/ewstui/agent").expanduser()


def test_workdir_expands_home():
    assert parse_settings({"workdir": "~/Notes"}).workdir == Path.home() / "Notes"


@pytest.mark.parametrize("bad", ["/tmp/emails", "~/emails", "../emails", "emails/../../x"])
def test_email_subdir_must_stay_inside_workdir(bad):
    with pytest.raises(AgentConfigError, match="inside workdir"):
        parse_settings({"email_subdir": bad})


def test_unknown_key_and_placeholder_rejected():
    with pytest.raises(AgentConfigError, match="Unknown setting"):
        parse_settings({"dir": "~/x"})
    with pytest.raises(AgentConfigError, match="placeholder"):
        parse_settings({"email_subdir": "{sender}"})


def test_config_file_llm_agent_table(tmp_path):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('[llm-agent]\nworkdir = "~/Notes"\nemail_subdir = "inbox/{date}_{time}"\n')
    cfg = config_from_args(["--demo", "--config", str(cfg_path)])
    assert (
        cfg.agent.workdir == Path.home() / "Notes"
        and cfg.agent.email_subdir == "inbox/{date}_{time}"
    )
    cfg_path.write_text('[llm-agent]\nemail_subdir = "/abs"\n')
    with pytest.raises(SystemExit, match="config.toml"):
        config_from_args(["--demo", "--config", str(cfg_path)])


# -- the folder and the prompt -----------------------------------------------------


def test_task_folder_fills_in_placeholders(tmp_path):
    s = AgentSettings(workdir=tmp_path, email_subdir="emails/{account}/{date}-{time}-{slug}")
    assert (
        ask_agent.task_folder(s, DETAIL.subject, NOW, "dmi")
        == tmp_path / "emails/dmi/2026-11-20-1532-q3-budget-numbers"
    )


def test_task_folder_never_reuses_a_folder(tmp_path):
    s = AgentSettings(workdir=tmp_path)
    first = ask_agent.task_folder(s, "Hi", NOW)
    first.mkdir(parents=True)
    second = ask_agent.task_folder(s, "Hi", NOW)
    assert second.name == first.name + "-2"


def test_prompt_has_the_instruction_email_and_how_to_draft(tmp_path):
    prompt = ask_agent.build_prompt(
        "  draft a polite no  ",
        tmp_path / "email.md",
        DETAIL,
        [tmp_path / "budget.xlsx"],
        "/venv/bin/ewstui --account dmi",
    )
    assert "draft a polite no" in prompt
    assert str(tmp_path / "email.md") in prompt and str(tmp_path / "budget.xlsx") in prompt
    assert "in-reply-to: <abc@corp.example>" in prompt
    assert "/venv/bin/ewstui --account dmi draft FILE.md" in prompt
    assert "only add --send if I asked" in prompt


# -- opening the tab ---------------------------------------------------------------


@pytest.fixture
def which(monkeypatch):
    monkeypatch.setattr(ask_agent.shutil, "which", lambda name: f"/usr/bin/{name}")


def run_launch(env, settings=None, cwd=Path("/w")):
    calls = []
    ask_agent.launch(
        cwd,
        "do it",
        settings or AgentSettings(),
        env=env,
        popen=lambda argv, **kw: calls.append(argv),
    )
    return calls[0]


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        (
            {"TMUX": "/tmp/tmux", "GNOME_TERMINAL_SCREEN": "x"},
            ["tmux", "new-window", "-c", "/w", "--", "claude", "do it"],
        ),
        (
            {"GNOME_TERMINAL_SCREEN": "x"},
            ["gnome-terminal", "--tab", "--working-directory=/w", "--", "claude", "do it"],
        ),
        (
            {"KITTY_WINDOW_ID": "1"},
            ["kitty", "@", "launch", "--type=tab", "--cwd=/w", "claude", "do it"],
        ),
        (
            {"WEZTERM_PANE": "0"},
            ["wezterm", "cli", "spawn", "--cwd", "/w", "--", "claude", "do it"],
        ),
    ],
)
def test_launch_in_a_new_tab_of_this_terminal(which, env, expected):
    assert run_launch(env) == expected


@pytest.mark.parametrize("program", ["iTerm.app", "Apple_Terminal"])
def test_launch_on_macos_via_applescript(program):
    argv = run_launch({"TERM_PROGRAM": program}, cwd=Path("/my notes"))
    assert argv[:2] == ["osascript", "-e"]
    assert "cd '/my notes' && claude 'do it'" in argv[2]


def test_own_terminal_command(which):
    s = AgentSettings(
        terminal="foot --working-directory {cwd} {command}", command="claude --model opus"
    )
    assert run_launch({}, s) == [
        "foot",
        "--working-directory",
        "/w",
        "claude",
        "--model",
        "opus",
        "do it",
    ]
    s = AgentSettings(terminal="xterm -e bash -c {shell_command}")
    assert run_launch({}, s) == ["xterm", "-e", "bash", "-c", "cd /w && claude 'do it'"]


ALACRITTY_ENV = {"ALACRITTY_SOCKET": "/tmp/Alacritty-501.sock", "SHELL": "/bin/zsh"}


@pytest.fixture
def app_bundle(tmp_path, monkeypatch) -> Path:
    """A stand-in for /Applications/Alacritty.app/Contents/MacOS/alacritty."""
    path = tmp_path / "Alacritty.app" / "Contents" / "MacOS" / "alacritty"
    path.parent.mkdir(parents=True)
    path.write_text("")
    monkeypatch.setattr(ask_agent, "ALACRITTY_APP", path)
    return path


def run_alacritty(
    monkeypatch,
    env,
    *,
    on_path=True,
    returncode=0,
    stderr="",
    platform="linux",
    tmp_dir=None,
    results=None,
):
    """Launch as if in Alacritty; returns (the argv run, the Popen calls).
    `results`: exit code and stderr per run, in order (default: all
    `returncode` / `stderr`)."""
    monkeypatch.setattr(
        ask_agent.shutil, "which", lambda name: f"/opt/homebrew/bin/{name}" if on_path else None
    )
    runs, popens = [], []
    results = list(results or [])

    def run(argv, **kw):
        runs.append(argv)
        code, err = results.pop(0) if results else (returncode, stderr)
        return SimpleNamespace(returncode=code, stderr=err, stdout="")

    launched = ask_agent.launch(
        Path("/my notes"),
        "do it",
        AgentSettings(),
        env=env,
        popen=lambda argv, **kw: popens.append(argv),
        run=run,
        platform=platform,
        tmp_dir=tmp_dir or Path("/tmp"),
    )
    run_alacritty.launched = launched
    return runs, popens


def test_alacritty_on_macos_opens_a_tab_with_cmd_t(monkeypatch, tmp_path):
    runs, popens = run_alacritty(monkeypatch, ALACRITTY_ENV, platform="darwin", tmp_dir=tmp_path)
    assert popens == [] and len(runs) == 1  # only the tab: no window
    argv = runs[0]
    assert argv[:2] == ["osascript", "-e"]
    script = argv[2]
    assert 'keystroke "t" using command down' in script
    # Types only once a new tab is there, and only a short line
    assert script.index("repeat while (name of front window) is titleBefore") < script.index(
        'keystroke " source '
    )
    (start,) = tmp_path.glob("ewstui-agent-*.sh")
    assert f'keystroke " source {start}"' in script
    assert start.read_text() == f"rm -f -- {start}\ncd '/my notes' && claude 'do it'\n"
    assert start.stat().st_mode & 0o777 == 0o600
    assert run_alacritty.launched.where == "tab"


def test_alacritty_on_macos_falls_back_to_a_window_and_says_why(monkeypatch, tmp_path):
    refused = (
        1,
        "execution error: System Events got an error: osascript is not allowed to send keystrokes. (1002)",
    )
    runs, _ = run_alacritty(
        monkeypatch, ALACRITTY_ENV, platform="darwin", tmp_dir=tmp_path, results=[refused]
    )
    assert runs[0][0] == "osascript" and runs[1][1:3] == ["msg", "create-window"]
    launched = run_alacritty.launched
    assert launched.where == "window" and "not allowed to send keystrokes" in launched.note
    assert list(tmp_path.glob("ewstui-agent-*.sh")) == []  # the unused start script is gone


def test_write_start_script_names_type_on_any_keyboard(tmp_path):
    path = ask_agent.write_start_script(Path("/w"), ["claude", "it's\nlong"], tmp_path)
    assert all(c.isalnum() or c in "-." for c in path.name)
    assert path.read_text().endswith("cd /w && claude 'it'\"'\"'s\nlong'\n")


def test_alacritty_opens_a_new_window_in_a_login_shell(monkeypatch):
    runs, popens = run_alacritty(monkeypatch, ALACRITTY_ENV)
    assert popens == []  # waited for, so a failure is reported
    assert run_alacritty.launched.where == "window" and run_alacritty.launched.note == ""
    assert runs == [
        [
            "/opt/homebrew/bin/alacritty",
            "msg",
            "create-window",
            "--working-directory",
            "/my notes",
            "-e",
            "/bin/zsh",
            "-l",
            "-i",
            "-c",
            "cd '/my notes' && claude 'do it'; exec /bin/zsh -l",
        ]
    ]


def test_alacritty_from_the_app_bundle_when_not_on_path(monkeypatch, app_bundle):
    runs, _ = run_alacritty(
        monkeypatch, {"ALACRITTY_WINDOW_ID": "4", "SHELL": "/bin/zsh"}, on_path=False
    )
    assert runs[0][0] == str(app_bundle)


def test_alacritty_recognised_by_term_alone(monkeypatch):
    runs, _ = run_alacritty(monkeypatch, {"TERM": "alacritty", "SHELL": "/bin/zsh"})
    assert runs[0][1:3] == ["msg", "create-window"]


def test_alacritty_not_installed_anywhere_gives_the_command(monkeypatch, tmp_path):
    monkeypatch.setattr(ask_agent, "ALACRITTY_APP", tmp_path / "missing")
    with pytest.raises(NoTerminal):
        run_alacritty(monkeypatch, ALACRITTY_ENV, on_path=False)


def test_alacritty_refusing_says_why(monkeypatch):
    with pytest.raises(NoTerminal) as e:
        run_alacritty(
            monkeypatch, ALACRITTY_ENV, returncode=1, stderr="Error: IPC socket not found"
        )
    assert str(e.value) == "Alacritty didn't open a window: Error: IPC socket not found"
    assert e.value.command == "cd '/my notes' && claude 'do it'"


def test_alacritty_with_another_shell_skips_the_login_flags(monkeypatch):
    runs, _ = run_alacritty(monkeypatch, {**ALACRITTY_ENV, "SHELL": "/bin/sh"})
    assert runs[0][-3:] == ["/bin/sh", "-c", "cd '/my notes' && claude 'do it'; exec /bin/sh"]


def test_no_known_terminal_gives_the_command_to_run_by_hand():
    with pytest.raises(NoTerminal) as e:
        ask_agent.launch(Path("/w"), "do it", AgentSettings(), env={}, popen=None)
    assert e.value.command == "cd /w && claude 'do it'"


# -- in the app --------------------------------------------------------------------


@pytest.fixture
def launched(monkeypatch):
    calls = []
    monkeypatch.setattr(
        ask_agent, "launch", lambda cwd, prompt, settings: calls.append((cwd, prompt))
    )
    return calls


def make_app(tmp_path) -> EwstuiApp:
    mail = DemoMailClient()
    mail._attachments["m1"] = [("budget.xlsx", "application/vnd.ms-excel", b"xlsx")]
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f'[llm-agent]\nworkdir = "{tmp_path / "notes"}"\nemail_subdir = "emails/{{slug}}"\n'
    )
    cfg = config_from_args(
        ["--demo", "--config", str(cfg_path), "--priority-file", str(tmp_path / "todo.txt")]
    )
    return EwstuiApp(mail, DemoCalendarClient(), cfg)


async def settle(app, pilot):
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


async def test_C_hands_the_email_and_attachments_to_the_agent(tmp_path, launched):
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(app, pilot)
        await pilot.press("C")
        await pilot.pause()
        assert isinstance(app.screen, AskAgentScreen)
        await pilot.press(*"summarise it", "enter")
        await settle(app, pilot)
        assert not isinstance(app.screen, AskAgentScreen)
    ((cwd, prompt),) = launched
    assert cwd == tmp_path / "notes"
    folder = next((tmp_path / "notes" / "emails").iterdir())
    assert sorted(p.name for p in folder.iterdir()) == ["budget.xlsx", "email.md", "prompt.md"]
    assert "Attachments: budget.xlsx" in (folder / "email.md").read_text()
    assert "summarise it" in prompt and (folder / "prompt.md").read_text() == prompt


async def test_escape_does_nothing(tmp_path, launched):
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(app, pilot)
        await pilot.press("C", "escape")
        await settle(app, pilot)
    assert launched == [] and not (tmp_path / "notes").exists()


async def test_no_terminal_puts_the_command_on_the_clipboard(
    tmp_path, monkeypatch, system_clipboard
):
    def no_terminal(cwd, prompt, settings):
        raise NoTerminal("cd /w && claude 'x'")

    monkeypatch.setattr(ask_agent, "launch", no_terminal)
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(app, pilot)
        await pilot.press("C", *"x", "enter")
        await settle(app, pilot)
        assert system_clipboard[-1] == "cd /w && claude 'x'"
        assert any("on the clipboard" in n.message for n in app._notifications)


async def test_alacritty_refusing_says_why_and_gives_the_command(
    tmp_path, monkeypatch, system_clipboard
):
    def refused(cwd, prompt, settings):
        raise NoTerminal(
            "cd /w && claude 'x'", "Alacritty didn't open a window: IPC socket not found"
        )

    monkeypatch.setattr(ask_agent, "launch", refused)
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(app, pilot)
        await pilot.press("C", *"x", "enter")
        await settle(app, pilot)
        assert system_clipboard[-1] == "cd /w && claude 'x'"
        assert any(
            n.message.startswith(
                "Alacritty didn't open a window: IPC socket not found: the command"
            )
            for n in app._notifications
        )


async def test_alacritty_says_window_not_tab(tmp_path, monkeypatch):
    monkeypatch.setattr(
        ask_agent,
        "launch",
        lambda cwd, prompt, settings: ask_agent.Launched(["alacritty"], "window"),
    )
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(app, pilot)
        await pilot.press("C", *"x", "enter")
        await settle(app, pilot)
        assert any(
            n.message.startswith("Agent started in a new window") for n in app._notifications
        )


async def test_alacritty_tab_refused_points_to_accessibility(tmp_path, monkeypatch):
    monkeypatch.setattr(
        ask_agent,
        "launch",
        lambda cwd, prompt, settings: ask_agent.Launched(
            ["alacritty"], "window", "couldn't open a tab (not allowed to send keystrokes)"
        ),
    )
    app = make_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await settle(app, pilot)
        await pilot.press("C", *"x", "enter")
        await settle(app, pilot)
        assert any(
            "not allowed to send keystrokes" in n.message and "Accessibility" in n.message
            for n in app._notifications
        )
