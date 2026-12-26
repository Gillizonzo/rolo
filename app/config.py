"""Settings from `.env` (SPEC §2; CLAUDE.md hard rule 8). The token is never hardcoded.

Only the `.env` file is read, not the process environment: a shell's `TZ` variable must not
silently change behaviour.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = PROJECT_ROOT / ".env"
MIN_TOKEN_LENGTH = 32
SUPPORTED_TZ = "America/New_York"
_KNOWN_KEYS = {"TOKEN", "DB_PATH", "TZ"}


class ConfigError(RuntimeError):
    """The .env file is missing or invalid. Messages never include the token."""


@dataclass(frozen=True, slots=True)
class Settings:
    token: str = field(repr=False)
    db_path: Path
    tz: str = SUPPORTED_TZ


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for lineno, raw_line in enumerate(path.read_text().splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not key:
            raise ConfigError(f"{path.name} line {lineno}: expected KEY=VALUE")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key] = value
    return values


def load_settings(env_file: Path = DEFAULT_ENV_FILE) -> Settings:
    if not env_file.is_file():
        raise ConfigError(f"{env_file} not found; copy .env.example to .env and fill it in")
    values = parse_env_file(env_file)

    unknown = sorted(set(values) - _KNOWN_KEYS)
    if unknown:
        raise ConfigError(f"unknown setting(s) in {env_file.name}: {', '.join(unknown)}")

    token = values.get("TOKEN", "")
    if len(token) < MIN_TOKEN_LENGTH:
        raise ConfigError(f"TOKEN must be at least {MIN_TOKEN_LENGTH} characters")

    tz = values.get("TZ", SUPPORTED_TZ)
    if tz != SUPPORTED_TZ:
        raise ConfigError(f"TZ must be {SUPPORTED_TZ}; other time zones aren't supported")

    db_path = Path(values.get("DB_PATH", "rolo.db")).expanduser()
    if not db_path.is_absolute():
        db_path = env_file.parent / db_path
    return Settings(token=token, db_path=db_path, tz=tz)
