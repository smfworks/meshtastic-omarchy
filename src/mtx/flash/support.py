"""What the Flash page can do, stated plainly. Shown in the UI and the CLI."""

from __future__ import annotations

UNTESTED = "Built and tested with a simulated esptool and USB devices; not yet tried on a real board"

SUPPORT: list[dict[str, str]] = [
    {
        "family": "ESP32, ESP32-S3, ESP32-C3, ESP32-C6",
        "examples": "Heltec V3, Heltec V4, LilyGO T-Beam, LilyGO T-Deck, Station G2",
        "method": "esptool over USB serial (installed with the app; never downloaded at flash time)",
        "modes": "full erase and install, app-only update, restore from a backup",
        "backup": "yes: the whole flash is read into the library first",
        "status": UNTESTED,
    },
    {
        "family": "nRF52840",
        "examples": "RAK4631 (WisBlock), LilyGO T-Echo, Heltec T114",
        "method": "UF2 bootloader drive: double-tap reset, or a 1200-baud touch on the serial port",
        "modes": "install a .uf2 (an erase UF2 first when the release ships one)",
        "backup": "no: UF2 bootloaders cannot read flash back",
        "status": UNTESTED,
    },
    {
        "family": "RP2040",
        "examples": "boards with a UF2 bootloader",
        "method": "UF2 bootloader drive (hold BOOTSEL while plugging in)",
        "modes": "install a .uf2",
        "backup": "no",
        "status": UNTESTED,
    },
    {
        "family": "nRF52 serial DFU (adafruit-nrfutil), OTA over BLE or WiFi, STM32",
        "examples": "",
        "method": "not supported: use the vendor's tool",
        "modes": "",
        "backup": "",
        "status": "not implemented",
    },
]
