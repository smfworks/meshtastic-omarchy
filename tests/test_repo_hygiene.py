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


# Every place the code deletes something, and why it may. A cleanup once ran
# `rm -rf /tmp/tmp.*` and removed other programs' temp dirs. The rule: delete only a path
# this code created and recorded (mkdtemp with a unique prefix, then that exact path).
DELETE_SITES = {
    "src/mtx/ai/bot.py": (1, "the bot's own kill file"),
    "src/mtx/cli.py": (4, "the launcher, icon and plugin dir `mtx omarchy install` wrote"),
    "src/mtx/daemon.py": (1, "the endpoint file this daemon wrote"),
    "src/mtx/flash/fetch.py": (1, "the download file this call opened with O_EXCL"),
    "src/mtx/flash/library.py": (3, "Library.scratch's own mkdtemp dir, add()'s staging dir, a build by id"),
    "src/mtx/maps/assets.py": (2, "the assets staging dir and the assets dir it installs"),
    "src/mtx/maps/download.py": (2, "the map download's own .part and temp files"),
    "src/mtx/omarchy.py": (2, "the plugin dir `mtx omarchy install` wrote"),
}
DELETE_CALL = re.compile(r"rmtree\(|\.unlink\(|os\.remove\(|os\.unlink\(|\.rmdir\(")
GLOB_DELETE = re.compile(
    r"(?:glob|iglob|rglob)\(.*(?:rmtree|unlink|remove)\(|(?:rmtree|unlink|remove)\(.*glob\("
)
SHELL_RM = re.compile(r"(?:^|[;&|(]\s*)rm\s+(?P<args>[^#\n]*)")
# Globs are allowed only inside a directory the script itself owns, named here.
SHELL_GLOB_OK = {("packaging/arch/PKGBUILD", '"$pkgdir$venv"/bin/activate*')}


def test_deletes_only_exact_recorded_paths() -> None:
    fix = (
        "delete only a path this code created and recorded: use Library.scratch() (mkdtemp + exact "
        "rmtree) or unlink the exact file you made, never a glob; then add the site to DELETE_SITES with why"
    )
    counts: dict[str, int] = {}
    problems = []
    for p in tracked_files():
        rel = str(p.relative_to(ROOT))
        text = p.read_text(errors="ignore")
        if rel.startswith("src/") and p.suffix == ".py":
            n = len(DELETE_CALL.findall(text))
            if n:
                counts[rel] = n
            problems += [
                f"{rel}: glob-driven delete" for line in text.splitlines() if GLOB_DELETE.search(line)
            ]
        if p.suffix == ".sh" or p.name == "PKGBUILD":
            for line in text.splitlines():
                for m in SHELL_RM.finditer(line):
                    args = m.group("args")
                    unquoted = re.sub(r'"[^"]*"|\'[^\']*\'', "", args)
                    if re.search(r"[*?\[]", unquoted) and (rel, args.split()[-1]) not in SHELL_GLOB_OK:
                        problems.append(f"{rel}: rm with a glob: {line.strip()}")
                    if "/tmp" in args:
                        problems.append(f"{rel}: rm under /tmp: {line.strip()}")
    expected = {k: v[0] for k, v in DELETE_SITES.items()}
    if counts != expected:
        problems.append(f"delete sites changed: found {counts}, DELETE_SITES lists {expected}")
    assert not problems, f"{problems}; {fix}"
