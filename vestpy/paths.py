"""Where recordings are written.

The first of these that is set:

1. `VESTPY_DATA_PATH` in the environment (a relative path is taken from the
   current folder);
2. `data_path` in `vestpy.toml` at the repo root (a relative path is taken from
   that file's folder). Copy `vestpy.example.toml` to start one; git ignores it;
3. `~/.vestpy`.

A config that can't be read as meant is refused, never skipped: falling back to
the default would split recordings across two folders without saying so.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_NAME = "vestpy.toml"


class ConfigError(ValueError):
    pass


def _configured(config: Path) -> Path | None:
    try:
        text = config.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        values: dict[str, object] = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{config} is not valid TOML: {e}") from e
    unknown = sorted(values.keys() - {"data_path"})
    if unknown:
        raise ConfigError(f"{config}: unknown setting {', '.join(unknown)} (the only one is data_path)")
    value = values.get("data_path")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{config}: data_path must be a non-empty string")
    return (config.parent / Path(value).expanduser()).resolve()


def data_path() -> Path:
    env = os.environ.get("VESTPY_DATA_PATH")
    if env:
        return Path(env).expanduser().resolve()
    # an installed copy has no checkout: its parent folder is site-packages
    in_checkout = (REPO_ROOT / "pyproject.toml").is_file()
    return (_configured(REPO_ROOT / CONFIG_NAME) if in_checkout else None) or Path.home() / ".vestpy"
