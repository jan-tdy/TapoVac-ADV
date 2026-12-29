"""Regression for #166: a clean record is only marked processed once it was really folded
into room freshness; transient failures / a missing live map defer it (with a retry cap)."""
from __future__ import annotations

import asyncio

from custom_components.tapo_rv30 import coordinator as coordinator_module
from custom_components.tapo_rv30.coordinator import MAX_RECORD_ATTEMPTS, TapoCoordinator

TS = 1_700_000_000


class _Hass:
    async def async_add_executor_job(self, fn, *args):
        return fn(*args)


class _Client:
    def __init__(self, fail_times=0):
        self.fail_times = fail_times
        self.calls = 0

    def get_clean_record_detail(self, index):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise TimeoutError("robot busy")
        return {"map_id": 7}


def _coordinator(client, live=True):
    c = TapoCoordinator(_Hass(), client=client)
    c._freshness_loaded = True
    c.settings = {"records": {"record_list": [{"timestamp": TS, "record_index": 0}]}}
    c.map_id = 7
    c.rooms = [{"id": 1, "name": ""}]
    if live:
        c._live_map, c._live_pixels = {}, b""

    async def noop(*_a, **_k):
        return None
    c._prune_history = noop
    c._keep_run = noop
    return c


def _patch(monkeypatch):
    monkeypatch.setattr(coordinator_module, "room_coverage", lambda *_a: {1: (90, 100)})
    monkeypatch.setattr(coordinator_module, "render_record", lambda d: None)
    monkeypatch.setattr(coordinator_module, "_png", lambda x: b"")


def _poll(c):
    asyncio.run(c._maybe_render_last_clean(0))


def test_transient_fetch_failure_is_retried_next_poll(monkeypatch):
    _patch(monkeypatch)
    c = _coordinator(_Client(fail_times=1))
    _poll(c)
    assert TS not in c._processed_records and not c.rooms_last_cleaned
    _poll(c)
    assert TS in c._processed_records and c.rooms_last_cleaned["7:1"]["last_cleaned"] == TS


def test_missing_live_map_defers_until_available(monkeypatch):
    _patch(monkeypatch)
    c = _coordinator(_Client(), live=False)
    _poll(c)
    assert TS not in c._processed_records
    c._live_map, c._live_pixels = {}, b""
    _poll(c)
    assert TS in c._processed_records and "7:1" in c.rooms_last_cleaned


def test_permanently_bad_record_gives_up_after_cap(monkeypatch):
    _patch(monkeypatch)
    c = _coordinator(_Client(fail_times=10**6))
    for _ in range(MAX_RECORD_ATTEMPTS):
        _poll(c)
    assert TS in c._processed_records and not c.rooms_last_cleaned


def test_record_that_grew_after_first_fold_is_folded_again(monkeypatch):
    """Issue #177: a record listed at a mid-run dock is partial; refold once the run adds to it."""
    _patch(monkeypatch)
    cover = {1: (10, 100)}
    monkeypatch.setattr(coordinator_module, "room_coverage", lambda *_a: cover)
    c = _coordinator(_Client())
    c.settings["records"]["record_list"][0].update(clean_area=5, clean_time=10)
    _poll(c)
    assert TS in c._processed_records and not c.rooms_last_cleaned     # partial: not a clean yet
    _poll(c)
    cover[1] = (90, 100)
    c.settings["records"]["record_list"][0].update(clean_area=34, clean_time=61)
    _poll(c)
    assert c.rooms_last_cleaned["7:1"]["last_cleaned"] == TS


def test_failing_refold_is_tried_once_per_change(monkeypatch):
    _patch(monkeypatch)
    c = _coordinator(_Client())
    c.settings["records"]["record_list"][0].update(clean_area=5, clean_time=10)
    _poll(c)
    assert TS in c._processed_records
    c.client.fail_times = 10**6
    c.settings["records"]["record_list"][0].update(clean_area=34, clean_time=61)
    before = c.client.calls
    for _ in range(5):
        _poll(c)
    assert c.client.calls - before == 1
