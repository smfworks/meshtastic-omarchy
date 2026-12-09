"""mtx: command-line client for mtxd."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from mtx import __version__
from mtx import config as cfg
from mtx.flash import cli as flash_cli
from mtx.paths import Paths, default_paths


class DaemonError(RuntimeError):
    pass


class Client:
    def __init__(self, paths: Paths, timeout: float = 30.0) -> None:
        self.paths = paths
        config = cfg.load(paths.config_file)
        self.base = f"http://127.0.0.1:{config.web.port}"
        self.timeout = timeout

    def token(self) -> str:
        try:
            return self.paths.token_file.read_text().strip()
        except FileNotFoundError as exc:
            raise DaemonError(
                "mtxd has not run yet (no API token); start it with: systemctl --user start mtxd"
            ) from exc

    def call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)  # noqa: S310 - fixed loopback URL
        req.add_header("Authorization", f"Bearer {self.token()}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 - fixed loopback URL
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            try:
                message = json.loads(exc.read()).get("error", exc.reason)
            except (ValueError, AttributeError):
                message = exc.reason
            raise DaemonError(str(message)) from exc
        except (urllib.error.URLError, ConnectionError, TimeoutError) as exc:
            raise DaemonError("mtxd is not running (systemctl --user start mtxd)") from exc
        return json.loads(raw) if raw else None


def _print(data: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, default=str))


def resolve_peer(client: Client, kind: str, peer: str) -> str:
    """Channel index or name -> index; node id, long or short name -> node id."""
    if kind == "channel":
        if peer.isdigit():
            return peer
        for ch in client.call("GET", "/api/channels"):
            if ch["name"].lower() == peer.lower().lstrip("#"):
                return str(ch["idx"])
        raise DaemonError(f"no channel named {peer!r}")
    nodes = client.call("GET", "/api/nodes")
    want = peer.lower()
    if want.startswith("!"):
        exact = [n for n in nodes if n["id"] == want]
        if exact:
            return str(exact[0]["id"])
    by_name = [n for n in nodes if want in (n["long_name"].lower(), n["short_name"].lower())]
    if len(by_name) == 1:
        return str(by_name[0]["id"])
    if len(by_name) > 1:
        raise DaemonError(f"{peer!r} matches {len(by_name)} nodes; use the node id (mtx nodes)")
    raise DaemonError(f"{peer!r} is not in the node list (mtx nodes)")


def cmd_status(client: Client, args: argparse.Namespace) -> int:
    try:
        st = client.call("GET", "/api/status")
    except DaemonError as exc:
        if args.json:
            print(json.dumps({"running": False, "error": str(exc)}))
            return 0
        raise
    st["running"] = True
    if args.json:
        print(json.dumps(st, default=str))
        return 0
    me = st.get("self") or {}
    lora = me.get("lora") or {}
    link = "connected" if st["connected"] else "offline"
    print(f"mtxd      running, radio {link} (link: {st.get('link', 'auto')})")
    if st.get("last_error"):
        print(f"error     {st['last_error']}")
    dev = st.get("device")
    if dev:
        print(f"device    {dev['model']} firmware {dev['firmware']} over {dev['link']}")
    if me:
        print(f"node      {me['long_name']} ({me['short_name']}) {me['id']}")
        modem = f"{lora['modem_preset']} preset" if lora.get("use_preset") else "custom modem"
        print(
            f"lora      {lora.get('region')} {modem}: BW{lora.get('bw_khz')} SF{lora.get('sf')} "
            f"CR4/{lora.get('cr')}, hop limit {lora.get('hop_limit')}"
            + ("" if lora.get("tx_enabled", True) else ", TX DISABLED")
        )
        tx = lora.get("tx_power") or {}
        if tx.get("text"):
            print(f"tx power  {tx['text']}")
        if me.get("lat") or me.get("lon"):
            print(f"position  {me['lat']:.5f}, {me['lon']:.5f}")
    if st.get("battery_level") is not None:
        level = st["battery_level"]
        print(f"battery   {'external power' if level > 100 else f'{level}%'}")
    if st.get("channel_utilization") is not None:
        print(f"channel   {st['channel_utilization']:.1f}% utilization")
    air = st["airtime"]
    fw = st.get("air_util_tx")
    print(
        f"airtime   {air['used_s']:.1f}s in the last hour ({air['duty_pct']:.2f}%), "
        f"bot {air['bot_used_s']:.1f}/{air['bot_budget_s']:.0f}s"
        + (f", firmware airUtilTx {fw:.2f}%" if fw is not None else "")
    )
    print(f"nodes     {st['nodes']}")
    bot = st["bot"]
    state = "KILLED" if bot["killed"] else ("on" if bot["active"] else "off")
    print(
        f"ai bot    {state}; nodes {len(bot['allow_contacts'])}, "
        f"channels {', '.join(bot['allow_channels']) or 'none'}"
    )
    maps = st.get("maps", {})
    if maps.get("state") != "absent":
        print(
            f"maps      {maps['state']} {maps['chunks_done']}/{maps['chunks_total']} chunks, "
            f"{maps['bytes_done'] / 1e9:.1f} GB"
        )
    return 0


def cmd_widget(client: Client, args: argparse.Namespace) -> int:
    """One JSON line for the bar widget."""
    try:
        st = client.call("GET", "/api/status")
    except DaemonError:
        print(json.dumps({"running": False, "connected": False}))
        return 0
    print(
        json.dumps(
            {
                "running": True,
                "connected": st["connected"],
                "name": (st.get("self") or {}).get("long_name", ""),
                "id": (st.get("self") or {}).get("id", ""),
                "nodes": st["nodes"],
                "recent": st["unread_hint"],
                "battery_level": st.get("battery_level"),
                "channel_utilization": st.get("channel_utilization"),
                "duty_pct": st["airtime"]["duty_pct"],
                "bot": "killed" if st["bot"]["killed"] else ("on" if st["bot"]["active"] else "off"),
            }
        )
    )
    return 0


def cmd_open(client: Client, args: argparse.Namespace) -> int:
    url = client.call("POST", "/api/login-code")["url"]
    for launcher in ("omarchy-launch-webapp", "xdg-open"):
        exe = shutil.which(launcher)
        if exe:
            subprocess.Popen(  # noqa: S603 - fixed launcher and loopback URL
                [exe, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
            )
            return 0
    print(f"Open {client.base} after signing in at /login (token in {client.paths.token_file})")
    return 1


def cmd_nodes(client: Client, args: argparse.Namespace) -> int:
    rows = client.call("GET", "/api/nodes")
    if args.json:
        _print(rows, True)
        return 0
    if not rows:
        print("no nodes yet (they appear as the radio hears them)")
    for n in rows:
        away = n["hops_away"]
        hops = "—" if away is None else "direct" if away == 0 else f"{away} hop{'s' if away > 1 else ''}"
        snr = "—" if n["snr"] is None else f"{n['snr']:.1f}dB"
        pos = f"{n['lat']:.4f},{n['lon']:.4f}" if n["lat"] or n["lon"] else "no position"
        print(f"{n['id']}  {n['short_name']:<5} {hops:<7} {snr:<7} {pos:<20} {n['long_name']}")
    return 0


def cmd_ports(client: Client | None, args: argparse.Namespace) -> int:
    """Serial devices auto-discovery would consider, without opening any of them."""
    from mtx.radio import discovery

    config = cfg.load(default_paths().config_file)
    ports = cfg.list_candidate_ports()
    busy = discovery.ports_in_use(ports)
    ignored = {discovery._real(p) for p in config.radio.ignore_ports}
    print(f"radio.port = {config.radio.port}")
    if not ports:
        print('no USB serial devices (plug in a Meshtastic radio, or set radio.port = "tcp:<host>")')
    for path in ports:
        real = discovery._real(path)
        note = (
            "ignored (radio.ignore_ports)"
            if real in ignored or path in config.radio.ignore_ports
            else "open in another program, left alone"
            if real in busy
            else "will be probed with the Meshtastic handshake"
        )
        print(f"{path} -> {real}: {note}")
    return 0


def cmd_channels(client: Client, args: argparse.Namespace) -> int:
    rows = client.call("GET", "/api/channels")
    if args.json:
        _print(rows, True)
        return 0
    for ch in rows:
        public = "public" if ch["is_public"] else "private"
        print(f"{ch['idx']:>2}  {ch['name']:<16} {ch['role'].lower():<10} {ch['encryption']:<12} {public}")
    return 0


def cmd_messages(client: Client, args: argparse.Namespace) -> int:
    peer = resolve_peer(client, args.kind, args.peer)
    rows = client.call("GET", f"/api/messages?kind={args.kind}&peer={peer}")
    if args.json:
        _print(rows, True)
        return 0
    for m in rows:
        arrow = ">" if m["direction"] == "out" else "<"
        status = f" [{m['status']}]" if m["direction"] == "out" else ""
        who = "" if m["direction"] == "out" else f"{m['sender'] or m['sender_id']}: "
        print(f"{arrow} {who}{m['text']}{status}")
    return 0


def cmd_send(client: Client, args: argparse.Namespace) -> int:
    peer = resolve_peer(client, args.kind, args.peer)
    text = " ".join(args.text)
    est = client.call("POST", "/api/estimate", {"kind": args.kind, "peer": peer, "text": text})
    body = {"kind": args.kind, "peer": peer, "text": text, "confirm_public": args.confirm_public}
    msg = client.call("POST", "/api/send", body)
    print(
        f"sent ({est['bytes']}/{est['limit']} bytes, ~{est['airtime_s']:.2f}s on air), "
        f"status {msg.get('status')}"
    )
    return 0


def cmd_node(client: Client, args: argparse.Namespace) -> int:
    ident = resolve_peer(client, "dm", args.peer)
    if not args.yes:
        print(f"This transmits a {args.action} request to {ident}. Re-run with --yes to send.")
        return 1
    result = client.call("POST", f"/api/node/{ident}/request/{args.action}")
    if args.action == "traceroute" and not args.json:

        def leg(hops: list[dict[str, Any]], snrs: list[float | None]) -> str:
            parts = []
            for i, hop in enumerate(hops):
                snr = snrs[i - 1] if 0 < i <= len(snrs) else None
                parts.append(hop["name"] + (f" ({snr} dB)" if snr is not None else ""))
            return " -> ".join(parts)

        print("towards: " + leg(result["towards"], result["snr_towards"]))
        print("back:    " + (leg(result["back"], result["snr_back"]) if result["back"] else "(not reported)"))
        return 0
    print(json.dumps(result, indent=2, default=str))
    return 0


def cmd_bot(client: Client, args: argparse.Namespace) -> int:
    if args.action == "active":
        try:
            return 0 if client.call("GET", "/api/status")["bot"]["active"] else 1
        except DaemonError:
            return 1
    st = client.call("GET", "/api/status")["bot"]
    if args.action == "status":
        print(json.dumps(st, indent=2))
        return 0
    if args.action == "kill":
        client.call("POST", "/api/bot/kill")
        print("ai bot killed (mtx bot revive to clear)")
        return 0
    if args.action == "revive":
        client.call("POST", "/api/bot/revive")
        print("kill switch cleared")
        return 0
    if args.action in ("on", "off"):
        client.call("POST", "/api/bot", {"enabled": args.action == "on"})
        print(f"ai bot {args.action}")
        return 0
    if not args.value:
        raise DaemonError(f"mtx bot {args.action} needs a value")
    if args.action in ("allow-node", "deny-node"):
        values = list(st["allow_contacts"])
        ident = resolve_peer(client, "dm", args.value) if args.action == "allow-node" else args.value.lower()
        values = [*values, ident] if args.action == "allow-node" else [v for v in values if v != ident]
        client.call("POST", "/api/bot", {"allow_contacts": sorted(set(values))})
    else:
        values = list(st["allow_channels"])
        values = (
            [*values, args.value]
            if args.action == "allow-channel"
            else [v for v in values if v.lower() != args.value.lower()]
        )
        client.call("POST", "/api/bot", {"allow_channels": sorted(set(values))})
    print(json.dumps(client.call("GET", "/api/status")["bot"], indent=2))
    return 0


def cmd_maps(client: Client | None, args: argparse.Namespace, paths: Paths) -> int:
    from mtx.maps import download as dl

    out_dir = paths.maps_dir / "us"
    if args.action == "status":
        print(json.dumps(dl.status(out_dir), indent=2))
        return 0
    if args.action == "assets":
        from mtx.maps.assets import install_assets

        install_assets(paths.maps_dir / "assets")
        return 0
    paths.ensure()
    dl.download(
        out_dir, maxzoom=args.maxzoom, floor=int(args.floor_gb * 1024**3), log=lambda m: print(m, flush=True)
    )
    return 0


def cmd_omarchy(args: argparse.Namespace) -> int:
    from mtx import omarchy

    mtx = shutil.which("mtx") or str(Path.home() / ".local/bin/mtx")
    menu = omarchy.config_home() / "omarchy" / "extensions" / "omarchy-menu.jsonc"
    apps = omarchy.data_home() / "applications"
    desktop = apps / "meshtastic-omarchy.desktop"
    icon = omarchy.data_home() / "icons" / "meshtastic-omarchy.svg"
    if args.action == "install":
        share = Path(args.share)
        menu.parent.mkdir(parents=True, exist_ok=True)
        current = menu.read_text() if menu.exists() else "{\n}\n"
        menu.write_text(omarchy.install_menu(current, mtx))
        icon.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(share / "icon.svg", icon)
        apps.mkdir(parents=True, exist_ok=True)
        desktop.write_text(omarchy.desktop_entry(mtx, icon))
        target = omarchy.install_plugin(share / "plugin" / omarchy.PLUGIN_ID, enable=not args.no_bar)
        print(f"menu entries in {menu}\nlauncher {desktop}\nbar widget {target}")
        return 0
    if menu.exists():
        menu.write_text(omarchy.remove_menu(menu.read_text()))
    desktop.unlink(missing_ok=True)
    icon.unlink(missing_ok=True)
    if shutil.which("omarchy-plugin-disable"):
        subprocess.run(["omarchy-plugin-disable", omarchy.PLUGIN_ID], check=False)  # noqa: S603, S607 - fixed Omarchy tool
    plugin = omarchy.config_home() / "omarchy" / "plugins" / omarchy.PLUGIN_ID
    if plugin.is_symlink():
        plugin.unlink()
    shutil.rmtree(plugin, ignore_errors=True)
    print("removed Meshtastic menu entries, launcher and bar widget")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mtx", description="Meshtastic for Omarchy")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("status", help="daemon and radio status")
    s.add_argument("--json", action="store_true")
    sub.add_parser("widget", help="one-line JSON for the bar widget")
    sub.add_parser("open", help="open the web app")
    sub.add_parser("ports", help="serial devices auto-discovery would probe (opens nothing)")
    for name in ("nodes", "channels"):
        c = sub.add_parser(name)
        c.add_argument("--json", action="store_true")
    m = sub.add_parser("messages", help="show a conversation")
    m.add_argument("kind", choices=["dm", "channel"])
    m.add_argument("peer", help="node id or name, or channel index/name")
    m.add_argument("--json", action="store_true")
    snd = sub.add_parser("send", help="send a message (transmits)")
    snd.add_argument("kind", choices=["dm", "channel"])
    snd.add_argument("peer")
    snd.add_argument("text", nargs="+")
    snd.add_argument(
        "--confirm-public", action="store_true", help="required on the primary or a public channel"
    )
    n = sub.add_parser("node", help="request telemetry, position or a traceroute from a node (transmits)")
    n.add_argument("action", choices=["telemetry", "position", "traceroute"])
    n.add_argument("peer")
    n.add_argument("--yes", action="store_true", help="confirm the transmission")
    n.add_argument("--json", action="store_true")
    b = sub.add_parser("bot", help="AI bot controls")
    b.add_argument(
        "action",
        choices=[
            "status",
            "active",
            "on",
            "off",
            "kill",
            "revive",
            "allow-node",
            "deny-node",
            "allow-channel",
            "deny-channel",
        ],
    )
    b.add_argument("value", nargs="?")
    mp = sub.add_parser("maps", help="offline US map")
    mp.add_argument("action", choices=["status", "download", "assets"])
    mp.add_argument("--maxzoom", type=int, default=15)
    mp.add_argument("--floor-gb", type=float, default=50.0, help="free space to always keep")
    om = sub.add_parser("omarchy", help="install or remove the menu entries, launcher and bar widget")
    om.add_argument("action", choices=["install", "remove"])
    default_share = str(Path.home() / ".local/share/mtx/share")
    om.add_argument("--share", default=default_share, help="installed share dir")
    om.add_argument("--no-bar", action="store_true", help="copy the widget but do not add it to the bar")
    flash_cli.add_parser(sub, "mtx")
    return p


COMMANDS = {
    "status": cmd_status,
    "widget": cmd_widget,
    "open": cmd_open,
    "nodes": cmd_nodes,
    "channels": cmd_channels,
    "messages": cmd_messages,
    "send": cmd_send,
    "node": cmd_node,
    "bot": cmd_bot,
    "flash": flash_cli.run,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    paths = default_paths()
    try:
        if args.cmd == "maps":
            return cmd_maps(None, args, paths)
        if args.cmd == "omarchy":
            return cmd_omarchy(args)
        if args.cmd == "ports":
            return cmd_ports(None, args)
        return COMMANDS[args.cmd](Client(paths), args)
    except (DaemonError, cfg.ConfigError, flash_cli.FlashCliError) as exc:
        print(f"mtx: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
