from pathlib import Path

import pytest

from mtx import config as cfg


def test_defaults_are_safe() -> None:
    c = cfg.Config().validate()
    assert c.bot.enabled is False
    assert c.web.host == "127.0.0.1"
    assert c.ai.endpoint.startswith("http://127.0.0.1:")
    assert c.bot.airtime_fraction == 0.01


@pytest.mark.parametrize("name", ["Public", " PUBLIC ", "LongFast", "mediumfast", "", "Default"])
def test_public_channel_cannot_be_allowlisted(name: str) -> None:
    with pytest.raises(cfg.ConfigError, match="public or default-mesh"):
        cfg.from_dict({"bot": {"allow_channels": [name]}})


@pytest.mark.parametrize("ident", ["a1a1a1a1", "!a1a1a1a", "!A1A1A1A1x", "!zzzzzzzz"])
def test_bot_contacts_must_be_node_ids(ident: str) -> None:
    with pytest.raises(cfg.ConfigError, match="node id"):
        cfg.from_dict({"bot": {"allow_contacts": [ident]}})


@pytest.mark.parametrize(
    "endpoint", ["https://127.0.0.1:8080/v1", "http://example.com/v1", "http://203.0.113.5:8080/v1"]
)
def test_model_endpoint_must_be_local_http(endpoint: str) -> None:
    with pytest.raises(cfg.ConfigError):
        cfg.from_dict({"ai": {"endpoint": endpoint}})


def test_web_must_bind_loopback() -> None:
    with pytest.raises(cfg.ConfigError):
        cfg.from_dict({"web": {"host": "0.0.0.0"}})


def test_unknown_keys_rejected() -> None:
    with pytest.raises(cfg.ConfigError, match="unknown"):
        cfg.from_dict({"bot": {"enabeld": True}})


def test_bot_airtime_share_capped_at_one_percent() -> None:
    with pytest.raises(cfg.ConfigError):
        cfg.from_dict({"bot": {"airtime_fraction": 0.05}})


def test_save_and_load_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    original = cfg.Config(radio=cfg.RadioConfig(ignore_ports=("/dev/serial/by-id/usb-other",)))
    original = cfg.with_bot(original, allow_channels=("friends",), allow_contacts=("!a1a1a1a1",))
    cfg.save(path, original)
    assert path.stat().st_mode & 0o777 == 0o600
    assert cfg.load(path) == original


def test_with_bot_validates() -> None:
    with pytest.raises(cfg.ConfigError):
        cfg.with_bot(cfg.Config(), allow_channels=("LongFast",))


@pytest.mark.parametrize(
    ("port", "kind", "address", "num"),
    [
        ("auto", "serial", "", 0),
        ("/dev/ttyACM0", "serial", "/dev/ttyACM0", 0),
        ("tcp:meshnode.local", "tcp", "meshnode.local", 4403),
        ("tcp:127.0.0.1:4404", "tcp", "127.0.0.1", 4404),
        ("tcp:[::1]", "tcp", "::1", 4403),
        ("ble:Meshtastic_1a2b", "ble", "Meshtastic_1a2b", 0),
    ],
)
def test_radio_targets(port: str, kind: str, address: str, num: int) -> None:
    t = cfg.parse_target(port)
    assert (t.kind, t.address, t.port) == (kind, address, num)


@pytest.mark.parametrize("port", ["COM3", "tcp:", "tcp:host:99999", "tcp:bad host", "ble:", "ttyUSB0"])
def test_bad_radio_targets_rejected(port: str) -> None:
    with pytest.raises(cfg.ConfigError, match=r"radio\.port"):
        cfg.from_dict({"radio": {"port": port}})
