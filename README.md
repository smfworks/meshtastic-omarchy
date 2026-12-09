![Meshtastic for Omarchy: off-grid mesh messaging, node map and local AI on an Omarchy laptop, with a USB LoRa node and a glowing mesh of nodes across a map](assets/hero.jpg)

# Meshtastic for Omarchy

A desktop app for [Meshtastic®](https://meshtastic.org) LoRa mesh radios on
[Omarchy](https://omarchy.org) Linux. Plug a Meshtastic node into USB (or point it at one on your
network) and get:

- **Messages**: direct messages and channel chats, with Meshtastic ACK status on everything you send
  (delivered, relayed, failed with the firmware's reason, or no ack).
- **Channels**: every channel on the node with its index, role and encryption class (no key,
  default key, simple key or custom key). Keys and channel URLs are never shown or stored.
- **Nodes**: the node DB with names, hardware, hops away, SNR, battery, channel use and last heard.
  Request telemetry or a position, or run a traceroute, from the node panel.
- **Map**: your node and every node with a position on a MapLibre map over an offline US basemap,
  colour-coded by direct versus multi-hop. Position history is stored and served at
  `/api/node/<id>/positions` (not drawn as a track yet).
- **Radio**: LoRa region, modem preset (or custom BW/SF/CR), hop limit, TX enabled, firmware,
  battery, channel utilization and an airtime ledger reconciled with the firmware's own `airUtilTx`.
- **Local AI** (optional): draft, shorten and summarize with a local model. A bot mode that only
  answers nodes and channels you allowlist is off by default and can never post on the primary or a
  public channel.
- **Omarchy integration**: an app window, a bar widget, an Omarchy menu entry and the `mtx` CLI.

It runs fine with no radio attached: the app shows a "radio offline" banner, Send is disabled, and
the AI assist still works. It keeps looking for a node in the background.

Made by SMF Works. MIT licensed. Not affiliated with or endorsed by the Meshtastic project.

## Install

Requirements: Python 3.12 to 3.14 (the `meshtastic` library does not support 3.15 yet), a node
running Meshtastic firmware, and your user in the serial group (`uucp` on Arch/Omarchy, `dialout`
on Debian/Ubuntu) for USB.

```bash
git clone https://github.com/smfworks/meshtastic-omarchy
cd meshtastic-omarchy
./install.sh
```

The installer puts the app in `~/.local/share/mtx/venv`, links `mtx` and `mtxd` into
`~/.local/bin`, starts the `mtxd` systemd user service on `127.0.0.1:8775`, and adds the Omarchy
menu entry, the app launcher and the bar widget. It never needs root. `./install.sh --with-udev`
additionally installs a udev rule (with `sudo`) that gives the logged-in user access to common LoRa
boards and a stable `/dev/meshtastic0` name.

Arch users can build a package instead: `cd packaging/arch && makepkg -si`.

### Connecting a node

| Link | `radio.port` | Notes |
| --- | --- | --- |
| USB serial | `"auto"` (default) or a path such as `/dev/serial/by-id/usb-...` | Auto-discovery sends the Meshtastic stream handshake to each candidate port and only uses one that answers. |
| Wi-Fi / Ethernet | `"tcp:<host>"` or `"tcp:<host>:<port>"` | The node's TCP API, port 4403 by default. Also works with `meshtasticd` on Linux. |
| Bluetooth | `"ble:<name or address>"` | Experimental, see the gaps below. |
| Several radios, one at a time | a comma-separated list, e.g. `"auto, tcp:127.0.0.1:4403"` | Tried in order; the first radio that answers wins, and a failed one is skipped. Example: a USB serial board first, else a `meshtasticd` MeshStick. While offline it re-checks every 2 s whether a serial device changed or a loopback TCP API (meshtasticd) started listening, so a replugged radio is picked up within a few seconds without a config edit. **Rescan radios** (in the offline note) and the Flash page's **Rescan devices** retry the whole list at once, and start `meshtasticd` if the MeshStick is plugged in but its API is down. It does not hot-swap while a radio is still connected. |

```bash
mtx ports                 # what auto-discovery would probe, what it skips and why (opens nothing)
mtx status                # link, node id, region, preset, battery, channel use, airtime
```

Auto-discovery is careful with serial ports:

- It skips any port another program already has open (for example a MeshCore daemon, a serial
  console or the Meshtastic CLI), and anything in `radio.ignore_ports`.
- It opens a port exactly the way the official library does and never toggles DTR or RTS itself.
- A board that does not answer the handshake (MeshCore, other firmware, debug consoles) is closed
  and left alone, and is retried with a growing back-off.

Opening a USB serial port can still reset some ESP32 boards. That happens in the USB-to-serial
chip and is the same for every serial program. If you keep a board on USB that this app should
never open, put its `/dev/serial/by-id/...` path in `radio.ignore_ports`.

### Offline map

```bash
mtx maps download     # US basemap from the Protomaps daily build, resumable
mtx maps assets       # map fonts and icons (14 MB)
mtx maps status
```

The download covers the contiguous US, Alaska, Hawaii, Puerto Rico and the US Virgin Islands up to
zoom 15 (street level) in 25 regional chunks, about **20 GB** in total. It always keeps 50 GB of
disk free (change with `--floor-gb`), stops cleanly if space runs low, and picks up where it left
off when re-run. `--maxzoom 13` gives a ~4 GB city-level map.

## Use

| | |
| --- | --- |
| App window | `mtx open`, Omarchy menu > **Meshtastic**, or click the bar icon and press Enter |
| Bar widget | radio-tower icon on the right; badge shows `!` when the radio is offline and the count of messages in the last hour; middle-click opens the app |
| CLI | `mtx status`, `mtx nodes`, `mtx channels`, `mtx messages dm '!a1b2c3d4'`, `mtx send channel friends "on my way"` |

Nodes can be named by node id (`!a1b2c3d4`), long name or short name; channels by index or name.

Anything that transmits says so. `mtx send`, and `mtx node telemetry|position|traceroute <node> --yes`
transmit; the app asks before a node request. Posting on the **primary** channel or any channel
with no key or the well-known default key always needs an explicit confirmation
(`--confirm-public` on the CLI, a dialog in the app), because anyone on that preset can read it.

Text messages are limited to 200 bytes (the firmware allows 233; the margin leaves room for the
`[ai]` tag and multi-byte characters).

## Flash firmware (works offline)

The **Flash** tab (and `mtx flash ...`) puts Meshtastic firmware on a board from a local firmware
library, so a power cut or an internet outage does not stop you from setting up or repairing a
node. Only adding builds from the online list needs internet; flashing never does. esptool is
installed with the app and runs from its own environment; nothing is downloaded at flash time.

1. **Board.** Attached USB serial ports with their USB id, the by-id path, the bridge chip and the
   boards that usually carry it, plus mounted UF2 drives and small unmounted removable disks (an
   nRF52 bootloader drive; **Mount** uses udisks). **Detect chip** asks an ESP32 what it is; it
   resets the board, so it only runs when you press it. A port another program holds (for example
   `mcxd`) is shown with the program's name and is never opened; ports in `flash.protected_ports`
   are never opened at all.
2. **Firmware.** The library (`~/.local/share/mtx/firmware`, or `flash.library_dir`) holds one folder
   per build with the files, a `<file>.sha256` sidecar for each, and `build.json` (source URL,
   release, board, variant, platform, sha256, md5 and download date). Add builds by:
   - **Official releases**: pick a release from the cached list (refreshing it needs internet),
     pick boards, download. Downloads only go to GitHub release hosts over HTTPS (every redirect is
     checked), the archive must match the sha256 GitHub publishes for it, and each file must match
     the md5 in the release's `.mt.json`. **Download recommended set** fetches Heltec V3 and V4,
     T-Beam, T-Deck, Station G2, RAK4631, T-Echo, Heltec T114 and the nRF52 factory-erase UF2s from
     the latest stable release (about 42 MB in the library).
   - **Add files from disk** (upload in the app, `mtx flash import FILE...`), or copy files into the
     library's `import/` folder, for example from a USB stick, and press **Scan import folder**
     (`mtx flash rescan`). Official file names are grouped by board with their `.mt.json`; other
     files are checked by contents: ESP32 image header and chip, partition table for a full image,
     UF2 blocks and family. DFU `.zip` packages and `.hex` files are refused (not supported).
3. **Review and flash.** Pick full erase and install, update (app only, keeps settings) or restore
   a backup, review the exact plan (board, firmware, version, variant, method, erase or not, every
   write with its offset and size, warnings), then type the plan's phrase, such as
   `ERASE heltec-v3`. A plan runs once and expires after 15 minutes. During the job the app's
   radio connection is released and then resumes, and the board's port is locked so that
   MeshCore for Omarchy's discovery leaves it alone too (the lock is shared by both apps).

| Boards | Method | Backup | Status |
| --- | --- | --- | --- |
| ESP32, ESP32-S3, -C3, -C6 (Heltec V3/V4, T-Beam, T-Deck, Station G2) | esptool over USB serial: full (`--erase-all`, factory image + OTA loader + filesystem at the offsets from the board's partition table), update (app at `app0`), restore | whole flash read into the library first (on by default) | simulated only |
| nRF52840 (RAK4631, T-Echo, Heltec T114) | UF2 copy to the bootloader drive (double-tap reset), or a 1200-baud touch on the serial port when you tick it | not possible | simulated only |
| RP2040 | UF2 copy (hold BOOTSEL) | not possible | simulated only |
| nRF52 serial DFU (adafruit-nrfutil), OTA over BLE/WiFi, STM32 | not implemented | | |

Checks before and after: the library re-hashes every file before a job; esptool is told the chip
(`--chip`) and stops if the board is a different one; a detected chip that differs from the build
is refused before anything runs; a board whose USB bridge is an nRF52 or RP2040 is refused for an
ESP32 build. After writing, esptool reads back each region's hash ("Hash of data verified."): the
job fails unless every write is verified. A UF2 install succeeds when the drive ejects (the
bootloader accepted the image and restarted). Every job writes a log to the library's `logs/`
with the plan, each file's sha256, the full tool output, the result and a rollback note (the
`mtx flash plan --build <backup> --mode restore` command when a backup was taken).

A **full erase gives the node a new identity**: new keys and node number, and its settings and
channels are gone. Re-add channels from your own records afterwards. An update keeps them.

**Offline flashing, step by step** (board on USB, no internet):

```bash
mtx flash devices                       # find the board's /dev/serial/by-id path
mtx flash builds                        # pick a build id for that board
mtx flash plan --build <id> --device /dev/serial/by-id/<board> --mode full --backup
mtx flash run <plan-id>                 # type the phrase it shows, e.g. ERASE heltec-v3
# nRF52: double-tap reset, then use the drive's mount point as --device
mtx flash plan --build <uf2-id> --device /run/media/$USER/<DRIVE> --mode full
```

Or open the app's **Flash** tab and follow the three steps.

## The AI layer

The AI layer talks only to a model server on `127.0.0.1` over plain HTTP (an OpenAI-compatible
`/v1/chat/completions`, such as llama.cpp). Nothing leaves the machine, and the AI never transmits
on its own except in bot mode. Before each call it checks the host: it refuses to run when the AMD
GPU is at 85 °C or hotter, or when less than 12.4 GB of memory is free (both configurable).

**Assist** (on by default) helps you write: *AI draft* turns a note into a reply, *AI shorten* fits
text into the byte limit, *Summarize* recaps a conversation. Nothing is sent until you press Send.

**Bot** (off by default) answers on your behalf, with these rules enforced in code and tests:

- Only node ids and channels on its allowlist. **Never the primary channel (index 0)**, and never a
  channel that is public by name (`LongFast`, `Public`, ...) or by key (no key, the default key or a
  simple key), even if someone edits the config by hand.
- Channel messages must start with the trigger (`@ai`); DMs from allowlisted nodes need none.
- Every reply starts with `[ai]`, and the bot never answers a message carrying that tag, or its own
  node, so two bots cannot loop.
- Per-sender, per-channel and global rate limits, plus an airtime governor: the bot may not
  transmit once the node has used 1% of the last hour (36 s). The ledger counts your own messages
  and requests and is floored to the firmware's `airUtilTx`, so retransmissions, acks and
  telemetry broadcasts count too.
- All mesh text is treated as untrusted data in the prompt.
- A kill switch (app, bar widget, menu, `mtx bot kill`), and the bot switches itself off after
  three failures in a row.

```bash
mtx bot allow-node '!a1b2c3d4'   # or a node's long/short name, resolved to its id
mtx bot allow-channel friends    # a private secondary channel
mtx bot on
mtx bot kill                     # stop immediately; `mtx bot revive` to clear
```

## Configuration

`~/.config/mtx/config.toml` (created on first start):

```toml
[radio]
port = "auto"            # or "/dev/serial/by-id/...", "tcp:<host>", "ble:<name>", or a list: "auto, tcp:127.0.0.1:4403"
ignore_ports = []        # serial paths auto-discovery must never open
sync_clock = true        # set the node's clock from this computer on connect (local, no RF)
stats_interval_s = 60
tx_power_cap_dbm = 0     # radio's real max TX power if lower than the setting; 0 = unknown (MeshStick 1262: 22)

[web]
port = 8775              # always bound to 127.0.0.1

[ai]
endpoint = "http://127.0.0.1:8080/v1/chat/completions"
gpu_temp_limit_c = 85.0
min_mem_available_gb = 12.4

[bot]
enabled = false
allow_contacts = []      # node ids, e.g. "!a1b2c3d4"
allow_channels = []
airtime_fraction = 0.01

[flash]
library_dir = ""         # firmware library; "" means ~/.local/share/mtx/firmware
baud = 460800            # esptool speed: 115200, 230400, 460800 or 921600
protected_ports = []     # by-id paths the Flash page must never open, e.g. a companion you rely on
```

Data lives in `~/.local/share/mtx` (SQLite store, maps) and `~/.local/state/mtx` (API token, kill
switch). The web API listens on loopback only, checks the `Host` and `Origin` headers and needs the
token; `mtx open` signs the window in with a one-time code.

### Alongside MeshCore for Omarchy

This app is a sibling of [MeshCore for Omarchy](https://github.com/smfworks/meshcore-omarchy) and
can run on the same machine: `mtxd` uses port 8775, its own service, its own `mtx` data
directories and its own bar widget, and `mcxd` keeps 8765. Neither daemon opens a port the other
holds, and Meshtastic discovery ignores MeshCore boards because they do not answer its handshake.
To share one offline map, link it: `ln -s ~/.local/share/mcx/maps ~/.local/share/mtx/maps`.

## Architecture

```
node (USB / TCP / BLE) ── meshtastic lib ── MeshtasticBackend ─┐
                                                                ├─ Service ── SQLite store
              local model (127.0.0.1) ─────── Assist / Bot ─────┘     │
                                                                      ├─ aiohttp REST + WebSocket + tiles ── web UI
                                                                      └─ mtx CLI ── bar widget, menu
```

The radio sits behind a small `RadioBackend` protocol (`src/mtx/radio/base.py`). The backend uses
the official `meshtastic` Python library for the link and protobufs, but sends requests itself so
that a timeout or NAK becomes an error in the app instead of the library exiting the process.

## Honest gaps

- **Not yet tested with a real Meshtastic node or over RF.** The test suite drives the real
  `meshtastic` library over a pseudo-terminal against a protocol-level fake node, and
  `tests/test_sim.py` runs against real firmware in `meshtasticd -s` (simulated radio, no RF). No
  message has been sent to or received from another node over the air, and DM delivery ACKs,
  traceroutes, telemetry and position replies from real remote nodes are covered only by the fake.
- **BLE is experimental**: it uses the library's `BLEInterface` and has not been tested with
  hardware. USB serial and TCP are the supported links.
- **The node transmits on its own.** Meshtastic firmware sends its own NodeInfo, position and
  telemetry broadcasts on its configured intervals; this app does not change them. The airtime
  ledger sees them through `airUtilTx`.
- **Read-only radio config.** Region, preset, channels and keys are shown, not edited; use the
  official apps or CLI to change them. The app never shows or stores PSKs or channel URLs.
- No store-and-forward, range test, waypoints, canned messages or MQTT controls yet.
- **Flashing has not been tried on a real board yet.** The flash flow is tested end to end with a
  simulated esptool (its real output format), fake USB/sysfs trees and a fake UF2 drive, and the
  official builds were downloaded and verified for real, but no board has been erased or written
  with it. Until one has, keep the backup on and have a second way to flash (the official web
  flasher) handy.
- Flashing nRF52 boards needs the UF2 bootloader (all current RAK4631, T-Echo and T114 boards have
  it); serial DFU with adafruit-nrfutil is not implemented, and neither is OTA over BLE or WiFi.
- The holder check sees only your own processes. A port opened by another user's process (for
  example a root service) is not named; esptool then fails to talk to the board and the job stops.
- Jobs and plans live in the daemon's memory: restarting `mtxd` forgets them (the logs and the
  library stay). If a flash is interrupted mid-write, the board needs a full erase and install.
- The ACK rules follow the firmware: a channel message is "relayed" when another node rebroadcasts
  it (or the firmware reports success), not when every listener has it.

## Development

```bash
uv sync
uv run pytest
uv run ruff check src tests && uv run mypy

# optional, real firmware with a simulated radio (no RF):
podman run -d --rm --name mtx-sim -p 127.0.0.1:4403:4403 \
  docker.io/meshtastic/meshtasticd:latest meshtasticd -s
MTX_SIM_HOST=127.0.0.1 uv run pytest -q tests/test_sim.py
podman stop mtx-sim
```

Tests use fakes in `tests/fakes.py` and `tests/fake_firmware.py`; nothing in `src/` contains test
doubles. See [AGENTS.md](AGENTS.md) for the rules every change has to keep.

## Credits

The [Meshtastic Python library](https://github.com/meshtastic/python) (GPL-3.0-only, installed from
PyPI as a dependency, not vendored; this repo's own code is MIT, and an install that bundles the
library is also subject to the GPL), [MapLibre GL JS](https://maplibre.org) (BSD-3-Clause),
[Protomaps](https://protomaps.com) basemaps (BSD-3-Clause; map data © OpenStreetMap contributors,
ODbL).

Meshtastic® is a registered trademark of Meshtastic LLC. Meshtastic software components are
released under various licenses, see GitHub for details. No warranty is provided - use at your own
risk. This project is independent and does not use the Meshtastic logo.
