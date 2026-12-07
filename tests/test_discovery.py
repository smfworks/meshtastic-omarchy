"""Auto-discovery identifies a Meshtastic node by its stream handshake, and
leaves every other serial device alone."""

from __future__ import annotations

import os
import subprocess
import time

from mtx.radio import discovery
from tests.fake_firmware import FakeFirmware


def test_meshtastic_node_is_identified_by_handshake() -> None:
    fw = FakeFirmware().start()
    try:
        assert discovery.probe(fw.path)
        assert any(m.want_config_id for m in fw.received)
        assert fw.packets_to_others() == []  # identification never asks for RF
    finally:
        fw.stop()


def test_meshcore_companion_is_not_mistaken_for_meshtastic() -> None:
    # A MeshCore companion answers with '>'-framed packets; other boards print logs.
    fw = FakeFirmware(respond=False, reply_bytes=b">\x05\x00\x01\x02\x03\x04ERR\r\n").start()
    try:
        started = time.monotonic()
        assert not discovery.probe(fw.path, timeout_s=1.0)
        assert time.monotonic() - started < 3
    finally:
        fw.stop()


def test_port_held_by_another_program_is_skipped_untouched() -> None:
    fw = FakeFirmware().start()
    holder = subprocess.Popen(["sleep", "30"], stdin=os.open(fw.path, os.O_RDWR | os.O_NOCTTY))
    try:
        for _ in range(50):
            if discovery.ports_in_use([fw.path]):
                break
            time.sleep(0.02)
        assert discovery.ports_in_use([fw.path]) == {fw.path}
        path, notes = discovery.find_port(candidates=[fw.path])
        assert path is None
        assert notes == [f"{fw.path}: open in another program (left alone)"]
        assert fw.received == []  # not a single byte was written to it
    finally:
        holder.kill()
        holder.wait()
        fw.stop()


def test_ignored_port_is_skipped_and_next_one_found() -> None:
    first, second = FakeFirmware().start(), FakeFirmware().start()
    try:
        path, notes = discovery.find_port(ignore=(first.path,), candidates=[first.path, second.path])
        assert path == second.path
        assert notes == [f"{first.path}: in radio.ignore_ports"]
        assert first.received == []
    finally:
        first.stop()
        second.stop()


def test_frames_are_found_between_debug_text() -> None:
    from meshtastic.protobuf import mesh_pb2

    body = mesh_pb2.ToRadio(want_config_id=7)
    data = b"INFO boot\r\n" + discovery.frame(body) + b"more log" + discovery.frame(body)[:3]
    frames = discovery.read_frames(data)
    assert len(frames) == 1 and mesh_pb2.ToRadio.FromString(frames[0]).want_config_id == 7
