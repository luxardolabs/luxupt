"""`set-protect-creds` takes the password where no other program or user can read it."""

import io

import pytest

import app.cli.commands as cli
import app.main as cli_main


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    kept: list[tuple[str, str]] = []

    async def store(username: str, password: str) -> None:
        kept.append((username, password))

    monkeypatch.setattr(cli, "set_protect_creds", store)
    monkeypatch.setattr(cli_main, "configure_logging", lambda **_kw: None)
    return kept


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def _run_with(
    monkeypatch: pytest.MonkeyPatch, stdin: io.StringIO, *arguments: str
) -> None:
    monkeypatch.setattr(cli.sys, "argv", ["app.main", "set-protect-creds", *arguments])
    monkeypatch.setattr(cli.sys, "stdin", stdin)


async def test_a_piped_password_is_stored_whole(
    monkeypatch: pytest.MonkeyPatch, stored: list[tuple[str, str]]
) -> None:
    _run_with(monkeypatch, io.StringIO(" p@ss word \n"), "--username", "admin")
    await cli_main.main()
    assert stored == [("admin", " p@ss word ")]


async def test_a_terminal_is_asked_unseen(
    monkeypatch: pytest.MonkeyPatch, stored: list[tuple[str, str]]
) -> None:
    _run_with(monkeypatch, _Terminal(), "--username=admin")
    monkeypatch.setattr("getpass.getpass", lambda _prompt: "typed")
    await cli_main.main()
    assert stored == [("admin", "typed")]


async def test_the_argument_still_works(
    monkeypatch: pytest.MonkeyPatch, stored: list[tuple[str, str]]
) -> None:
    _run_with(monkeypatch, _Terminal(), "--username", "admin", "--password", "given")
    await cli_main.main()
    assert stored == [("admin", "given")]


@pytest.mark.parametrize(
    "arguments",
    [(), ("--username",), ("--username", "admin")],
    ids=["nothing", "no-value", "empty-password"],
)
async def test_an_unusable_call_exits_2(
    monkeypatch: pytest.MonkeyPatch,
    stored: list[tuple[str, str]],
    arguments: tuple[str, ...],
) -> None:
    _run_with(monkeypatch, io.StringIO(""), *arguments)
    with pytest.raises(SystemExit) as exited:
        await cli_main.main()
    assert exited.value.code == 2
    assert stored == []
