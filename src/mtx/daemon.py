"""mtxd: the long-running Meshtastic daemon."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import subprocess

from aiohttp import web

from mtx import __version__
from mtx import config as cfg
from mtx.ai.llm import LocalChatModel
from mtx.flash.catalog import Catalog
from mtx.flash.library import Library
from mtx.flash.manager import Flasher
from mtx.paths import default_paths
from mtx.radio.meshtastic_backend import MeshtasticBackend
from mtx.service import Service
from mtx.web import WebApp, load_or_create_token

log = logging.getLogger("mtxd")


def start_meshtasticd_if_stick() -> str:
    """Ask the user systemd manager to start meshtasticd (fixed unit name, no shell). Its
    ExecCondition skips the start when the MeshStick is absent. Returns a short status word."""
    exe = shutil.which("systemctl")
    if exe is None:
        return "no systemctl"
    try:
        done = subprocess.run(  # noqa: S603 - fixed argv, no user input
            [exe, "--user", "--no-block", "start", "meshtasticd.service"],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "start failed"
    return "start requested" if done.returncode == 0 else "start failed"


async def serve() -> None:
    paths = default_paths()
    paths.ensure()
    config = cfg.load(paths.config_file)
    if not paths.config_file.exists():
        cfg.save(paths.config_file, config)
    token = load_or_create_token(paths.token_file)
    backend = MeshtasticBackend(
        cfg.parse_targets(config.radio.port),
        connect_timeout_s=config.radio.connect_timeout_s,
        request_timeout_s=config.radio.request_timeout_s,
        ignore_ports=config.radio.ignore_ports,
    )
    service = Service(config, paths, backend, LocalChatModel(config.ai))
    service.stick_starter = start_meshtasticd_if_stick
    library = Library(config.flash.library_path(paths.firmware_dir), "mtx")
    library.ensure()
    flasher = Flasher(
        library=library,
        catalog=Catalog(library),
        radio=service,
        publish=service.publish,
        protected_ports=config.flash.protected_ports,
        baud=config.flash.baud,
        cli="mtx",
    )
    webapp = WebApp(service, paths, token, config.web.port, flasher)
    runner = web.AppRunner(webapp.build(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, config.web.host, config.web.port)
    await site.start()
    url = f"http://127.0.0.1:{config.web.port}"
    paths.endpoint_file.write_text(json.dumps({"url": url, "pid": os.getpid(), "version": __version__}))
    log.info("mtxd %s listening on %s", __version__, url)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    radio_task = asyncio.create_task(service.run())
    await stop.wait()
    log.info("stopping")
    await flasher.close()
    await service.stop()
    radio_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await radio_task
    webapp.tiles.close()
    await runner.cleanup()
    service.store.close()
    paths.endpoint_file.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(prog="mtxd", description="Meshtastic daemon for Omarchy")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("meshtastic").setLevel(logging.WARNING)
    asyncio.run(serve())


if __name__ == "__main__":
    main()
