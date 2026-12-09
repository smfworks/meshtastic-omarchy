"""mtx configuration (TOML at ``$XDG_CONFIG_HOME/mtx/config.toml``)."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import tomli_w

from mtx.radio.lora import PUBLIC_CHANNEL_NAMES

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class ConfigError(ValueError):
    pass


NODE_ID_RE = re.compile(r"^![0-9a-f]{8}$")
TCP_DEFAULT_PORT = 4403


@dataclass(frozen=True)
class RadioConfig:
    # "auto" (USB serial, found by a Meshtastic handshake), a serial path such
    # as "/dev/ttyUSB0", "tcp:<host>[:4403]" for a WiFi/Ethernet node or
    # meshtasticd, or "ble:<name or address>" (experimental). A comma-separated list is tried in
    # order, first one that answers wins: "auto, tcp:127.0.0.1:4403" = a USB serial radio if one
    # is plugged in, else meshtasticd (e.g. a CH341 MeshStick).
    port: str = "auto"
    # Serial devices never probed by "auto", e.g. a radio running other firmware.
    ignore_ports: tuple[str, ...] = ()
    connect_timeout_s: float = 60.0
    request_timeout_s: float = 60.0
    sync_clock: bool = True
    stats_interval_s: int = 60
    # Highest TX power the connected radio can actually put out, in dBm (0 = unknown). The node
    # only reports its setting; e.g. the MeshStick 1262 caps at 22 (SX126X_MAX_POWER in its
    # meshtasticd board file) while the setting reads 30.
    tx_power_cap_dbm: int = 0


@dataclass(frozen=True)
class WebConfig:
    host: str = "127.0.0.1"
    port: int = 8775


@dataclass(frozen=True)
class AIConfig:
    assist_enabled: bool = True
    endpoint: str = "http://127.0.0.1:8080/v1/chat/completions"
    model: str = "local"
    timeout_s: float = 25.0
    max_tokens: int = 256
    gpu_temp_limit_c: float = 85.0
    min_mem_available_gb: float = 12.4


@dataclass(frozen=True)
class BotConfig:
    enabled: bool = False
    trigger: str = "@ai"
    tag: str = "[ai]"
    allow_contacts: tuple[str, ...] = ()  # node ids, e.g. "!a1b2c3d4"
    allow_channels: tuple[str, ...] = ()  # secondary channel names; never the primary or a public one
    per_sender_limit: int = 3
    per_sender_window_s: int = 600
    per_channel_limit: int = 6
    per_channel_window_s: int = 3600
    global_limit: int = 12
    global_window_s: int = 3600
    airtime_fraction: float = 0.01
    max_reply_bytes: int = 120
    auto_disable_after_errors: int = 3


FLASH_BAUDS = (115200, 230400, 460800, 921600)


@dataclass(frozen=True)
class FlashConfig:
    # Firmware library; "" means $XDG_DATA_HOME/mtx/firmware. "~" is expanded.
    library_dir: str = ""
    baud: int = 460800
    # Serial devices the Flash page will never open (detect, back up or flash), e.g. a
    # companion radio you rely on. Use the /dev/serial/by-id/ path.
    protected_ports: tuple[str, ...] = ()

    def library_path(self, default: Path) -> Path:
        return Path(os.path.expanduser(self.library_dir)) if self.library_dir else default


@dataclass(frozen=True)
class Config:
    radio: RadioConfig = field(default_factory=RadioConfig)
    web: WebConfig = field(default_factory=WebConfig)
    ai: AIConfig = field(default_factory=AIConfig)
    bot: BotConfig = field(default_factory=BotConfig)
    flash: FlashConfig = field(default_factory=FlashConfig)

    def validate(self) -> Config:
        if self.web.host not in LOOPBACK_HOSTS:
            raise ConfigError("web.host must be a loopback address; mtx never listens on the network")
        parse_targets(self.radio.port)
        parts = urlsplit(self.ai.endpoint)
        if parts.scheme != "http" or parts.hostname not in LOOPBACK_HOSTS:
            raise ConfigError("ai.endpoint must be plain http on 127.0.0.1 (local model only)")
        for name in self.bot.allow_channels:
            if name.strip().lower() in PUBLIC_CHANNEL_NAMES:
                raise ConfigError(
                    f"{name!r} is a public or default-mesh channel name and can never be on the bot allowlist"
                )
        for ident in self.bot.allow_contacts:
            if not NODE_ID_RE.match(ident):
                raise ConfigError(f"bot.allow_contacts entry {ident!r} must be a node id like !a1b2c3d4")
        if not self.bot.tag:
            raise ConfigError("bot.tag cannot be empty")
        if not 0 < self.bot.airtime_fraction <= 0.01:
            raise ConfigError("bot.airtime_fraction must be in (0, 0.01]")
        if not 16 <= self.bot.max_reply_bytes <= 140:
            raise ConfigError("bot.max_reply_bytes must be between 16 and 140")
        if self.flash.library_dir and not os.path.isabs(os.path.expanduser(self.flash.library_dir)):
            raise ConfigError("flash.library_dir must be an absolute path (or start with ~/)")
        if self.flash.baud not in FLASH_BAUDS:
            raise ConfigError(f"flash.baud must be one of {', '.join(map(str, FLASH_BAUDS))}")
        if not 0 <= self.radio.tx_power_cap_dbm <= 40:
            raise ConfigError("radio.tx_power_cap_dbm must be between 0 (unknown) and 40")
        for port in self.flash.protected_ports:
            if not port.startswith("/dev/"):
                raise ConfigError(f"flash.protected_ports entry {port!r} must be a /dev/ path")
        return self

    def to_dict(self) -> dict[str, Any]:
        raw = asdict(self)
        raw["bot"]["allow_contacts"] = list(self.bot.allow_contacts)
        raw["bot"]["allow_channels"] = list(self.bot.allow_channels)
        raw["radio"]["ignore_ports"] = list(self.radio.ignore_ports)
        raw["flash"]["protected_ports"] = list(self.flash.protected_ports)
        return raw


def _section(cls: type, raw: dict[str, Any], name: str) -> Any:
    known = {f.name for f in fields(cls)}
    unknown = set(raw) - known
    if unknown:
        raise ConfigError(f"unknown keys in [{name}]: {', '.join(sorted(unknown))}")
    values = {k: tuple(v) if isinstance(v, list) else v for k, v in raw.items()}
    return cls(**values)


def from_dict(raw: dict[str, Any]) -> Config:
    unknown = set(raw) - {"radio", "web", "ai", "bot", "flash"}
    if unknown:
        raise ConfigError(f"unknown sections: {', '.join(sorted(unknown))}")
    return Config(
        radio=_section(RadioConfig, raw.get("radio", {}), "radio"),
        web=_section(WebConfig, raw.get("web", {}), "web"),
        ai=_section(AIConfig, raw.get("ai", {}), "ai"),
        bot=_section(BotConfig, raw.get("bot", {}), "bot"),
        flash=_section(FlashConfig, raw.get("flash", {}), "flash"),
    ).validate()


def load(path: Path) -> Config:
    if not path.exists():
        return Config().validate()
    with path.open("rb") as fh:
        return from_dict(tomllib.load(fh))


def save(path: Path, config: Config) -> None:
    config.validate()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("wb") as fh:
        tomli_w.dump(config.to_dict(), fh)
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def with_bot(config: Config, **changes: Any) -> Config:
    return replace(config, bot=replace(config.bot, **changes)).validate()


@dataclass(frozen=True)
class Target:
    kind: str  # "serial", "tcp" or "ble"
    address: str  # device path, host, or BLE name/address ("" means auto)
    port: int = 0

    def describe(self) -> str:
        if self.kind == "tcp":
            return f"tcp {self.address}:{self.port}"
        if self.kind == "ble":
            return f"ble {self.address or 'auto'}"
        return f"serial {self.address or 'auto'}"


_HOST_RE = re.compile(
    r"^(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(?:\.[A-Za-z0-9-]{1,63})*$|^[0-9.]+$|^\[[0-9a-fA-F:]+\]$"
)


def parse_target(port: str) -> Target:
    """Parse ``radio.port``."""
    value = port.strip()
    if value in ("", "auto"):
        return Target("serial", "")
    if value.startswith("tcp:"):
        rest = value[4:]
        host, sep, num = rest.rpartition(":") if not rest.endswith("]") else (rest, "", "")
        if not sep:
            host, num = rest, str(TCP_DEFAULT_PORT)
        if not host or not _HOST_RE.match(host) or not num.isdigit() or not 0 < int(num) < 65536:
            raise ConfigError(f"radio.port {port!r}: use tcp:<host> or tcp:<host>:<port>")
        return Target("tcp", host.strip("[]"), int(num))
    if value.startswith("ble:"):
        name = value[4:].strip()
        if not name or len(name) > 64 or any(c in name for c in "\n\r\t"):
            raise ConfigError(f"radio.port {port!r}: use ble:<device name or address>")
        return Target("ble", name)
    if value.startswith("/dev/"):
        return Target("serial", value)
    raise ConfigError(f"radio.port {port!r}: use auto, /dev/<device>, tcp:<host>[:port] or ble:<name>")


MAX_TARGETS = 4


def parse_targets(port: str) -> list[Target]:
    """Parse ``radio.port``: one target, or several separated by commas, tried in order."""
    parts = [p.strip() for p in port.split(",")] if "," in port else [port]
    if len(parts) > MAX_TARGETS:
        raise ConfigError(f"radio.port {port!r}: at most {MAX_TARGETS} targets")
    targets = [parse_target(p) for p in parts]
    if len(set(targets)) != len(targets):
        raise ConfigError(f"radio.port {port!r}: the same target is listed twice")
    return targets


UART_TAGS = (
    "CP210",
    "CH34",
    "CH9102",
    "USB_JTAG",
    "Espressif",
    "Heltec",
    "RAK",
    "Silicon_Labs",
    "Seeed",
    "LilyGO",
)


def list_candidate_ports() -> list[str]:
    """USB serial device paths that might be a Meshtastic radio, preferred first."""
    found: list[str] = []
    by_id = Path("/dev/serial/by-id")
    if by_id.is_dir():
        links = sorted(by_id.iterdir())
        preferred = [link for link in links if any(tag in link.name for tag in UART_TAGS)]
        found.extend(str(link) for link in (preferred or links))
    if not found:
        for pattern in ("ttyUSB*", "ttyACM*"):
            found.extend(str(path) for path in sorted(Path("/dev").glob(pattern)))
    seen: set[str] = set()
    unique: list[str] = []
    for path in found:
        if path not in seen:
            seen.add(path)
            unique.append(path)
    return unique
