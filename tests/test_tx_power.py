"""TX power display: the node's setting vs a radio that caps its output (MeshStick 1262: 22 dBm)."""

from __future__ import annotations

import pytest

from mtx import config as cfg
from mtx.paths import Paths
from mtx.radio.lora import tx_power_display
from mtx.service import Service
from tests.fakes import FakeModel, FakeRadio


@pytest.mark.parametrize(
    ("setting", "cap", "text"),
    [
        # The MeshStick case seen on Dec 9, 2026: setting 30, real output 22.
        (30, 22, "22 dBm (setting 30 dBm, capped by the radio)"),
        (20, 22, "20 dBm (radio cap 22 dBm)"),
        (22, 22, "22 dBm (radio cap 22 dBm)"),
        (30, 0, "30 dBm"),
        (0, 0, "region default"),
        (0, 22, "22 dBm (region default, radio cap)"),
    ],
)
def test_tx_power_text(setting: int, cap: int, text: str) -> None:
    assert tx_power_display(setting, cap)["text"] == text


def test_effective_power_is_the_lower_of_setting_and_cap() -> None:
    assert tx_power_display(30, 22)["effective_dbm"] == 22
    assert tx_power_display(20, 22)["effective_dbm"] == 20
    assert tx_power_display(30, 0)["effective_dbm"] == 30
    assert tx_power_display(0, 0)["effective_dbm"] is None


def test_cap_config_is_validated() -> None:
    assert cfg.from_dict({"radio": {"tx_power_cap_dbm": 22}}).radio.tx_power_cap_dbm == 22
    assert cfg.Config().radio.tx_power_cap_dbm == 0
    with pytest.raises(cfg.ConfigError, match="tx_power_cap_dbm"):
        cfg.from_dict({"radio": {"tx_power_cap_dbm": 41}})


async def test_status_carries_the_tx_power_display_with_the_configured_cap(
    paths: Paths, radio: FakeRadio, model: FakeModel
) -> None:
    config = cfg.from_dict({"radio": {"tx_power_cap_dbm": 22}})
    svc = Service(config, paths, radio, model)
    await svc._connect()
    try:
        lora = svc.status()["self"]["lora"]
        assert lora["tx_power"] == tx_power_display(lora["tx_power_dbm"], 22)
        assert lora["tx_power"]["cap_dbm"] == 22
    finally:
        svc.store.close()
