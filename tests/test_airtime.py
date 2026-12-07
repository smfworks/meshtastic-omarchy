import pytest

from mtx.airtime import AirtimeGovernor, text_packet_bytes, time_on_air
from mtx.radio.lora import PRESETS


def test_time_on_air_matches_semtech_reference() -> None:
    # Semtech LoRa calculator: SF7, 125 kHz, CR 4/5, 8-symbol preamble, explicit header, CRC on,
    # 10-byte payload -> 41.216 ms.
    assert time_on_air(10, 7, 125.0, 5, preamble=8) == pytest.approx(0.041216, abs=1e-6)


def test_low_data_rate_optimisation_kicks_in_at_sf12_125k() -> None:
    # SF12/125 kHz has 32.8 ms symbols, so LDRO applies; reference 1318.912 ms for 20 bytes.
    assert time_on_air(20, 12, 125.0, 5, preamble=8) == pytest.approx(1.318912, abs=1e-6)


def test_long_fast_text_packet() -> None:
    # A 200-byte text on LongFast (SF11, 250 kHz, 4/5): 222 bytes on air, about 1.91 s.
    p = PRESETS["LONG_FAST"]
    toa = time_on_air(text_packet_bytes(200), p.sf, p.bw_khz, p.cr)
    assert toa == pytest.approx(1.9108, abs=1e-3)


def test_packet_sizes() -> None:
    assert text_packet_bytes(0) == 22
    assert text_packet_bytes(10, pki=True) == text_packet_bytes(10) + 12


def test_presets_match_firmware_table() -> None:
    assert (PRESETS["LONG_FAST"].sf, PRESETS["LONG_FAST"].bw_khz, PRESETS["LONG_FAST"].cr) == (11, 250.0, 5)
    assert (PRESETS["VERY_LONG_SLOW"].sf, PRESETS["VERY_LONG_SLOW"].bw_khz) == (12, 62.5)
    assert PRESETS["SHORT_TURBO"].bw_khz == 500.0
    assert len(PRESETS) == 10


@pytest.mark.parametrize("args", [(10, 4, 125.0, 5), (10, 7, 125.0, 9), (10, 7, 0.0, 5)])
def test_time_on_air_rejects_bad_parameters(args: tuple[int, int, float, int]) -> None:
    with pytest.raises(ValueError):
        time_on_air(*args)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def test_governor_budget_and_window() -> None:
    clock = Clock()
    gov = AirtimeGovernor(0.01, clock=clock)
    assert gov.bot_budget_seconds == pytest.approx(36.0)
    gov.record(30.0, "user")
    assert gov.allow_bot(5.0)
    assert not gov.allow_bot(7.0)  # human traffic counts against the bot's share
    clock.t += 3601
    assert gov.allow_bot(30.0)


def test_governor_reconcile_floors_to_firmware_air_util() -> None:
    clock = Clock()
    gov = AirtimeGovernor(0.01, clock=clock)
    gov.record(1.0, "bot")
    # Firmware says 0.25% of the last hour (9 s) went to TX; 8 s of it was not ours.
    assert gov.reconcile(0.25) == pytest.approx(8.0)
    assert gov.used() == pytest.approx(9.0)
    assert gov.used("firmware") == pytest.approx(8.0)
    # The same reading again adds nothing: it is a window, not a counter.
    assert gov.reconcile(0.25) == 0.0
    # A lower reading never removes what we recorded ourselves.
    assert gov.reconcile(0.0) == 0.0 and gov.used() == pytest.approx(9.0)
    assert gov.reconcile(150.0) == 0.0  # nonsense readings are ignored


def test_firmware_traffic_eats_the_bot_budget() -> None:
    gov = AirtimeGovernor(0.01, clock=Clock())
    gov.reconcile(0.99)  # 35.64 s of firmware broadcasts in the hour
    assert not gov.allow_bot(1.0)


def test_governor_refuses_more_than_ten_percent() -> None:
    with pytest.raises(ValueError):
        AirtimeGovernor(0.5)
