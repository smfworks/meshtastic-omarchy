"""Repository rules that a linter cannot express. Each one names its fix."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PRIVATE_IP = re.compile(
    r"\b(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01])|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\.\d{1,3}\.\d{1,3}\b"
)
HOME_PATH = re.compile(r"/home/(?!user\b|u\b)[a-z_][a-z0-9_-]*")
LONG_HEX = re.compile(r"\b[0-9a-f]{64}\b")
# Meshtastic node keys and AES-256 channel keys are 32 bytes, 44 base64 characters.
B64_KEY = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{43}=")
# A channel share URL carries the channel keys.
CHANNEL_URL = re.compile(r"meshtastic\.org/[ev]/#\S{8,}", re.IGNORECASE)
SKIP_SUFFIXES = {".mjs", ".png", ".svg", ".pbf", ".jpg", ".jpeg", ".webp"}
# Known, public 64-hex values: pinned checksums of third-party downloads.
ALLOWED_HEX_FILES = {"src/mtx/maps/download.py", "src/mtx/maps/assets.py", "tests/test_webui.py", "uv.lock"}


def tracked_files() -> list[Path]:
    try:
        out = subprocess.run(
            ["git", "ls-files", "-co", "--exclude-standard"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        files = [ROOT / line for line in out.splitlines() if line]
    except (OSError, subprocess.CalledProcessError):
        files = [
            p for p in ROOT.rglob("*") if p.is_file() and ".venv" not in p.parts and ".git" not in p.parts
        ]
    return [p for p in files if p.is_file() and p.suffix not in SKIP_SUFFIXES and "vendor" not in p.parts]


def test_no_private_ip_addresses() -> None:
    hits = [
        str(p.relative_to(ROOT)) for p in tracked_files() if PRIVATE_IP.search(p.read_text(errors="ignore"))
    ]
    assert not hits, f"private IPs in {hits}; use 127.0.0.1 or a placeholder like <host>"


def test_no_home_directory_usernames() -> None:
    hits = [
        str(p.relative_to(ROOT)) for p in tracked_files() if HOME_PATH.search(p.read_text(errors="ignore"))
    ]
    assert not hits, f"/home/<name> paths in {hits}; use ~ or $HOME"


def test_no_node_keys_or_secrets() -> None:
    hits = []
    for p in tracked_files():
        rel = str(p.relative_to(ROOT))
        if rel in ALLOWED_HEX_FILES or rel.startswith("tests/fakes"):
            continue
        if LONG_HEX.search(p.read_text(errors="ignore").lower()):
            hits.append(rel)
    assert not hits, f"64-hex strings (node keys?) in {hits}; never commit a node's public or private key"


def test_no_meshtastic_keys_or_channel_urls() -> None:
    hits = []
    for p in tracked_files():
        rel = str(p.relative_to(ROOT))
        if rel == "uv.lock" or rel.startswith("tests/fake"):
            continue
        text = p.read_text(errors="ignore")
        if B64_KEY.search(text) or CHANNEL_URL.search(text):
            hits.append(rel)
    assert not hits, (
        f"base64 32-byte keys or channel share URLs in {hits}; "
        "never commit a node key, channel PSK or meshtastic.org/e/# link"
    )


def test_agents_rule_table_names_real_tests() -> None:
    """A rename once left AGENTS.md pointing at a test that no longer existed."""
    root = Path(__file__).resolve().parent
    names = set(re.findall(r"`(test_\w+)`", (root.parent / "AGENTS.md").read_text()))
    defined = {m for f in root.glob("test_*.py") for m in re.findall(r"def (test_\w+)", f.read_text())}
    missing = sorted(names - defined)
    assert not missing, f"AGENTS.md names tests that do not exist: {missing}; rename them in the table"
