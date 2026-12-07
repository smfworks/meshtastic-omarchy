import json
import re
from pathlib import Path

from mtx.omarchy import BEGIN, END, desktop_entry, install_menu, remove_menu

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "omarchy" / "plugin" / "smfworks.meshtastic"

SAMPLE = """{
  // user comment
  "personal": {"icon":"x","label":"Personal"}
}
"""


def _parse_jsonc(text: str) -> dict[str, object]:
    lines = [re.sub(r'\s*//[^"\n]*$', "", line) for line in text.splitlines()]
    no_comments = "\n".join(line for line in lines if not line.strip().startswith("//"))
    no_trailing = re.sub(r",(\s*})", r"\1", no_comments)
    return json.loads(no_trailing)


def test_menu_block_is_added_once_and_removed_cleanly() -> None:
    once = install_menu(SAMPLE, "/usr/bin/mtx")
    twice = install_menu(once, "/usr/bin/mtx")
    assert once == twice
    assert once.count(BEGIN) == 1 and once.count(END) == 1
    parsed = _parse_jsonc(once)
    assert parsed["personal"] == {"icon": "x", "label": "Personal"}
    assert parsed["meshtastic.open"]["action"] == "/usr/bin/mtx open"  # type: ignore[index]
    assert parsed["meshtastic.bot-stop"]["when"] == "/usr/bin/mtx bot active"  # type: ignore[index]
    assert remove_menu(once) == SAMPLE


def test_menu_into_empty_or_comment_only_file() -> None:
    for original in ("{\n}\n", '{\n  // only comments\n  // "about": {}\n}\n'):
        added = install_menu(original, "mtx")
        assert "meshtastic" in _parse_jsonc(added)
        assert remove_menu(added) == original


def test_desktop_entry() -> None:
    text = desktop_entry("/usr/bin/mtx", Path("/i.svg"))
    assert "Exec=/usr/bin/mtx open" in text and text.startswith("[Desktop Entry]")


def test_plugin_manifest_matches_omarchy_contract() -> None:
    manifest = json.loads((PLUGIN / "manifest.json").read_text())
    assert manifest["schemaVersion"] == 1
    assert manifest["id"] == PLUGIN.name and not manifest["id"].startswith("omarchy.")
    assert manifest["kinds"] == ["bar-widget"]
    for entry in manifest["entryPoints"].values():
        assert (PLUGIN / entry).is_file()
    assert not any(p.is_symlink() for p in PLUGIN.rglob("*"))


def test_plugin_runs_mtx_by_absolute_path_and_plain_text() -> None:
    panel = (PLUGIN / "Panel.qml").read_text()
    assert '"/.local/bin/mtx"' in panel
    # Every Text must be PlainText: node names come off the mesh and QML would
    # otherwise auto-detect rich text.
    for block in re.split(r"\bText \{", panel)[1:]:
        assert "textFormat: Text.PlainText" in block.split("}", 1)[0]
