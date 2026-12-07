"""LoRa time-on-air estimates and the hourly airtime governor.

Time on air follows the Semtech SX126x datasheet formula (explicit header,
CRC on). ``cr`` is the denominator of the coding rate (5 means 4/5), as in
the Meshtastic LoRa config.
"""

from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

PREAMBLE_SYMBOLS = 16  # Meshtastic radios use a 16-symbol preamble


def time_on_air(
    payload_bytes: int, sf: int, bw_khz: float, cr: int, preamble: int = PREAMBLE_SYMBOLS
) -> float:
    """Seconds on air for one LoRa packet of ``payload_bytes``."""
    if not 5 <= sf <= 12:
        raise ValueError(f"spreading factor {sf} out of range")
    if not 5 <= cr <= 8:
        raise ValueError(f"coding rate 4/{cr} out of range")
    if bw_khz <= 0:
        raise ValueError("bandwidth must be positive")
    t_sym = float(1 << sf) / (bw_khz * 1000.0)
    low_dr = 1 if t_sym > 0.016 else 0
    cr_index = cr - 4
    numerator = 8 * payload_bytes - 4 * sf + 28 + 16
    denominator = 4 * (sf - 2 * low_dr)
    payload_symbols = 8 + max(math.ceil(numerator / denominator) * (cr_index + 4), 0)
    return (preamble + 4.25) * t_sym + payload_symbols * t_sym


MESH_HEADER_BYTES = 16  # to, from, id, flags, channel hash, next hop, relay node
DATA_OVERHEAD_BYTES = 6  # portnum, payload tag/length and bitfield in the Data protobuf
PKI_OVERHEAD_BYTES = 12  # auth tag and extra nonce on public-key encrypted DMs


def text_packet_bytes(text_bytes: int, pki: bool = False) -> int:
    """On-air size of one Meshtastic text packet (AES-CTR adds no padding)."""
    size = MESH_HEADER_BYTES + DATA_OVERHEAD_BYTES + text_bytes
    return size + (PKI_OVERHEAD_BYTES if pki else 0)


@dataclass(frozen=True)
class Spend:
    at: float
    seconds: float
    source: str


class AirtimeGovernor:
    """Rolling one-hour airtime ledger.

    ``allow_bot`` refuses a bot transmission when everything this radio has
    sent in the last hour plus the new packet would exceed ``bot_fraction`` of
    the hour. Human-initiated sends are never refused here, but they count.
    The firmware's ``airUtilTx`` is folded in by :meth:`reconcile`, so
    packets the firmware sends on its own are counted too.
    """

    WINDOW = 3600.0

    def __init__(self, bot_fraction: float = 0.01, clock: Callable[[], float] = time.monotonic) -> None:
        if not 0 < bot_fraction <= 0.1:
            raise ValueError("bot airtime fraction must be in (0, 0.1]")
        self.bot_fraction = bot_fraction
        self._clock = clock
        self._ledger: deque[Spend] = deque()

    @property
    def bot_budget_seconds(self) -> float:
        return self.WINDOW * self.bot_fraction

    def _trim(self) -> None:
        cutoff = self._clock() - self.WINDOW
        while self._ledger and self._ledger[0].at < cutoff:
            self._ledger.popleft()

    def used(self, source: str | None = None) -> float:
        self._trim()
        return sum(s.seconds for s in self._ledger if source is None or s.source == source)

    def allow_bot(self, seconds: float) -> bool:
        return self.used() + seconds <= self.bot_budget_seconds

    def record(self, seconds: float, source: str) -> None:
        self._ledger.append(Spend(self._clock(), seconds, source))

    def reconcile(self, firmware_air_util_tx_pct: float) -> float:
        """Fold in the firmware's own count. Meshtastic reports ``airUtilTx``:
        the percentage of the last hour this radio spent transmitting, which
        includes retries, ACKs, routing and the node-info, position and
        telemetry broadcasts the firmware sends on its own. When that is more
        than this ledger holds, the difference is recorded as ``firmware`` so
        the bot budget can never be beaten by traffic the app did not send.
        Returns the seconds added."""
        if not 0 <= firmware_air_util_tx_pct <= 100:
            return 0.0
        firmware_seconds = self.WINDOW * firmware_air_util_tx_pct / 100.0
        extra = firmware_seconds - self.used()
        if extra <= 0:
            return 0.0
        self._ledger.append(Spend(self._clock(), extra, "firmware"))
        return extra

    def snapshot(self) -> dict[str, float]:
        return {
            "window_s": self.WINDOW,
            "used_s": round(self.used(), 3),
            "bot_used_s": round(self.used("bot"), 3),
            "bot_budget_s": round(self.bot_budget_seconds, 3),
            "duty_pct": round(100.0 * self.used() / self.WINDOW, 3),
        }
