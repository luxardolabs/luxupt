"""The kept session secret: made once, private to the app's user, replaced only when unusable."""

import stat
from pathlib import Path

import pytest

from app.core import config, session_secret
from app.core.session_secret import KEPT_IN, device_secret


@pytest.fixture(autouse=True)
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("DATABASE_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(config, "WEB_SESSION_SECRET", "")
    monkeypatch.setattr(session_secret, "_unsaved", [])
    return tmp_path / "data"


def test_it_is_made_once_and_only_its_owner_reads_it(folder: Path) -> None:
    first = session_secret.session_secret()

    assert len(first) >= 32
    assert session_secret.session_secret() == first
    assert (folder / KEPT_IN).read_text() == first
    assert stat.S_IMODE((folder / KEPT_IN).stat().st_mode) == 0o600


def test_a_set_secret_is_used_and_nothing_is_written(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "WEB_SESSION_SECRET", "s" * 40)

    assert session_secret.session_secret() == "s" * 40
    assert not folder.exists()


def test_a_file_cut_short_is_replaced(folder: Path) -> None:
    folder.mkdir()
    (folder / KEPT_IN).write_text("")

    made = session_secret.session_secret()

    assert len(made) >= 32
    assert session_secret.session_secret() == made


def test_a_folder_that_cannot_be_written_still_gives_one_secret(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder.parent.joinpath("data").write_text("a file, not a folder")

    assert session_secret.session_secret() == session_secret.session_secret()


def test_a_short_secret_signs_sessions_and_never_device_cookies(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "WEB_SESSION_SECRET", "my-own-secret")

    assert session_secret.session_secret() == "my-own-secret"
    assert device_secret() == (folder / KEPT_IN).read_text()


def test_the_published_placeholder_signs_nothing(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    published = "changeme-generate-with-token_urlsafe-32"
    monkeypatch.setattr(config, "WEB_SESSION_SECRET", published)

    kept = session_secret.session_secret()

    assert kept == device_secret() == (folder / KEPT_IN).read_text()
    assert kept != published
