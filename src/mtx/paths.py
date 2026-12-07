"""XDG locations used by the daemon, CLI and installer."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _xdg(var: str, default: str) -> Path:
    value = os.environ.get(var, "").strip()
    if value and os.path.isabs(value):
        return Path(value)
    return Path.home() / default


@dataclass(frozen=True)
class Paths:
    config_dir: Path
    data_dir: Path
    state_dir: Path

    @property
    def config_file(self) -> Path:
        return self.config_dir / "config.toml"

    @property
    def db_file(self) -> Path:
        return self.data_dir / "mtx.sqlite3"

    @property
    def token_file(self) -> Path:
        return self.state_dir / "api-token"

    @property
    def endpoint_file(self) -> Path:
        return self.state_dir / "endpoint"

    @property
    def firmware_dir(self) -> Path:
        return self.data_dir / "firmware"

    @property
    def maps_dir(self) -> Path:
        return self.data_dir / "maps"

    def ensure(self) -> None:
        for path in (self.config_dir, self.data_dir, self.state_dir, self.maps_dir):
            path.mkdir(parents=True, exist_ok=True)
            os.chmod(path, 0o700)


def default_paths() -> Paths:
    return Paths(
        config_dir=_xdg("XDG_CONFIG_HOME", ".config") / "mtx",
        data_dir=_xdg("XDG_DATA_HOME", ".local/share") / "mtx",
        state_dir=_xdg("XDG_STATE_HOME", ".local/state") / "mtx",
    )
