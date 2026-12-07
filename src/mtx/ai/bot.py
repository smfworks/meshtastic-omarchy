"""Bot mode: answer allowlisted contacts and channels with the local model.

Hard rules, enforced here and covered by tests:

* Off unless ``bot.enabled`` is true and the kill switch file is absent.
* Never replies on the primary channel (index 0) or any public channel
  (no key, the well-known default key, or a default-mesh name), whatever the
  config says.
* Only allowlisted node ids (``!a1b2c3d4``) and secondary channel names.
* Every reply starts with the ``[ai]`` tag; tagged messages are never answered.
* Per-sender, per-channel and global rate limits, plus the hourly airtime
  governor (1% by default) that counts everything the radio sends.
* Disables itself after repeated failures.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from mtx.ai.assist import GUARD
from mtx.ai.llm import ChatModel, LLMUnavailable
from mtx.ai.sanitize import clean_model_output, fence, strip_controls
from mtx.airtime import AirtimeGovernor
from mtx.config import BotConfig
from mtx.radio.base import node_id
from mtx.radio.lora import PUBLIC_CHANNEL_NAMES
from mtx.ratelimit import SlidingWindowLimiter

log = logging.getLogger("mtx.bot")


class BotTransport(Protocol):
    def estimate_airtime(self, kind: str, peer: str, text: str) -> float: ...

    async def send_text(self, kind: str, peer: str, text: str, source: str) -> dict[str, Any]: ...

    def channel_info(self, index: int) -> dict[str, Any] | None: ...

    def audit(self, action: str, outcome: str, peer: str = "", detail: str = "") -> None: ...


@dataclass(frozen=True)
class Inbound:
    kind: str  # "dm" or "channel"
    peer: str  # sender node id for DMs, channel index for channels
    text: str
    sender: str = ""  # display name
    sender_id: str = ""  # node id, e.g. "!a1b2c3d4"


@dataclass(frozen=True)
class Decision:
    reply: bool
    reason: str
    question: str = ""


class Bot:
    def __init__(
        self,
        config: BotConfig,
        model: ChatModel,
        transport: BotTransport,
        governor: AirtimeGovernor,
        kill_file: Path,
        self_name: str = "",
    ) -> None:
        self.config = config
        self.model = model
        self.transport = transport
        self.governor = governor
        self.kill_file = kill_file
        self.self_name = self_name
        self.self_num: int | None = None
        self.consecutive_errors = 0
        self.per_sender = SlidingWindowLimiter(config.per_sender_limit, config.per_sender_window_s)
        self.per_channel = SlidingWindowLimiter(config.per_channel_limit, config.per_channel_window_s)
        self.global_ = SlidingWindowLimiter(config.global_limit, config.global_window_s)

    def update_config(self, config: BotConfig) -> None:
        self.config = config
        self.per_sender = SlidingWindowLimiter(config.per_sender_limit, config.per_sender_window_s)
        self.per_channel = SlidingWindowLimiter(config.per_channel_limit, config.per_channel_window_s)
        self.global_ = SlidingWindowLimiter(config.global_limit, config.global_window_s)

    @property
    def active(self) -> bool:
        return self.config.enabled and not self.kill_file.exists()

    def kill(self, reason: str) -> None:
        self.kill_file.parent.mkdir(parents=True, exist_ok=True)
        self.kill_file.write_text(reason + "\n")
        self.transport.audit("kill", "engaged", detail=reason)

    def revive(self) -> None:
        self.kill_file.unlink(missing_ok=True)
        self.consecutive_errors = 0
        self.transport.audit("kill", "released")

    # -- policy ------------------------------------------------------------
    def _contact_allowed(self, ident: str) -> bool:
        ident = ident.strip().lower()
        return len(ident) == 9 and any(entry.lower() == ident for entry in self.config.allow_contacts)

    @staticmethod
    def _public(index: int, info: dict[str, Any]) -> bool:
        name = str(info.get("name", "")).strip().lower()
        return (
            index == 0
            or bool(info.get("is_public"))
            or info.get("role") == "PRIMARY"
            or name in PUBLIC_CHANNEL_NAMES
        )

    def _strip_trigger(self, body: str) -> str | None:
        trigger = self.config.trigger.lower()
        if body.lower().startswith(trigger):
            return body[len(trigger) :].lstrip(" :,")
        return None

    def decide(self, msg: Inbound) -> Decision:
        if not self.active:
            return Decision(False, "bot off")
        text = strip_controls(msg.text).strip()
        tag = self.config.tag.lower()
        if self.self_num is not None and msg.sender_id == node_id(self.self_num):
            return Decision(False, "own message")
        if msg.kind == "channel":
            try:
                index = int(msg.peer)
            except ValueError:
                return Decision(False, "bad channel")
            info = self.transport.channel_info(index)
            if info is None:
                return Decision(False, "unknown channel")
            if self._public(index, info):
                return Decision(False, "primary or public channel is never answered")
            allowed = {n.strip().lower() for n in self.config.allow_channels}
            if str(info.get("name", "")).strip().lower() not in allowed:
                return Decision(False, "channel not allowlisted")
            body = text
            if body.lower().startswith(tag) or tag in body.lower()[:16]:
                return Decision(False, "tagged ai message")
            question = self._strip_trigger(body)
            if question is None:
                return Decision(False, "no trigger")
        elif msg.kind == "dm":
            if not self._contact_allowed(msg.sender_id or msg.peer):
                return Decision(False, "contact not allowlisted")
            if text.lower().startswith(tag) or tag in text.lower()[:16]:
                return Decision(False, "tagged ai message")
            stripped = self._strip_trigger(text)
            question = stripped if stripped is not None else text
        else:
            return Decision(False, "unknown kind")
        if not question:
            return Decision(False, "empty question")
        sender_key = f"{msg.kind}:{msg.peer}:{msg.sender_id or msg.sender}"
        if not self.per_sender.would_allow(sender_key):
            return Decision(False, "sender rate limit")
        if msg.kind == "channel" and not self.per_channel.would_allow(msg.peer):
            return Decision(False, "channel rate limit")
        if not self.global_.would_allow("all"):
            return Decision(False, "global rate limit")
        return Decision(True, "ok", question)

    # -- action ------------------------------------------------------------
    async def handle(self, msg: Inbound) -> dict[str, Any] | None:
        decision = self.decide(msg)
        if not decision.reply:
            if decision.reason not in {"bot off", "no trigger"}:
                self.transport.audit("skip", decision.reason, peer=f"{msg.kind}:{msg.peer}")
            return None
        system = (
            "You are a helpful assistant answering over a slow Meshtastic LoRa mesh. Reply in one short "
            f"plain-text sentence under {self.config.max_reply_bytes - 8} bytes. No emoji, no lists, "
            "no links. If you do not know, say so briefly. " + GUARD
        )
        try:
            raw = await self.model.complete(system, fence(decision.question, max_chars=400), 120)
        except LLMUnavailable as exc:
            self._failure(f"model: {exc}")
            return None
        reply = clean_model_output(raw, self.config.max_reply_bytes, tag=self.config.tag)
        if not reply or reply.strip() == self.config.tag:
            self._failure("model returned nothing usable")
            return None
        seconds = self.transport.estimate_airtime(msg.kind, msg.peer, reply)
        if not self.governor.allow_bot(seconds):
            self.transport.audit("skip", "airtime budget", peer=f"{msg.kind}:{msg.peer}")
            return None
        # Re-check the hard rule right before transmitting.
        if msg.kind == "channel":
            info = self.transport.channel_info(int(msg.peer))
            if info is None or self._public(int(msg.peer), info):
                self.transport.audit(
                    "skip", "primary or public channel is never answered", peer=f"channel:{msg.peer}"
                )
                return None
        self.per_sender.hit(f"{msg.kind}:{msg.peer}:{msg.sender_id or msg.sender}")
        if msg.kind == "channel":
            self.per_channel.hit(msg.peer)
        self.global_.hit("all")
        try:
            result = await self.transport.send_text(msg.kind, msg.peer, reply, source="bot")
        except Exception as exc:
            self._failure(f"send: {type(exc).__name__}: {exc}")
            return None
        self.consecutive_errors = 0
        self.transport.audit("reply", "sent", peer=f"{msg.kind}:{msg.peer}", detail=reply)
        return result

    def _failure(self, detail: str) -> None:
        self.consecutive_errors += 1
        self.transport.audit("error", "failed", detail=detail)
        log.warning("bot failure %d: %s", self.consecutive_errors, detail)
        if self.consecutive_errors >= self.config.auto_disable_after_errors:
            self.kill(f"auto-disabled after {self.consecutive_errors} consecutive failures")
