"""Tests for the map/name helpers in coordinator.py."""
from __future__ import annotations

import base64

import pytest
import requests
import asyncio
from types import SimpleNamespace
from homeassistant.core import HomeAssistant

from custom_components.tapo_rv30 import coordinator as coordinator_module
from custom_components.tapo_rv30.coordinator import TapoCoordinator
from custom_components.tapo_rv30.mapdata import b64name as _b64name, fold as _fold, room_at_vac as _room_at_vac
from custom_components.tapo_rv30.maprender import render_map

from .helpers import encode_lz4_literal_block


def test_coordinator_starts_with_generic_device_model() -> None:
    # Regression test for issue #36: before the device's real model is
    # fetched (or if getDeviceInfo never returns one), device_info must show
    # a generic placeholder rather than a hardcoded specific model string.
    coordinator = TapoCoordinator(HomeAssistant(), client=object())
    assert coordinator.device_model == "RV30"
    assert coordinator.device_name == "Tapo RV30"


def test_has_part_defaults_true_before_consumables_are_read() -> None:
    # Regression: button.py calls has_part() to decide which reset buttons to
    # create; it must not crash the whole button platform (AttributeError)
    # and must not withhold a button just because the first poll hasn't
    # landed yet.
    coordinator = TapoCoordinator(HomeAssistant(), client=object())
    coordinator.data = None   # DataUpdateCoordinator's initial state, before any poll
    assert coordinator.has_part("roll_brush_time") is True


def test_has_part_reflects_the_last_consumables_read() -> None:
    coordinator = TapoCoordinator(HomeAssistant(), client=object())
    coordinator.data = {"consumables": {"roll_brush_time": 120}}
    assert coordinator.has_part("roll_brush_time") is True
    assert coordinator.has_part("rag_time") is False


def test_b64name_decodes_utf8() -> None:
    raw = base64.b64encode("Kúpeľňa".encode()).decode()
    assert _b64name(raw) == "Kúpeľňa"


def test_b64name_returns_original_on_bad_input() -> None:
    assert _b64name("not-valid-base64!!") == "not-valid-base64!!"


def test_fold_strips_diacritics_and_lowercases() -> None:
    assert _fold("Kúpeľňa") == "kupelna"
    assert _fold("ŽIVOT") == "zivot"


def _make_map_data(width: int, height: int, pixels: bytes, *, vac=None, charge=None,
                    area_list=None, real_vac=None, real_origin=(0, 0),
                    resolution=50) -> dict:
    return {
        "width": width,
        "height": height,
        "pix_len": len(pixels),
        "map_data": base64.b64encode(encode_lz4_literal_block(pixels)).decode(),
        "vac_coor": vac,
        "charge_coor": charge,
        "real_vac_coor": real_vac,
        "real_origin_coor": [*real_origin, 0],
        "resolution": resolution,
        "area_list": area_list or [],
    }


def test_room_at_vac_finds_matching_room() -> None:
    # 4x4 grid; row-major, row 0 = bottom of real space (per _render_map_image
    # comment). Put room id 5 at grid (x=2, y=1) -> pixel index 1*4+2 = 6.
    pixels = bytearray([255] * 16)
    pixels[1 * 4 + 2] = 5
    map_data = _make_map_data(4, 4, bytes(pixels), vac=[2, 1],
                               area_list=[{"type": "room", "id": 5,
                                           "name": base64.b64encode(b"room").decode()}])

    room = _room_at_vac(map_data)

    assert room is not None
    assert room == "room"


def test_room_at_vac_none_when_vac_coor_missing() -> None:
    map_data = _make_map_data(4, 4, bytes([255] * 16))
    assert _room_at_vac(map_data) is None


def test_room_at_vac_falls_back_to_real_vac_coor() -> None:
    # Firmware that omits vac_coor still returns real_vac_coor in mm; it must be
    # mapped onto the grid through real_origin_coor/resolution like the marker is.
    pixels = bytearray([255] * 16)
    pixels[1 * 4 + 3] = 5
    map_data = _make_map_data(4, 4, bytes(pixels), real_vac=[150, 50],
                               real_origin=(0, 0), resolution=50,
                               area_list=[{"type": "room", "id": 5,
                                           "name": base64.b64encode(b"room").decode()}])

    assert _room_at_vac(map_data) == "room"


def test_room_at_vac_none_when_real_origin_missing() -> None:
    # real_vac_coor is in mm, so without the map origin it cannot be mapped.
    map_data = _make_map_data(4, 4, bytes([255] * 16), real_vac=[150, 50])
    map_data.pop("real_origin_coor")

    assert _room_at_vac(map_data) is None


def test_room_at_vac_none_when_out_of_bounds() -> None:
    map_data = _make_map_data(4, 4, bytes([255] * 16), vac=[10, 10])
    assert _room_at_vac(map_data) is None


def test_room_at_vac_none_when_pixel_has_no_matching_room() -> None:
    # vac sits on plain floor (255); area_list only has a room at a
    # different id, so no room claims this pixel.
    pixels = bytearray([255] * 16)
    map_data = _make_map_data(4, 4, bytes(pixels), vac=[0, 0],
                               area_list=[{"type": "room", "id": 9, "name": "room"}])
    assert _room_at_vac(map_data) is None


def test_render_map_image_produces_jpeg_bytes() -> None:
    pixels = bytearray([255] * 16)  # all floor
    pixels[5] = 1  # one room pixel
    map_data = _make_map_data(
        4, 4, bytes(pixels),
        vac=[1, 1], charge=[0, 0],
        area_list=[{"type": "room", "id": 1, "name": base64.b64encode(b"Room A").decode()}],
    )

    image, room_geometry, map_geometry = render_map(map_data)

    assert image.size == (4 * 4, 4 * 4)
    assert isinstance(room_geometry, list)
    assert isinstance(map_geometry, dict)


class _FlakyClient:
    """Fake client whose get_status() fails a set number of times with a
    transport-level connection error before succeeding (or exhausts)."""

    def __init__(self, fail_times: int, exc: Exception | None = None) -> None:
        self.fail_times = fail_times
        self.exc = exc or requests.exceptions.ConnectionError("Host is unreachable")
        self.calls = 0

    def get_status(self) -> dict:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise self.exc
        return {"status_code": 0}


def test_get_status_with_retry_recovers_from_transient_connection_error(monkeypatch) -> None:
    # Regression test: a brief network blip (stale ARP entry, missed Wi-Fi
    # wake) shouldn't fail the whole poll if the device answers again within
    # a couple of retries.
    async def no_sleep(_seconds):
        return None
    monkeypatch.setattr(coordinator_module.asyncio, "sleep", no_sleep)
    client = _FlakyClient(fail_times=2)
    coordinator = TapoCoordinator(HomeAssistant(), client=client)
    coordinator.hass.loop = SimpleNamespace(time=lambda: 1.0)
    async def executor(fn, *args):
        return fn(*args)
    coordinator.hass.async_add_executor_job = executor

    result = asyncio.run(coordinator._fetch_status())

    assert result == {"status_code": 0}
    assert client.calls == 3


def test_get_status_with_retry_raises_after_exhausting_retries(monkeypatch) -> None:
    async def no_sleep(_seconds):
        return None
    monkeypatch.setattr(coordinator_module.asyncio, "sleep", no_sleep)
    client = _FlakyClient(fail_times=99)
    coordinator = TapoCoordinator(HomeAssistant(), client=client)
    coordinator.hass.loop = SimpleNamespace(time=lambda: 1.0)
    async def executor(fn, *args):
        return fn(*args)
    coordinator.hass.async_add_executor_job = executor

    with pytest.raises(coordinator_module.UpdateFailed):
        asyncio.run(coordinator._fetch_status())

    # Exactly one initial attempt plus one per configured retry delay — no
    # more, no less.
    assert client.calls == coordinator_module.STATUS_RETRIES


def test_get_status_with_retry_does_not_retry_non_connection_errors(monkeypatch) -> None:
    # A device-level error (e.g. RuntimeError from tpap.send()) is a real
    # answer, not a transport hiccup — retrying it here would just delay
    # surfacing it, and risks masking a genuine device problem as a network
    # one.
    async def no_sleep(_seconds):
        return None
    monkeypatch.setattr(coordinator_module.asyncio, "sleep", no_sleep)
    client = _FlakyClient(fail_times=1, exc=RuntimeError("Device error -1002"))
    coordinator = TapoCoordinator(HomeAssistant(), client=client)
    coordinator.hass.loop = SimpleNamespace(time=lambda: 1.0)
    async def executor(fn, *args):
        return fn(*args)
    coordinator.hass.async_add_executor_job = executor

    with pytest.raises(coordinator_module.UpdateFailed, match="-1002"):
        asyncio.run(coordinator._fetch_status())

    assert client.calls == 1


def test_fold_coverage_credits_only_fully_cleaned_rooms(monkeypatch) -> None:
    # A failed / interrupted run covered 2 of 5 rooms well and 3 only partly or just crossed
    # them: only the 2 finished rooms reset their freshness.
    monkeypatch.setattr(coordinator_module, "room_coverage", lambda *_a: {
        1: (90, 100), 2: (80, 100), 3: (50, 100), 4: (30, 100), 5: (5, 100), 6: (0, 100)})
    rooms = [{"id": i, "name": _b64name("") } for i in range(1, 7)]
    out = TapoCoordinator._fold_coverage({"timestamp": 1000}, {"map_id": 7}, {}, b"", 7, rooms)
    assert sorted(out) == ["7:1", "7:2"]
    assert out["7:1"]["last_cleaned"] == 1000 and out["7:1"]["coverage"] == 90


def test_fold_coverage_per_room_minimum_and_last_run(monkeypatch) -> None:
    # Room 1 needs only 50 % (e.g. a bathroom with an unreachable shower), room 2 keeps the 75 % default.
    monkeypatch.setattr(coordinator_module, "room_coverage", lambda *_a: {
        1: (60, 100), 2: (60, 100), 3: (0, 100)})
    rooms = [{"id": i, "name": _b64name(f"R{i}")} for i in range(1, 4)]
    seen: dict = {}
    out = TapoCoordinator._fold_coverage({"timestamp": 1000}, {"map_id": 7}, {}, b"", 7, rooms,
                                         {"7:1": 50}, seen)
    assert sorted(out) == ["7:1"]
    # every room the run entered is reported, passed or not; untouched rooms are not
    assert sorted(seen) == ["7:1", "7:2"]
    assert seen["7:1"] == {"ts": 1000, "coverage": 60, "passed": True, "min": 50, "name": "R1"}
    assert seen["7:2"] == {"ts": 1000, "coverage": 60, "passed": False, "min": 75, "name": "R2"}


def test_fold_coverage_uses_thresholds_it_is_given(monkeypatch) -> None:
    # A refold passes the minimum the record was first judged by, so lowering the setting later
    # does not turn an old failed run into a clean.
    monkeypatch.setattr(coordinator_module, "room_coverage", lambda *_a: {1: (80, 100)})
    rooms = [{"id": 1, "name": _b64name("R1")}]
    assert TapoCoordinator._fold_coverage({"timestamp": 5}, {"map_id": 7}, {}, b"", 7, rooms, {"7:1": 90}) == {}
    assert sorted(TapoCoordinator._fold_coverage({"timestamp": 5}, {"map_id": 7}, {}, b"", 7, rooms, {"7:1": 75})) == ["7:1"]
