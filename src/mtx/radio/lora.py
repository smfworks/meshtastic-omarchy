"""Meshtastic LoRa facts: modem presets, preset channel names and the
well-known channel keys that make a channel readable by anyone."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Preset:
    sf: int
    bw_khz: float
    cr: int  # denominator: 5 means 4/5
    display: str  # the name the firmware gives an unnamed primary channel


# From the Meshtastic firmware's modem preset table.
PRESETS: dict[str, Preset] = {
    "LONG_FAST": Preset(11, 250.0, 5, "LongFast"),
    "LONG_SLOW": Preset(12, 125.0, 8, "LongSlow"),
    "LONG_MODERATE": Preset(11, 125.0, 8, "LongMod"),
    "VERY_LONG_SLOW": Preset(12, 62.5, 8, "VLongSlow"),
    "MEDIUM_SLOW": Preset(10, 250.0, 5, "MediumSlow"),
    "MEDIUM_FAST": Preset(9, 250.0, 5, "MediumFast"),
    "SHORT_SLOW": Preset(8, 250.0, 5, "ShortSlow"),
    "SHORT_FAST": Preset(7, 250.0, 5, "ShortFast"),
    "SHORT_TURBO": Preset(7, 500.0, 5, "ShortTurbo"),
    "LONG_TURBO": Preset(11, 500.0, 5, "LongTurbo"),
}

# Channel names that mean "the default public mesh" whatever key they use.
PUBLIC_CHANNEL_NAMES = frozenset({"", "public", "default", *(p.display.lower() for p in PRESETS.values())})

# The firmware expands a one-byte PSK of 1 into this AES-128 key; a 16-byte key
# equal to it (or to one of the "simple" variants) is just as public.
DEFAULT_KEY = bytes.fromhex("d4f1bb3a20290759f0bcffabcf4e6901")


def expand_simple_key(index: int) -> bytes:
    """Key for a one-byte PSK value ``index`` (1..255): the default key with
    its last byte bumped by ``index - 1``, as the firmware does."""
    key = bytearray(DEFAULT_KEY)
    key[-1] = (key[-1] + index - 1) & 0xFF
    return bytes(key)


def classify_psk(psk: bytes) -> str:
    """Describe a channel key without revealing it."""
    if len(psk) == 0:
        return "none"
    if len(psk) == 1:
        return "none" if psk[0] == 0 else ("default key" if psk[0] == 1 else "simple key")
    if len(psk) == 16 and any(psk == expand_simple_key(i) for i in range(1, 256)):
        return "default key" if psk == DEFAULT_KEY else "simple key"
    return "custom key"


def channel_is_public(index: int, role: str, name: str, psk: bytes) -> bool:
    """A channel anyone in range can read: the primary channel, no encryption,
    a well-known key, or a default-mesh name."""
    return (
        index == 0
        or role == "PRIMARY"
        or classify_psk(psk) != "custom key"
        or name.strip().lower() in PUBLIC_CHANNEL_NAMES
    )


def preset_params(name: str) -> Preset | None:
    return PRESETS.get(name.upper())
