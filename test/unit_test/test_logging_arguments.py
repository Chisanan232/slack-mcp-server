"""Unit tests for the shared logging command line arguments."""

import argparse
from typing import Generator

import pytest

from slack_mcp import settings as settings_mod
from slack_mcp.logging.config import add_logging_arguments


@pytest.fixture(autouse=True)
def reset_settings(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """Use default settings, independent of any local .env file."""
    settings_mod._settings = None
    monkeypatch.setenv("MCP_NO_ENV_FILE", "true")
    yield
    settings_mod._settings = None


def test_help_renders_with_percent_style_default_log_format(capsys: pytest.CaptureFixture[str]) -> None:
    """The default log format contains %(asctime)s; ``--help`` must still print and exit 0."""
    parser = argparse.ArgumentParser(prog="demo")
    add_logging_arguments(parser)

    with pytest.raises(SystemExit) as exit_info:
        parser.parse_args(["--help"])

    assert exit_info.value.code == 0
    assert "%(asctime)s" in capsys.readouterr().out
