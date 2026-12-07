"""``<app> flash ...``: the Flash page from a terminal. Talks to the local daemon's API."""

from __future__ import annotations

import argparse
import json
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Protocol

from .manager import MAX_UPLOAD_BYTES
from .plan import BAUDS, MODES
from .support import SUPPORT


class ApiClient(Protocol):
    base: str

    def token(self) -> str: ...

    def call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any: ...


class FlashCliError(RuntimeError):
    pass


def add_parser(sub: Any, app: str) -> None:
    f = sub.add_parser("flash", help="flash firmware onto a board (works offline from the local library)")
    fs = f.add_subparsers(dest="flash_cmd", required=True)
    d = fs.add_parser("devices", help="attached serial ports, UF2 drives and small removable disks")
    d.add_argument("--json", action="store_true")
    dt = fs.add_parser("detect", help="ask an ESP32 board's chip what it is (resets the board)")
    dt.add_argument("device")
    dt.add_argument("--yes", action="store_true", help="confirm the board may be reset")
    mo = fs.add_parser("mount", help="mount a UF2 bootloader drive (udisks)")
    mo.add_argument("dev", help="block device, e.g. /dev/sdb")
    b = fs.add_parser("builds", help="firmware in the local library")
    b.add_argument("--json", action="store_true")
    im = fs.add_parser("import", help="add firmware files from disk to the library")
    im.add_argument("files", nargs="+", type=Path)
    for opt in ("board", "version", "variant"):
        im.add_argument(f"--{opt}")
    fs.add_parser("rescan", help="index files copied into the library's import/ folder")
    de = fs.add_parser("delete", help="remove a build from the library")
    de.add_argument("build")
    de.add_argument("--yes", action="store_true")
    on = fs.add_parser("online", help="official releases (cached list; --refresh needs internet)")
    on.add_argument("--refresh", action="store_true")
    on.add_argument("--json", action="store_true")
    bo = fs.add_parser("boards", help="boards in an official release")
    bo.add_argument("tag")
    dl = fs.add_parser("download", help="download official builds into the library")
    dl.add_argument("tag")
    dl.add_argument("boards", nargs="+")
    dl.add_argument("--variant", action="append", dest="variants")
    fs.add_parser("recommended", help="download the recommended set from the latest stable release")
    pl = fs.add_parser("plan", help="review exactly what a flash would do (changes nothing)")
    pl.add_argument("--build", required=True)
    pl.add_argument("--device", required=True, help="serial port (by-id path) or UF2 drive mount point")
    pl.add_argument("--mode", choices=MODES, default="full")
    pl.add_argument(
        "--backup", action="store_true", help="ESP32: read the whole flash into the library first"
    )
    pl.add_argument("--enter-bootloader", action="store_true", help="UF2: 1200-baud touch on the serial port")
    pl.add_argument("--baud", type=int, choices=BAUDS)
    pl.add_argument("--json", action="store_true")
    r = fs.add_parser("run", help="run a reviewed plan (asks you to type its confirmation phrase)")
    r.add_argument("plan")
    r.add_argument("--confirm", help="the confirmation phrase, for scripts")
    fs.add_parser("jobs", help="recent flash and download jobs")
    lg = fs.add_parser("logs", help="flash logs, or one log")
    lg.add_argument("name", nargs="?")
    fs.add_parser("support", help="which boards and methods are supported and tested")
    f.set_defaults(flash_app=app)


def _mb(n: int) -> str:
    return f"{n / 1e6:.1f} MB"


def _upload(client: ApiClient, files: list[Path], fields: dict[str, str]) -> Any:
    boundary = "----flash" + secrets.token_hex(12)
    parts: list[bytes] = []
    total = 0
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )
    for path in files:
        data = path.read_bytes()
        total += len(data)
        if total > MAX_UPLOAD_BYTES:
            raise FlashCliError(f"files are larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB together")
        safe = path.name.replace('"', "")
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{safe}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n".encode()
            + data
            + b"\r\n"
        )
    body = b"".join(parts) + f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(client.base + "/api/flash/import", data=body, method="POST")  # noqa: S310 - loopback
    req.add_header("Authorization", f"Bearer {client.token()}")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:  # noqa: S310 - fixed loopback URL
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        try:
            message = json.loads(exc.read()).get("error", exc.reason)
        except (ValueError, AttributeError):
            message = exc.reason
        raise FlashCliError(str(message)) from exc


def _wait(client: ApiClient, job: dict[str, Any]) -> int:
    last = ""
    seen = 0
    while True:
        job = client.call("GET", f"/api/flash/jobs/{job['id']}")
        for line in job["lines"][seen:]:
            print(line)
        seen = len(job["lines"])
        pct = f" {job['progress'] * 100:.0f}%" if job.get("progress") is not None else ""
        status = f"[{job['state']}] {job['stage']}{pct}"
        if status != last and sys.stderr.isatty():
            print(f"\r{status:<70}", end="", file=sys.stderr, flush=True)
            last = status
        if job["state"] != "running":
            if sys.stderr.isatty():
                print(file=sys.stderr)
            break
        time.sleep(0.5)
    if job["state"] == "failed":
        print(f"failed: {job['error']}", file=sys.stderr)
        return 1
    for key, value in job.get("result", {}).items():
        print(f"{key}: {value}")
    if job.get("log_name"):
        print(f"log: {job['log_name']}")
    return 0


def _print_plan(plan: dict[str, Any]) -> None:
    print(f"plan {plan['id']} (valid 15 minutes)")
    print(f"  board     {plan['board_name']} ({plan['board']}, {plan['platform']})")
    print(f"  firmware  {plan['version']} {plan['variant']}")
    print(f"  device    {plan['device_label']}")
    print(f"  method    {plan['method']}, mode {plan['mode']}{', FULL ERASE' if plan['erase'] else ''}")
    print(f"  backup    {'yes' if plan['backup'] else 'no'}")
    print("  steps:")
    for step in plan["steps"]:
        print(f"    - {step}")
    for w in plan["warnings"]:
        print(f"  WARNING: {w}")
    for n in plan["notes"]:
        print(f"  note: {n}")
    print(f"To run it: flash run {plan['id']}  (you will type: {plan['confirm_phrase']})")


def run(client: ApiClient, args: argparse.Namespace) -> int:
    cmd = args.flash_cmd
    if cmd == "support":
        for row in SUPPORT:
            print(f"{row['family']}\n  method: {row['method']}\n  status: {row['status']}")
            if row["examples"]:
                print(f"  boards: {row['examples']}")
        return 0
    if cmd == "devices":
        data = client.call("GET", "/api/flash/devices")
        if args.json:
            print(json.dumps(data, indent=2))
            return 0
        for d in data["serial"]:
            tags = []
            if d["protected"]:
                tags.append("PROTECTED: never opened")
            if d["held_by"]:
                tags.append("open in " + ", ".join(d["held_by"]))
            print(
                f"{d['path']}\n  {d['bridge']} [{d['vid']}:{d['pid']}] {d['family']}; boards: {d['boards']}"
            )
            if tags:
                print("  " + "; ".join(tags))
        for u in data["uf2"]:
            print(f"UF2 drive {u['mount']}: {u['model']} ({u['board_id']})")
        for blk in data["block"]:
            print(
                f"disk {blk['dev']} {blk['label']} {_mb(blk['size_bytes'])} "
                f"mounted at {blk['mounted_at'] or '-'}"
            )
        if not (data["serial"] or data["uf2"] or data["block"]):
            print("no boards attached")
        return 0
    if cmd == "detect":
        if not args.yes:
            raise FlashCliError("detecting resets the board; add --yes to go ahead")
        print(json.dumps(client.call("POST", "/api/flash/detect", {"device": args.device}), indent=2))
        return 0
    if cmd == "mount":
        print(client.call("POST", "/api/flash/mount", {"dev": args.dev})["mount"])
        return 0
    if cmd == "builds":
        data = client.call("GET", "/api/flash/builds")
        if args.json:
            print(json.dumps(data, indent=2))
            return 0
        lib = data["library"]
        print(f"library {lib['path']} ({_mb(lib['usage_bytes'])}); drop files in {lib['import_dir']}")
        for b in data["builds"]:
            roles = ",".join(f["role"] for f in b["files"])
            print(
                f"{b['id']}  {b['board']:<24} {b['version']:<22} {b['variant']:<20} {roles} {_mb(b['size'])}"
            )
        return 0
    if cmd == "import":
        fields = {k: v for k in ("board", "version", "variant") if (v := getattr(args, k))}
        data = _upload(client, args.files, fields)
        for b in data["added"]:
            print(f"added {b['id']} {b['board']} {b['version']} ({b['source']['verified']})")
        return 0
    if cmd == "rescan":
        data = client.call("POST", "/api/flash/rescan", {})
        for b in data["added"]:
            print(f"added {b['id']} {b['board']} {b['version']}")
        for reason in data["skipped"]:
            print(f"skipped {reason}")
        if not data["added"] and not data["skipped"]:
            print("nothing to import in the import folder")
        return 0
    if cmd == "delete":
        if not args.yes:
            raise FlashCliError("add --yes to delete the build from the library")
        client.call("DELETE", f"/api/flash/builds/{args.build}")
        print("deleted")
        return 0
    if cmd == "online":
        data = client.call(
            "POST" if args.refresh else "GET",
            f"/api/flash/online{'/refresh' if args.refresh else ''}",
            {} if args.refresh else None,
        )
        if args.json:
            print(json.dumps(data, indent=2))
            return 0
        if data["fetched_at"] is None:
            print("no cached release list; run with --refresh (needs internet)")
            return 0
        print(
            f"{data['source']} (list from "
            f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(data['fetched_at']))})"
        )
        for r in data["releases"]:
            print(
                f"  {r['tag']:<28} {'prerelease' if r['prerelease'] else 'stable':<10} "
                f"{r['published_at'][:10]}"
            )
        return 0
    if cmd == "boards":
        data = client.call("GET", f"/api/flash/online/boards?tag={urllib.parse.quote(args.tag)}")
        for b in data["boards"]:
            print(f"{b['board']:<32} {b['platform']:<10} {', '.join(b['variants'])}")
        return 0
    if cmd == "download":
        body: dict[str, Any] = {"tag": args.tag, "boards": args.boards}
        if args.variants:
            body["variants"] = args.variants
        return _wait(client, client.call("POST", "/api/flash/download", body))
    if cmd == "recommended":
        return _wait(client, client.call("POST", "/api/flash/recommended", {}))
    if cmd == "plan":
        body = {
            "build": args.build,
            "device": args.device,
            "mode": args.mode,
            "backup": args.backup,
            "enter_bootloader": args.enter_bootloader,
        }
        if args.baud:
            body["baud"] = args.baud
        plan = client.call("POST", "/api/flash/plan", body)
        if args.json:
            print(json.dumps(plan, indent=2))
        else:
            _print_plan(plan)
        return 0
    if cmd == "run":
        confirm = args.confirm
        if confirm is None:
            if not sys.stdin.isatty():
                raise FlashCliError("type the confirmation phrase at a terminal, or pass --confirm")
            confirm = input("Type the plan's confirmation phrase to flash: ")
        return _wait(client, client.call("POST", "/api/flash/run", {"plan": args.plan, "confirm": confirm}))
    if cmd == "jobs":
        for j in client.call("GET", "/api/flash/jobs"):
            print(f"{j['id']} {j['kind']:<8} {j['state']:<8} {j['title']} {j['error']}")
        return 0
    if cmd == "logs":
        if args.name:
            req_path = f"/api/flash/logs/{args.name}"
            req = urllib.request.Request(client.base + req_path)  # noqa: S310 - fixed loopback URL
            req.add_header("Authorization", f"Bearer {client.token()}")
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - fixed loopback URL
                    print(resp.read().decode(errors="replace"), end="")
            except urllib.error.HTTPError as exc:
                raise FlashCliError(f"no log {args.name!r}") from exc
            return 0
        for entry in client.call("GET", "/api/flash/logs"):
            print(f"{entry['name']}  {entry['size']} bytes")
        return 0
    raise FlashCliError(f"unknown flash command {cmd}")
