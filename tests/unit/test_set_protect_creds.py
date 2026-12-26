"""`set-protect-creds` takes the password where no other program or user can read it."""

import fcntl
import io
import os
import pty
import select
import subprocess
import sys
import termios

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


@pytest.mark.parametrize("closed", [False, True], ids=["ctrl-d", "no-stdin"])
async def test_no_answer_at_the_prompt_exits_2(
    monkeypatch: pytest.MonkeyPatch, stored: list[tuple[str, str]], closed: bool
) -> None:
    _run_with(monkeypatch, _Terminal(), "--username", "admin")
    if closed:
        monkeypatch.setattr(cli.sys, "stdin", None)

    def ended(_prompt: str) -> str:
        raise EOFError

    monkeypatch.setattr("getpass.getpass", ended)
    with pytest.raises(SystemExit) as exited:
        await cli_main.main()
    assert exited.value.code == 2
    assert stored == []


async def test_the_argument_still_works(
    monkeypatch: pytest.MonkeyPatch, stored: list[tuple[str, str]]
) -> None:
    _run_with(monkeypatch, _Terminal(), "--username", "admin", "--password", "given")
    await cli_main.main()
    assert stored == [("admin", "given")]


@pytest.mark.parametrize(
    "arguments",
    [
        (),
        ("--username",),
        ("--username", "admin"),
    ],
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


async def test_a_flag_is_never_taken_for_the_username(
    monkeypatch: pytest.MonkeyPatch, stored: list[tuple[str, str]]
) -> None:
    _run_with(monkeypatch, io.StringIO("piped\n"), "--username", "--password", "given")
    with pytest.raises(SystemExit) as exited:
        await cli_main.main()
    assert exited.value.code == 2
    assert stored == []


def test_ctrl_c_at_the_prompt_ends_the_command_at_once() -> None:
    """Without waiting for Enter, and not as if it had stored something."""
    main_end, terminal = pty.openpty()
    program = (
        "import sys, asyncio, app.main as m\n"
        "m.configure_logging = lambda **_: None\n"
        "sys.argv = ['app.main', 'set-protect-creds', '--username', 'admin']\n"
        "asyncio.run(m.main())\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", program],
        stdin=terminal,
        stdout=terminal,
        stderr=terminal,
        start_new_session=True,
        preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),
    ) as command:
        os.close(terminal)
        said = b""
        while b"Protect password:" not in said:
            assert select.select([main_end], [], [], 30)[0], said
            said += os.read(main_end, 1024)
        os.write(main_end, b"\x03")
        try:
            assert command.wait(10) == 130
        finally:
            command.kill()
            os.close(main_end)
