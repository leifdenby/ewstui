"""
Hand an email to an LLM agent (by default Claude Code): the email, its
attachments and your instruction go into a folder, and the agent starts
in a new terminal tab with the instruction as its opening prompt.

Configured in the config file's ``[llm-agent]`` table::

    [llm-agent]
    workdir = "~/Notes"                    # where the agent session starts
    email_subdir = "emails/{date}-{slug}"  # where the email goes, inside workdir
    command = "claude"                     # the agent CLI; prompt is its last argument
    terminal = ""                          # own launcher, with {cwd} and {command} or {shell_command}

The agent acts on the mailbox through ewstui's own command line
(``ewstui draft`` and friends), so nothing is sent without you seeing it.
"""

from __future__ import annotations

import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath

from .export import _slug, message_text

DEFAULT_WORKDIR = Path("~/.local/state/ewstui/agent")
DEFAULT_EMAIL_SUBDIR = "emails/{date}-{slug}"
DEFAULT_COMMAND = "claude"
KEYS = ("workdir", "email_subdir", "command", "terminal")
PLACEHOLDERS = ("date", "time", "slug", "account")


class AgentConfigError(ValueError):
    """A bad [llm-agent] setting; the message names it."""


class NoTerminal(RuntimeError):
    """No known terminal to open a tab in, or opening it failed; `.command`
    is what to run by hand."""

    def __init__(
        self,
        command: str,
        reason: str = "couldn't tell which terminal this is to open a new tab in",
    ):
        super().__init__(reason)
        self.command = command


# Alacritty from the macOS app bundle, when the `alacritty` command isn't on PATH.
ALACRITTY_APP = Path("/Applications/Alacritty.app/Contents/MacOS/alacritty")
# Shells that take -l (login) and -i (interactive): they read the same
# startup files as a terminal tab does, so the agent CLI is on PATH.
LOGIN_SHELLS = ("zsh", "bash", "fish")


@dataclass
class AgentSettings:
    workdir: Path = field(default_factory=lambda: DEFAULT_WORKDIR.expanduser())
    email_subdir: str = DEFAULT_EMAIL_SUBDIR
    command: str = DEFAULT_COMMAND
    terminal: str = ""


def parse_settings(table: dict) -> AgentSettings:
    """The [llm-agent] table (plain dict) as AgentSettings, checked."""
    unknown = set(table) - set(KEYS)
    if unknown:
        raise AgentConfigError(
            f"Unknown setting(s) in [llm-agent]: {', '.join(sorted(unknown))}. "
            f"Allowed: {', '.join(KEYS)}"
        )
    for key in KEYS:
        if key in table and not isinstance(table[key], str):
            raise AgentConfigError(f"[llm-agent] {key} must be a string")
    settings = AgentSettings()
    if table.get("workdir"):
        settings.workdir = Path(os.path.expandvars(table["workdir"])).expanduser()
    if table.get("email_subdir"):
        settings.email_subdir = table["email_subdir"]
    sub = PurePosixPath(settings.email_subdir.replace("\\", "/"))
    if sub.is_absolute() or settings.email_subdir.startswith("~") or ".." in sub.parts:
        raise AgentConfigError(
            f"[llm-agent] email_subdir must be a folder inside workdir, not {settings.email_subdir!r}"
        )
    names = set(re.findall(r"{(\w*)}", settings.email_subdir))
    if names - set(PLACEHOLDERS):
        raise AgentConfigError(
            f"[llm-agent] email_subdir: unknown placeholder(s) "
            f"{', '.join('{' + n + '}' for n in sorted(names - set(PLACEHOLDERS)))}; "
            f"use {', '.join('{' + p + '}' for p in PLACEHOLDERS)}"
        )
    if table.get("command"):
        settings.command = table["command"]
    settings.terminal = table.get("terminal", "") or ""
    return settings


def task_folder(
    settings: AgentSettings, subject: str, now: datetime, account: str | None = None
) -> Path:
    """A new folder for this email under workdir (not created yet): a
    folder that's already there gets -2, -3, ... appended."""
    sub = settings.email_subdir.format(
        date=now.strftime("%Y-%m-%d"),
        time=now.strftime("%H%M"),
        slug=_slug(subject),
        account=account or "default",
    )
    folder = settings.workdir / sub
    candidate, n = folder, 2
    while candidate.exists():
        candidate = folder.with_name(f"{folder.name}-{n}")
        n += 1
    return candidate


def write_email(folder: Path, detail, attachment_names: list[str]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "email.md"
    path.write_text(message_text(detail, attachment_names))
    return path


def ewstui_command(account: str | None) -> str:
    """How the agent should run ewstui: this very executable (a plain
    `ewstui` may not be on its PATH), with the account in use."""
    exe = Path(sys.argv[0]).resolve() if sys.argv and sys.argv[0] else None
    cmd = (
        shlex.quote(str(exe))
        if exe and exe.exists() and exe.name.startswith("ewstui")
        else f"{shlex.quote(sys.executable)} -m ewstui"
    )
    return f"{cmd} --account {shlex.quote(account)}" if account else cmd


def build_prompt(
    instruction: str, email_path: Path, detail, attachments: list[Path], ewstui: str
) -> str:
    message_id = detail.internet_message_id or "(none)"
    files = "\n".join(f"- {p}" for p in attachments) or "- (none)"
    return f"""I'm handing you an email from my Exchange mailbox to work on.

The email (headers, then its text): {email_path}
Its Message-ID: {message_id}
Its attachments, downloaded next to it:
{files}

What I'd like you to do:
{instruction.strip()}

You can act on my mailbox with ewstui's command line, `{ewstui}`:
- `{ewstui} draft FILE.md` saves an email written in Markdown to my Drafts. For a reply,
  start the file with a header block:
      ---
      in-reply-to: {message_id}
      ---
  (`reply-all: yes`, `to:`, `cc:`, `subject:`, `attach:` also work; see `{ewstui} draft -h`).
  Save to Drafts so I can check it; only add --send if I asked you to send it.
- `{ewstui} calendar` lists my calendar, `{ewstui} search` searches my mailbox,
  `{ewstui} contacts` looks people up; each has -h.
- `{ewstui} calendar add` adds an event to my calendar (see its -h; try --dry-run first).
  Only add --send-invites if I asked you to invite people.
- `{ewstui} folders` lists my mail folders, and `{ewstui} folders --create PATH` creates one
  (with any missing parent folders), e.g. `{ewstui} folders --create "Projects/New project"`.
- `{ewstui} move --message ID [--message ID ...] --to PATH` files emails (by the Message-ID
  `{ewstui} search` prints) into a folder, from wherever they are; `--thread` moves the
  rest of each conversation too, `--create` creates the folder first. Try --dry-run first,
  and only file emails if I asked you to.
"""


def _terminal_argv(cwd: Path, command: list[str], settings: AgentSettings, env) -> list[str] | None:
    """The command that opens a new tab running `command` in `cwd`, for
    the terminal ewstui runs in; None if it can't tell which."""
    shell_line = f"cd {shlex.quote(str(cwd))} && {shlex.join(command)}"
    if settings.terminal:
        # {command}: the agent's argv, as separate words (no quoting to get
        # wrong). {shell_command}: one word, a shell line with the cd, for
        # launchers that take a command string (e.g. bash -c {shell_command}).
        argv = []
        for part in shlex.split(settings.terminal):
            if part == "{command}":
                argv.extend(command)
            else:
                argv.append(part.replace("{cwd}", str(cwd)).replace("{shell_command}", shell_line))
        return argv
    if env.get("TMUX") and shutil.which("tmux"):
        return ["tmux", "new-window", "-c", str(cwd), "--", *command]
    if env.get("GNOME_TERMINAL_SCREEN") and shutil.which("gnome-terminal"):
        return ["gnome-terminal", "--tab", f"--working-directory={cwd}", "--", *command]
    if env.get("KITTY_WINDOW_ID") and shutil.which("kitty"):
        return ["kitty", "@", "launch", "--type=tab", f"--cwd={cwd}", *command]
    if env.get("WEZTERM_PANE") and shutil.which("wezterm"):
        return ["wezterm", "cli", "spawn", "--cwd", str(cwd), "--", *command]
    if (
        env.get("ALACRITTY_SOCKET")
        or env.get("ALACRITTY_WINDOW_ID")
        or env.get("TERM") == "alacritty"
    ):
        alacritty = find_alacritty()
        if alacritty:
            return build_alacritty_argv(alacritty, cwd, shell_line, env.get("SHELL") or "/bin/sh")
    program = env.get("TERM_PROGRAM", "")
    if program == "iTerm.app":
        script = (
            'tell application "iTerm2" to tell current window\n'
            "  create tab with default profile\n"
            f"  tell current session to write text {_applescript_string(shell_line)}\n"
            "end tell"
        )
        return ["osascript", "-e", script]
    if program == "Apple_Terminal":
        script = f'tell application "Terminal"\n  activate\n  do script {_applescript_string(shell_line)}\nend tell'
        return ["osascript", "-e", script]
    return None


def find_alacritty() -> str | None:
    """Find the alacritty command: on PATH, or inside the macOS app bundle.

    Returns
    -------
    str or None
        Its path, or None if it isn't installed in either place.
    """
    found = shutil.which("alacritty")
    if found:
        return found
    return str(ALACRITTY_APP) if ALACRITTY_APP.exists() else None


def build_alacritty_argv(alacritty: str, cwd: Path, shell_line: str, shell: str) -> list[str]:
    """Build the command that opens a new Alacritty window running the agent.

    Alacritty can't be asked for a tab from outside (its tabs, on macOS
    only, are a key binding: see `launch_alacritty_tab`), so this is a new
    window of the running Alacritty (`alacritty msg create-window`, over
    its IPC socket). The agent runs in your shell as a login + interactive
    shell, so the startup files that put the agent CLI on PATH (e.g.
    ~/.zshrc) are read; when the agent exits, the window stays open with a
    shell in that folder.

    Parameters
    ----------
    alacritty : str
        Path of the alacritty command.
    cwd : Path
        Folder to start in.
    shell_line : str
        The shell line that cds there and runs the agent.
    shell : str
        Your shell ($SHELL).

    Returns
    -------
    list[str]
        The argv to run.
    """
    flags = ["-l", "-i"] if Path(shell).name in LOGIN_SHELLS else []
    after = f"exec {shlex.quote(shell)}" + (" -l" if flags else "")
    return [
        alacritty,
        "msg",
        "create-window",
        "--working-directory",
        str(cwd),
        "-e",
        shell,
        *flags,
        "-c",
        f"{shell_line}; {after}",
    ]


def _applescript_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


@dataclass
class Launched:
    """How the agent was started.

    Attributes
    ----------
    argv : list[str]
        The launcher's command.
    where : str
        "tab" or "window".
    note : str
        Why it's a window when a tab was tried ("" otherwise).
    """

    argv: list[str]
    where: str = "tab"
    note: str = ""


def write_start_script(cwd: Path, command: list[str], tmp_dir: Path = Path("/tmp")) -> Path:
    """Write a one-off script that starts the agent, for a shell to `source`.

    It deletes itself first, then cds to `cwd` and runs `command`, so
    only its short path needs typing (the prompt is long and has
    newlines). Run in your own shell, the agent CLI is on your PATH, and
    you're left at a shell in `cwd` when the agent exits.

    Parameters
    ----------
    cwd : Path
        Folder to start in.
    command : list[str]
        The agent's argv (prompt last).
    tmp_dir : Path
        Where to put the script.

    Returns
    -------
    Path
        The script, readable by you only. Its name is letters, digits and
        dashes, so it types the same on any keyboard layout.
    """
    path = tmp_dir / f"ewstui-agent-{secrets.token_hex(6)}.sh"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(
            f"rm -f -- {shlex.quote(str(path))}\ncd {shlex.quote(str(cwd))} && {shlex.join(command)}\n"
        )
    return path


def build_alacritty_tab_script(typed: str) -> str:
    """Build the AppleScript that opens a new Alacritty tab and types `typed`.

    It presses Cmd+T in Alacritty (its "new tab" key on macOS) and types
    only once the new tab is in front, so the keys can't land in ewstui's
    own tab instead; after 3 seconds without one it gives up with an
    error. A new tab is told by the front window's title changing (to
    the new shell's): System Events lists only the tab showing in each
    window, so the window count doesn't change.

    Parameters
    ----------
    typed : str
        The line to type in the new tab (Return is pressed after it).

    Returns
    -------
    str
        The script, for `osascript -e`.
    """
    return "\n".join(
        [
            'tell application "System Events" to tell process "Alacritty"',
            "  set frontmost to true",
            "  set titleBefore to name of front window",
            '  keystroke "t" using command down',
            "  set waited to 0",
            "  repeat while (name of front window) is titleBefore",
            '    if waited > 30 then error "no new tab appeared after Cmd+T"',
            "    delay 0.1",
            "    set waited to waited + 1",
            "  end repeat",
            "  delay 0.3",
            f"  keystroke {_applescript_string(typed)}",
            "  key code 36",
            "end tell",
        ]
    )


def launch_alacritty_tab(
    cwd: Path, command: list[str], run=subprocess.run, tmp_dir: Path = Path("/tmp")
) -> str:
    """Open a new Alacritty tab (macOS) and start the agent in it.

    Parameters
    ----------
    cwd : Path
        Folder to start in.
    command : list[str]
        The agent's argv.
    run : callable
        subprocess.run (replaced in tests).
    tmp_dir : Path
        Where the one-off start script goes.

    Returns
    -------
    str
        "" if the tab opened, otherwise why not (e.g. macOS doesn't let
        Alacritty send keystrokes yet).
    """
    script = write_start_script(cwd, command, tmp_dir)
    # A leading space keeps it out of the shell history (with HIST_IGNORE_SPACE).
    argv = ["osascript", "-e", build_alacritty_tab_script(f" source {script}")]
    try:
        result = run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        script.unlink(missing_ok=True)
        return str(e)
    if result.returncode != 0:
        script.unlink(missing_ok=True)
        return (result.stderr or result.stdout or "").strip() or f"exit code {result.returncode}"
    return ""


def launch(
    cwd: Path,
    prompt: str,
    settings: AgentSettings,
    env=None,
    popen=subprocess.Popen,
    run=subprocess.run,
    platform: str = sys.platform,
    tmp_dir: Path = Path("/tmp"),
) -> Launched:
    """Start the agent with `prompt` in a new tab of this terminal, in
    `cwd`. Raises NoTerminal (with the command to run by hand) if there's
    no terminal it knows, or if Alacritty refused to open a window.

    Most launchers are started and left to it (`popen`). In Alacritty on
    macOS it's a new tab via Cmd+T (`launch_alacritty_tab`), falling back
    to a new window if macOS won't let it press keys; elsewhere Alacritty
    gets a new window (`alacritty msg`). Those answer at once, so they're
    waited for (`run`): a failure is reported instead of nothing
    happening.

    Returns
    -------
    Launched
        The command used, and whether it's a tab or a window.
    """
    env = os.environ if env is None else env
    command = [*shlex.split(settings.command), prompt]
    manual = f"cd {shlex.quote(str(cwd))} && {shlex.join(command)}"
    argv = _terminal_argv(cwd, command, settings, env)
    if argv is None:
        raise NoTerminal(manual)
    if not settings.terminal and argv[1:3] == ["msg", "create-window"]:
        note = ""
        if platform == "darwin":
            why = launch_alacritty_tab(cwd, command, run, tmp_dir)
            if not why:
                return Launched(["osascript"], "tab")
            note = f"couldn't open a tab ({why})"
        try:
            result = run(
                argv,
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise NoTerminal(manual, f"Alacritty didn't open a window: {e}") from e
        if result.returncode != 0:
            why = (result.stderr or result.stdout or "").strip() or f"exit code {result.returncode}"
            raise NoTerminal(manual, f"Alacritty didn't open a window: {why}")
        return Launched(argv, "window", note)
    popen(
        argv,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return Launched(argv)
