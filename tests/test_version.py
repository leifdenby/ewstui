"""The version comes from the git tag (hatch-vcs), via the package metadata."""

from __future__ import annotations

import logging
import re
from importlib.metadata import version

import pytest

import ewstui
from ewstui import __main__ as entry
from ewstui.config import build_arg_parser


def test_version_is_the_installed_package_version() -> None:
    """``ewstui.__version__`` is what the build wrote from the git tag."""
    assert ewstui.__version__ == version("ewstui")
    assert re.match(r"\d+\.\d+", ewstui.__version__)


def test_dash_dash_version_prints_it(capsys: pytest.CaptureFixture[str]) -> None:
    """``ewstui --version`` prints the version and exits."""
    with pytest.raises(SystemExit) as stop:
        build_arg_parser().parse_args(["--version"])
    assert stop.value.code == 0
    assert capsys.readouterr().out.strip() == f"ewstui {ewstui.__version__}"


def test_the_version_is_logged_at_startup(tmp_path, caplog: pytest.LogCaptureFixture) -> None:
    """The log file starts with the version, to tell which ewstui wrote it."""
    from ewstui.config import config_from_args

    cfg = config_from_args(["--demo", "--log-file", str(tmp_path / "ewstui.log")])
    with caplog.at_level(logging.INFO, logger="ewstui"):
        entry._setup_logging(cfg)
    assert f"ewstui {ewstui.__version__}" in caplog.messages
