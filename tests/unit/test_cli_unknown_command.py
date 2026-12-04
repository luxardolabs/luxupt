"""An unknown CLI mode is an error the shell sees: `python -m app.main <typo>` exits 2.

It used to log "Unknown command" and exit 0, so a documented mode that did not exist (`validate`)
looked like it had run.
"""

import pytest

import app.main as cli_main
from app.cli.commands import handle_cli_command


async def test_an_unknown_command_is_not_handled() -> None:
    assert await handle_cli_command("validate") is False


async def test_an_unknown_command_exits_2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_main.sys, "argv", ["app.main", "validate"])
    monkeypatch.setattr(cli_main, "configure_logging", lambda **_kw: None)

    with pytest.raises(SystemExit) as exited:
        await cli_main.main()

    assert exited.value.code == 2


async def test_help_is_handled() -> None:
    assert await handle_cli_command("help") is True
