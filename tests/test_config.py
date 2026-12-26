from __future__ import annotations

from pathlib import Path

import pytest

from app.config import ConfigError, Settings, load_settings

GOOD_TOKEN = "x" * 32


def write_env(tmp_path: Path, text: str) -> Path:
    path = tmp_path / ".env"
    path.write_text(text)
    return path


def test_loads_settings(tmp_path: Path) -> None:
    env = write_env(
        tmp_path,
        f"# comment\n\nTOKEN={GOOD_TOKEN}\nDB_PATH=data/rolo.db\nTZ=America/New_York\n",
    )
    settings = load_settings(env)
    assert settings.token == GOOD_TOKEN
    assert settings.db_path == tmp_path / "data" / "rolo.db"
    assert settings.tz == "America/New_York"


def test_quotes_are_stripped_and_absolute_paths_kept(tmp_path: Path) -> None:
    env = write_env(tmp_path, f'TOKEN="{GOOD_TOKEN}"\nDB_PATH=/var/rolo/tasks.db\n')
    settings = load_settings(env)
    assert settings.token == GOOD_TOKEN
    assert settings.db_path == Path("/var/rolo/tasks.db")


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_settings(tmp_path / ".env")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("DB_PATH=rolo.db\n", "TOKEN"),
        ("TOKEN=short\n", "TOKEN"),
        (f"TOKEN={GOOD_TOKEN}\nTZ=UTC\n", "TZ"),
        (f"TOKEN={GOOD_TOKEN}\nTOKN=typo\n", "unknown"),
        (f"TOKEN={GOOD_TOKEN}\nnot a setting\n", "line 2"),
    ],
)
def test_invalid_settings_raise(tmp_path: Path, text: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        load_settings(write_env(tmp_path, text))


def test_errors_never_reveal_the_token(tmp_path: Path) -> None:
    secret = "s3cret-but-too-short"
    with pytest.raises(ConfigError) as excinfo:
        load_settings(write_env(tmp_path, f"TOKEN={secret}\n"))
    assert secret not in str(excinfo.value)


def test_token_is_hidden_from_repr(tmp_path: Path) -> None:
    settings = Settings(token=GOOD_TOKEN, db_path=tmp_path / "x.db")
    assert GOOD_TOKEN not in repr(settings)


def test_shell_environment_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setenv("TOKEN", "y" * 40)
    settings = load_settings(write_env(tmp_path, f"TOKEN={GOOD_TOKEN}\n"))
    assert settings.token == GOOD_TOKEN
    assert settings.tz == "America/New_York"
