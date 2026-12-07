"""Cleaning untrusted mesh text going into prompts and model text going out."""

from __future__ import annotations

import re
import unicodedata

_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_WS = re.compile(r"\s+")
FENCE_OPEN = "<<<MESH_TEXT"
FENCE_CLOSE = "MESH_TEXT>>>"


def strip_controls(text: str) -> str:
    """Drop control and format characters (bidi overrides, zero-width, etc.)."""
    return "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch)[0] != "C")


def fence(text: str, max_chars: int = 600) -> str:
    """Wrap untrusted text so the prompt can refer to it as data."""
    cleaned = strip_controls(text)[:max_chars]
    cleaned = cleaned.replace(FENCE_OPEN, "").replace(FENCE_CLOSE, "")
    return f"{FENCE_OPEN}\n{cleaned}\n{FENCE_CLOSE}"


def strip_reasoning(text: str) -> str:
    text = _THINK.sub("", text)
    lower = text.lower()
    return text[: lower.index("<think>")] if "<think>" in lower else text


def truncate_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    cut = raw[:max_bytes]
    while cut:
        try:
            return cut.decode("utf-8")
        except UnicodeDecodeError:
            cut = cut[:-1]
    return ""


def clean_model_output(text: str, max_bytes: int, tag: str | None = None) -> str:
    """One line of plain text, no reasoning blocks, byte-limited, with the
    tag (if any) placed exactly once at the front."""
    text = strip_controls(strip_reasoning(text)).replace(FENCE_OPEN, "").replace(FENCE_CLOSE, "")
    text = _WS.sub(" ", text).strip().strip('"').strip()
    if tag:
        while text.lower().startswith(tag.lower()):
            text = text[len(tag) :].lstrip()
        prefix = f"{tag} "
        body = truncate_utf8(text, max_bytes - len(prefix.encode("utf-8")))
        return (prefix + body).strip() if body else ""
    return truncate_utf8(text, max_bytes)
