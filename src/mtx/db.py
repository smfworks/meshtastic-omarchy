"""SQLite store for nodes, positions, messages, telemetry and audit logs.

Channel keys and node keys are never written here.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from mtx.radio.base import Channel, Node, node_id

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS nodes (
    id TEXT PRIMARY KEY,
    num INTEGER NOT NULL,
    long_name TEXT NOT NULL DEFAULT '',
    short_name TEXT NOT NULL DEFAULT '',
    hw_model TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    lat REAL NOT NULL DEFAULT 0,
    lon REAL NOT NULL DEFAULT 0,
    alt REAL NOT NULL DEFAULT 0,
    position_time INTEGER NOT NULL DEFAULT 0,
    last_heard INTEGER NOT NULL DEFAULT 0,
    snr REAL,
    hops_away INTEGER,
    battery_level INTEGER,
    voltage REAL,
    channel_utilization REAL,
    air_util_tx REAL,
    via_mqtt INTEGER NOT NULL DEFAULT 0,
    is_favorite INTEGER NOT NULL DEFAULT 0,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    on_radio INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS channels (
    idx INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    encryption TEXT NOT NULL,
    is_public INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('dm', 'channel')),
    direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    peer TEXT NOT NULL,
    sender TEXT NOT NULL DEFAULT '',
    sender_id TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    sender_ts INTEGER NOT NULL DEFAULT 0,
    at REAL NOT NULL,
    snr REAL,
    rssi REAL,
    hops INTEGER,
    channel INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    packet_id INTEGER NOT NULL DEFAULT 0,
    pki INTEGER NOT NULL DEFAULT 0,
    ai INTEGER NOT NULL DEFAULT 0,
    dedupe TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS messages_peer ON messages(kind, peer, at);
CREATE INDEX IF NOT EXISTS messages_packet ON messages(packet_id);
CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    node TEXT NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    alt REAL,
    at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS positions_node ON positions(node, at);
CREATE TABLE IF NOT EXISTS traceroutes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    node TEXT NOT NULL,
    route TEXT NOT NULL,
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS telemetry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    node TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS rx_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    snr REAL,
    rssi REAL,
    size INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS airtime (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    seconds REAL NOT NULL,
    source TEXT NOT NULL,
    what TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ai_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    action TEXT NOT NULL,
    peer TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS radio_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    payload TEXT NOT NULL
);
"""

RX_LOG_KEEP = 20000
STATS_KEEP = 20000
POSITIONS_KEEP_PER_NODE = 500
NODE_FIELDS = (
    "num",
    "long_name",
    "short_name",
    "hw_model",
    "role",
    "lat",
    "lon",
    "alt",
    "position_time",
    "last_heard",
    "snr",
    "hops_away",
    "battery_level",
    "voltage",
    "channel_utilization",
    "air_util_tx",
    "via_mqtt",
    "is_favorite",
)


class Store:
    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        self.conn = sqlite3.connect(self.path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self.conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),)
        )

    def close(self) -> None:
        self.conn.close()

    @staticmethod
    def _rows(cur: sqlite3.Cursor) -> list[dict[str, Any]]:
        return [dict(r) for r in cur.fetchall()]

    # -- nodes ---------------------------------------------------------------
    def sync_nodes(self, nodes: Iterable[Node], now: float | None = None) -> None:
        """Mirror the radio's node DB. Nodes the radio forgot stay, marked off-radio."""
        now = now or time.time()
        ids = []
        cols = ",".join(NODE_FIELDS)
        marks = ",".join("?" for _ in NODE_FIELDS)
        updates = ",".join(f"{c}=excluded.{c}" for c in NODE_FIELDS)
        with self.conn:
            for n in nodes:
                ids.append(n.id)
                data = asdict(n)
                values = [int(v) if isinstance(v, bool) else v for v in (data[c] for c in NODE_FIELDS)]
                self.conn.execute(
                    f"""INSERT INTO nodes(id, {cols}, first_seen, last_seen, on_radio)
                        VALUES (?, {marks}, ?, ?, 1)
                        ON CONFLICT(id) DO UPDATE SET {updates}, last_seen=excluded.last_seen, on_radio=1""",  # noqa: S608 - code-defined columns
                    (n.id, *values, now, now),
                )
            if ids:
                placeholders = ",".join("?" for _ in ids)
                self.conn.execute(f"UPDATE nodes SET on_radio=0 WHERE id NOT IN ({placeholders})", ids)  # noqa: S608
            else:
                self.conn.execute("UPDATE nodes SET on_radio=0")

    @staticmethod
    def _node_row(r: dict[str, Any]) -> dict[str, Any]:
        for flag in ("via_mqtt", "is_favorite", "on_radio"):
            r[flag] = bool(r[flag])
        return r

    def nodes(self) -> list[dict[str, Any]]:
        rows = self._rows(self.conn.execute("SELECT * FROM nodes ORDER BY last_heard DESC, long_name"))
        return [self._node_row(r) for r in rows]

    def node(self, ident: str) -> dict[str, Any] | None:
        rows = self._rows(self.conn.execute("SELECT * FROM nodes WHERE id=?", (ident.lower(),)))
        return self._node_row(rows[0]) if rows else None

    def nodes_by_name(self, name: str) -> list[dict[str, Any]]:
        rows = self._rows(
            self.conn.execute(
                "SELECT * FROM nodes WHERE lower(long_name)=lower(?) OR lower(short_name)=lower(?)",
                (name, name),
            )
        )
        return [self._node_row(r) for r in rows]

    def add_position(
        self, num: int, lat: float, lon: float, alt: float | None, at: float | None = None
    ) -> None:
        ident = node_id(num)
        at = at or time.time()
        last = self.conn.execute(
            "SELECT lat, lon FROM positions WHERE node=? ORDER BY id DESC LIMIT 1", (ident,)
        ).fetchone()
        if last is not None and abs(last["lat"] - lat) < 1e-6 and abs(last["lon"] - lon) < 1e-6:
            return
        self.conn.execute(
            "INSERT INTO positions(node, lat, lon, alt, at) VALUES (?, ?, ?, ?, ?)",
            (ident, lat, lon, alt, at),
        )
        self.conn.execute(
            """DELETE FROM positions WHERE node=? AND id NOT IN
               (SELECT id FROM positions WHERE node=? ORDER BY id DESC LIMIT ?)""",
            (ident, ident, POSITIONS_KEEP_PER_NODE),
        )

    def positions(self, ident: str, limit: int = 200) -> list[dict[str, Any]]:
        rows = self._rows(
            self.conn.execute("SELECT * FROM positions WHERE node=? ORDER BY id DESC LIMIT ?", (ident, limit))
        )
        return list(reversed(rows))

    def add_traceroute(self, ident: str, route: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO traceroutes(node, route, at) VALUES (?, ?, ?)",
            (ident, json.dumps(route), time.time()),
        )

    def traceroutes(self, ident: str, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._rows(
            self.conn.execute(
                "SELECT * FROM traceroutes WHERE node=? ORDER BY id DESC LIMIT ?", (ident, limit)
            )
        )
        for r in rows:
            r["route"] = json.loads(r["route"])
        return rows

    # -- channels ------------------------------------------------------------
    def sync_channels(self, channels: Iterable[Channel]) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM channels")
            for ch in channels:
                self.conn.execute(
                    "INSERT INTO channels(idx, name, role, encryption, is_public) VALUES (?, ?, ?, ?, ?)",
                    (ch.index, ch.name, ch.role, ch.encryption, int(ch.is_public)),
                )

    def channels(self) -> list[dict[str, Any]]:
        rows = self._rows(self.conn.execute("SELECT * FROM channels ORDER BY idx"))
        for r in rows:
            r["is_public"] = bool(r["is_public"])
        return rows

    def channel(self, idx: int) -> dict[str, Any] | None:
        rows = [r for r in self.channels() if r["idx"] == idx]
        return rows[0] if rows else None

    # -- messages ----------------------------------------------------------
    def add_message(self, **m: Any) -> int | None:
        m.setdefault("at", time.time())
        cols = ",".join(m)
        marks = ",".join("?" for _ in m)
        cur = self.conn.execute(
            f"INSERT OR IGNORE INTO messages({cols}) VALUES ({marks})",  # noqa: S608 - keys are code-defined
            tuple(m.values()),
        )
        return cur.lastrowid if cur.rowcount else None

    def set_message_status(self, msg_id: int, status: str) -> None:
        self.conn.execute("UPDATE messages SET status=? WHERE id=?", (status, msg_id))

    def message_by_packet(self, packet_id: int) -> dict[str, Any] | None:
        if not packet_id:
            return None
        rows = self._rows(
            self.conn.execute(
                "SELECT * FROM messages WHERE packet_id=? AND direction='out' ORDER BY id DESC LIMIT 1",
                (packet_id,),
            )
        )
        return rows[0] if rows else None

    def message(self, msg_id: int) -> dict[str, Any] | None:
        rows = self._rows(self.conn.execute("SELECT * FROM messages WHERE id=?", (msg_id,)))
        return rows[0] if rows else None

    def messages(
        self, kind: str, peer: str, limit: int = 200, before_id: int | None = None
    ) -> list[dict[str, Any]]:
        q = "SELECT * FROM messages WHERE kind=? AND peer=?"
        args: list[Any] = [kind, peer]
        if before_id is not None:
            q += " AND id < ?"
            args.append(before_id)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return list(reversed(self._rows(self.conn.execute(q, args))))

    def conversations(self) -> list[dict[str, Any]]:
        return self._rows(
            self.conn.execute(
                """SELECT kind, peer, MAX(id) AS last_id, MAX(at) AS last_at, COUNT(*) AS count,
                          SUM(CASE WHEN direction='in' THEN 1 ELSE 0 END) AS inbound
                   FROM messages GROUP BY kind, peer ORDER BY last_at DESC"""
            )
        )

    def recent_inbound(self, since: float) -> list[dict[str, Any]]:
        return self._rows(
            self.conn.execute("SELECT * FROM messages WHERE direction='in' AND at >= ? ORDER BY id", (since,))
        )

    # -- telemetry, logs ------------------------------------------------------
    def add_telemetry(self, ident: str, kind: str, payload: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO telemetry(node, kind, payload, at) VALUES (?, ?, ?, ?)",
            (ident, kind, json.dumps(payload, default=str), time.time()),
        )

    def telemetry(self, ident: str, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._rows(
            self.conn.execute("SELECT * FROM telemetry WHERE node=? ORDER BY id DESC LIMIT ?", (ident, limit))
        )
        for r in rows:
            r["payload"] = json.loads(r["payload"])
        return rows

    def add_rx(self, snr: float | None, rssi: float | None, size: int) -> None:
        self.conn.execute(
            "INSERT INTO rx_log(at, snr, rssi, size) VALUES (?, ?, ?, ?)", (time.time(), snr, rssi, size)
        )
        self.conn.execute("DELETE FROM rx_log WHERE id <= (SELECT MAX(id) FROM rx_log) - ?", (RX_LOG_KEEP,))

    def rx_summary(self, since: float) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT COUNT(*) AS packets, AVG(snr) AS avg_snr, AVG(rssi) AS avg_rssi "
            "FROM rx_log WHERE at >= ?",
            (since,),
        ).fetchone()
        return dict(row)

    def add_airtime(self, seconds: float, source: str, what: str) -> None:
        self.conn.execute(
            "INSERT INTO airtime(at, seconds, source, what) VALUES (?, ?, ?, ?)",
            (time.time(), seconds, source, what),
        )

    def audit(self, action: str, outcome: str, peer: str = "", detail: str = "") -> None:
        self.conn.execute(
            "INSERT INTO ai_audit(at, action, peer, outcome, detail) VALUES (?, ?, ?, ?, ?)",
            (time.time(), action, peer, outcome, detail[:500]),
        )

    def audits(self, limit: int = 100) -> list[dict[str, Any]]:
        return self._rows(self.conn.execute("SELECT * FROM ai_audit ORDER BY id DESC LIMIT ?", (limit,)))

    def add_stats(self, payload: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO radio_stats(at, payload) VALUES (?, ?)",
            (time.time(), json.dumps(payload, default=str)),
        )
        self.conn.execute(
            "DELETE FROM radio_stats WHERE id <= (SELECT MAX(id) FROM radio_stats) - ?", (STATS_KEEP,)
        )

    def stats_history(self, since: float) -> list[dict[str, Any]]:
        rows = self._rows(
            self.conn.execute("SELECT at, payload FROM radio_stats WHERE at >= ? ORDER BY id", (since,))
        )
        for r in rows:
            r["payload"] = json.loads(r["payload"])
        return rows
