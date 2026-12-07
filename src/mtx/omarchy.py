"""Omarchy desktop integration: menu entries, launcher, bar widget."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

BEGIN = "// >>> meshtastic-omarchy (managed by `mtx omarchy`; edits here are replaced)"
END = "// <<< meshtastic-omarchy"
PLUGIN_ID = "smfworks.meshtastic"

# nf-md-radio_tower (U+F0440) as the menu icon.
ICON = "\U000f0440"


def menu_entries(mtx: str) -> list[str]:
    return [
        f'"meshtastic": {{"icon":"{ICON}","label":"Meshtastic","description":"LoRa mesh messaging"}},',
        f'"meshtastic.open": {{"icon":"\uf2d0","label":"Open Meshtastic","action":"{mtx} open"}},',
        '"meshtastic.restart": {"icon":"\uf021","label":"Restart Daemon",'
        '"action":"systemctl --user restart mtxd"},',
        f'"meshtastic.bot-stop": {{"icon":"\uf28d","label":"Stop AI Bot",'
        f'"when":"{mtx} bot active","action":"{mtx} bot kill"}},',
    ]


def _strip_comments(text: str) -> str:
    out = []
    for line in text.splitlines():
        code = line.split("//", 1)[0]
        out.append(line if '"' in code else code)
    return "\n".join(out)


def install_menu(text: str, mtx: str) -> str:
    """Return the JSONC text with our block added or refreshed.

    The separating comma (when the file already has entries) lives on the
    marker line, so :func:`remove_menu` restores the file byte for byte.
    """
    text = remove_menu(text)
    close = text.rfind("}")
    if close < 0:
        text = "{\n}\n"
        close = text.rfind("}")
    head = text[:close].rstrip("\n")
    body = _strip_comments(head).strip()
    needs_comma = bool(body) and not body.endswith("{") and not body.endswith(",")
    sep = ", " if needs_comma else "\n  "
    entries = "\n".join("  " + e for e in menu_entries(mtx))
    return head + sep + BEGIN + "\n" + entries + "\n  " + END + "\n" + text[close:]


def remove_menu(text: str) -> str:
    begin = text.find(BEGIN)
    if begin < 0:
        return text
    end = text.find(END, begin)
    if end < 0:
        return text
    end += len(END)
    if text[end : end + 1] == "\n":
        end += 1
    if text[begin - 2 : begin] == ", ":
        begin -= 2
    elif text[begin - 3 : begin] == "\n  ":
        begin -= 3
    return text[:begin] + "\n" + text[end:]


def desktop_entry(mtx: str, icon: Path) -> str:
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Meshtastic for Omarchy\n"
        "Comment=LoRa mesh messaging for Meshtastic radios\n"
        f"Exec={mtx} open\n"
        f"Icon={icon}\n"
        "Categories=Network;Chat;HamRadio;\n"
        "Keywords=lora;mesh;meshtastic;radio;gps;\n"
        "Terminal=false\n"
        "StartupNotify=false\n"
    )


def config_home() -> Path:
    value = os.environ.get("XDG_CONFIG_HOME", "")
    return Path(value) if value and os.path.isabs(value) else Path.home() / ".config"


def data_home() -> Path:
    value = os.environ.get("XDG_DATA_HOME", "")
    return Path(value) if value and os.path.isabs(value) else Path.home() / ".local/share"


def install_plugin(source: Path, enable: bool = True) -> Path:
    target = config_home() / "omarchy" / "plugins" / PLUGIN_ID
    if target.is_symlink():
        target.unlink()
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(source, target, symlinks=False)
    if shutil.which("omarchy-plugin-validate"):
        subprocess.run(["omarchy-plugin-validate", str(target)], check=True)  # noqa: S603, S607 - fixed Omarchy tool
    if shutil.which("omarchy-shell"):
        # The shell only knows plugins it has scanned.
        subprocess.run(["omarchy-shell", "shell", "rescanPlugins"], check=False, capture_output=True)  # noqa: S607 - fixed Omarchy tool
    if enable and shutil.which("omarchy-plugin-enable"):
        subprocess.run(["omarchy-plugin-enable", PLUGIN_ID, "right"], check=False)  # noqa: S603, S607 - fixed Omarchy tool
    return target
