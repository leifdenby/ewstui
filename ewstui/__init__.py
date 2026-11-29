"""
ewstui
======

A terminal (TUI) email + calendar client for Microsoft Exchange,
talking EWS directly via `exchangelib` — no IMAP, no CalDAV, no
local gateway process, no JVM.

Every screen renders live data fetched from Exchange on demand.
Nothing is cached to disk except, optionally, an OAuth2 refresh
token (auth-state, not mail-state).

Modules:
    config       CLI argument parsing / Config dataclass
    auth         Builds an authenticated exchangelib.Account
    ews_client   Thin wrappers over exchangelib for mail + calendar
    demo_backend In-memory fake backend for UI development/testing
    keymap       Vim-style key -> action bindings
    app          The Textual App (three-pane mail UI + calendar screen)
    widgets/     Individual Textual widgets
"""

from importlib.metadata import PackageNotFoundError, version

try:
    # Set at build time from the git tag (hatch-vcs): "0.2.0" on a tagged
    # release, "0.2.1.dev3+g1a2b3c4" between releases.
    __version__ = version("ewstui")
except PackageNotFoundError:  # running from a source tree that was never installed
    __version__ = "0.0.0+unknown"
