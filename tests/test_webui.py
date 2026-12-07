"""Static UI checks: referenced files exist, vendored code is untouched,
and mesh text is never inserted as HTML."""

import hashlib
import re
import subprocess
from pathlib import Path

WEBUI = Path(__file__).resolve().parents[1] / "src" / "mtx" / "webui"

VENDOR_SHA256 = {
    "vendor/maplibre/maplibre-gl.mjs": "9489a732a3678eb30b5599d445b9752baef5c6d4fb84f7187c0ccde783a26f8f",
    "vendor/maplibre/maplibre-gl-worker.mjs": (
        "6614094778cf91858af75cfdfce56ec968c0bdd32bfe1b218b0530318f818479"
    ),
    "vendor/maplibre/maplibre-gl.css": "a90798a1953017790e590f7e1bd35ff103a8a4263972cb47290b78adf86f8c20",
    "vendor/basemaps/basemaps.js": "5beeab0e0d2208f6b6332dfc7b518bf9da0349a4b457659f4b7df370a1d29695",
}


def test_index_references_existing_files() -> None:
    html = (WEBUI / "index.html").read_text()
    refs = re.findall(r'(?:src|href)="/static/([^"]+)"', html)
    assert refs, "index.html should reference static assets"
    for ref in refs:
        assert (WEBUI / ref).is_file(), ref


def test_app_imports_exist() -> None:
    js = (WEBUI / "app.js").read_text()
    for ref in re.findall(r'from "\./([^"]+)"', js):
        assert (WEBUI / ref).is_file(), ref


def test_vendored_files_unchanged_and_licensed() -> None:
    for rel, digest in VENDOR_SHA256.items():
        assert hashlib.sha256((WEBUI / rel).read_bytes()).hexdigest() == digest, rel
    assert (WEBUI / "vendor/maplibre/LICENSE.txt").is_file()
    assert (WEBUI / "vendor/basemaps/LICENSE.md").is_file()


def test_no_html_injection_sinks_in_app() -> None:
    scripts = sorted(WEBUI.glob("*.js"))
    assert {p.name for p in scripts} >= {"app.js", "flash.js"}
    for path in scripts:
        js = path.read_text()
        sinks = ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function")
        for sink in sinks:
            assert sink not in js, f"{path.name}: {sink}"


def test_failed_to_fetch_is_named_as_daemon_down() -> None:
    """Old UI toasted the raw TypeError message Failed to fetch when mtxd was down."""
    script = Path(__file__).with_name("test_request_errors.mjs")
    r = subprocess.run(["node", str(script)], cwd=script.parent, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_flash_page_never_renders_null_as_text() -> None:
    # The first real screenshot showed stray "null" lines: DOM replaceChildren() turns a null
    # child into text. Every render in flash.js goes through put(), which drops absent parts.
    js = (WEBUI / "flash.js").read_text()
    assert js.count("replaceChildren(") == 1 and "const put = " in js, (
        "render with put(node, ...parts) instead of node.replaceChildren(...)"
    )
