"""DataUpdateCoordinator for Tapo RV30."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import OrderedDict
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from PIL import Image
from requests.exceptions import ConnectionError as RequestConnectionError, Timeout as RequestTimeout

from . import cleanhistory, mapsnapshot
from .const import (
    ACTIVE_POLL_INTERVAL,
    CLEANING_CODES,
    CONF_DRAW_FURNITURE,
    CONF_POLL_INTERVAL,
    DOCKED_CODES,
    DOCKED_MAP_INTERVAL,
    CONSUMABLE_LABELS,
    CONSUMABLE_LIMITS_H,
    DOMAIN,
    ERROR_CODES,
    EVENT_CLEAN_FINISHED,
    EVENT_CLEAN_STARTED,
    EVENT_ERROR,
    EVENT_PROMPT,
    FAST_INTERVAL,
    ISSUE_UNREACHABLE,
    MAP_INTERVAL,
    MAX_POLL_INTERVAL,
    MIN_POLL_INTERVAL,
    OPT_HISTORY_KEEP,
    OPT_HISTORY_LIMIT,
    OPT_LOCATING_ANIMATION,
    OPT_MAP_ROTATION,
    PAUSED_CODES,
    UNREACHABLE_AFTER,
)
from .mapdata import (
    b64name,
    clean_transition,
    decode_clean_record,
    decode_path,
    decode_preset,
    decode_schedule,
    fold,
    grid_pixels,
    new_prompts,
    resolve_rooms,
    room_at_vac,
    room_coverage,
)
from .maprender import (_draw_furniture, _draw_vacuum, _grid_px, _png, _px_transform, dock_marker_offset_px,
                        draw_clean_path, path_pixels, render_map, render_record, vacuum_position_grid)
from .planlogic import DEFAULT_MIN_COVERAGE, room_min_coverage
from .setup_apply import robot_key
from .tpap import AuthError, TapoVacuumClient, WrongDevice

_LOGGER = logging.getLogger(__name__)

STATUS_RETRIES = 3          # attempts per poll before the entities go unavailable
STATUS_RETRY_DELAY = 1.5    # seconds, doubled each retry
ROOM_DONE_PCT = DEFAULT_MIN_COVERAGE   # a room counts as cleaned (freshness reset) only when a run covered at least this much of it (per-room override in the planner)
CLEAN_LOG_DAYS = 8          # how long each room's clean times are kept (the Rooms graph shows 4)


# ---------------------------------------------------------------------------
# Coordinator
# ---------------------------------------------------------------------------
MAX_RECORD_ATTEMPTS = 10


def _record_sig(rec: dict) -> tuple:
    """What a clean record looked like when folded; changes while its run is still adding to it."""
    return (rec.get("clean_area"), rec.get("clean_time"))


class TapoCoordinator(DataUpdateCoordinator):
    """Polls the vacuum for status, keeps the map image and settings current."""

    def __init__(self, hass: HomeAssistant, client: TapoVacuumClient, entry: ConfigEntry | None = None) -> None:
        interval = FAST_INTERVAL
        if entry is not None:
            interval = int(entry.options.get(CONF_POLL_INTERVAL, FAST_INTERVAL))
        interval = max(MIN_POLL_INTERVAL, min(MAX_POLL_INTERVAL, interval))
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=timedelta(seconds=interval))
        self.client = client
        self.entry = entry
        self.poll_interval = interval
        self._map_tick = 0
        self._map_busy = False
        self.map_lock = asyncio.Lock()
        self.schedule_lock = asyncio.Lock()
        self.zone_preset_lock = asyncio.Lock()
        self.presets_read = False
        self._map_layers: dict | None = None
        self.map_image_bytes: bytes | None = None
        self.last_clean_image_bytes: bytes | None = None   # render of the newest clean record
        self.last_clean_hash: str = "0"
        self._live_map: dict | None = None                 # current map (header + pixels) for coverage maths
        self._live_pixels: bytes | None = None
        self._record_sigs: dict[int, tuple] = {}           # record ts -> (area, minutes) as last folded
        self.rooms_last_cleaned: dict[str, dict] = {}      # "map_id:room_id" -> {last_cleaned, coverage, name}
        self.rooms_last_run: dict[str, dict] = {}          # "map_id:room_id" -> newest run's {ts, coverage, passed, min, name}, passed or not
        self._record_mins: dict[int, dict[str, int]] = {}  # record ts -> {room key: minimum it was judged by}, kept so a refold never re-judges it
        self.rooms_clean_log: dict[str, list[int]] = {}    # "map_id:room_id" -> clean times, last CLEAN_LOG_DAYS
        self._freshness_store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.rooms") if entry else None
        self._restore_store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.pending_restore") if entry else None
        # These are integration-owned templates, separate from the robot's shared
        # ``area`` slots that clean_zone temporarily uses for an ad-hoc run.
        self._zone_preset_store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.zone_presets") if entry else None
        self.pending_restore: dict | None = None
        self._restore_loaded = False
        self._freshness_loaded = False
        self._processed_records: set[int] = set()          # record timestamps already folded in
        self.last_clean_info: dict = {}
        self._record_rendered_ts: int | None = None
        self._record_attempts: dict[int, int] = {}         # failed/deferred fold attempts per record
        self._history: cleanhistory.CleanHistory | None = None   # kept clean maps, see history()
        self._history_pruned_at = 0.0
        self._history_png: OrderedDict[int, bytes] = OrderedDict()   # the last few runs drawn
        self._map_base: Image.Image | None = None     # rendered map without the vacuum marker
        self._overlay_warned = False       # warn once about a failing position overlay
        self.room_geometry: list[dict] = []
        self.map_geometry: dict = {}
        self.rooms: list[dict] = []        # current map's rooms (area_list, type == room)
        self.map_id: int | None = None
        self.map_name: str | None = None
        self.device_name: str = "Tapo RV30"
        self.device_model: str = "RV30"
        self.fw_version: str | None = None
        self.device_mac: str | None = None
        self._info_fetched = False
        self.settings: dict = {}           # get_settings(), refreshed with the map
        self.settings_read_at: float | None = None
        self.schedules: list[dict] = []
        self.components: dict[str, int] = {}       # getComponentList, read once
        self.bool_settings_supported: list[str] = []   # probed once
        self.dock_actions: list[str] = []              # probed once (Omni docks)
        self.bool_settings: dict[str, bool] = {}
        self.presets: list[dict] = []
        self._caps_fetched = False
        self._caps_attempts = 0
        self._last_record_ts: int | None = None   # newest getCleanRecords timestamp seen
        self.maps: list[dict] = []                 # [{id, name, current}] refreshed with the map
        self.path_points: list[tuple[int, int]] = []   # mm, current or last run
        self.path_px: list[list[int]] = []             # the same path as image px (map camera's `path`)
        self._path_id: int | None = None
        self._last_ok: float | None = None         # monotonic time of the last good poll
        self._first_fail: float | None = None
        self._issue_open = False
        self.vac_pos: list | None = None
        self.current_room: str | None = None
        self._room_name_cache: dict[int, dict[int, str]] = {}

    # ---- shared entity metadata ------------------------------------------------
    @property
    def device_info(self) -> DeviceInfo:
        ident = self.entry.entry_id if self.entry else self.client.host
        mac = (self.settings.get("device") or {}).get("mac") or self.device_mac
        return DeviceInfo(
            identifiers={(DOMAIN, ident)},
            connections={(dr.CONNECTION_NETWORK_MAC, dr.format_mac(mac))} if mac else set(),
            name=self.device_name,
            manufacturer="TP-Link",
            model=f"Tapo {self.device_model}",
            sw_version=self.fw_version,
        )

    def has(self, component: str) -> bool:
        """True if the robot lists this component (or the list was unavailable)."""
        return component in self.components if self.components else True

    def has_part(self, key: str) -> bool:
        """True if the robot's last consumables read reports this part (or it hasn't been
        read yet) - e.g. has_part("roll_brush_time") for the getConsumablesInfo field."""
        consumables = (self.data or {}).get("consumables")
        return key in consumables if consumables else True

    @property
    def draws_furniture(self) -> bool:
        return bool(self.entry.options.get(CONF_DRAW_FURNITURE, True)) if self.entry else True

    @property
    def status_code(self) -> int | None:
        return (self.data or {}).get("status_code")

    @property
    def busy(self) -> str | None:
        """'cleaning' / 'paused' when a new clean would be refused, else None."""
        code = self.status_code
        if code in CLEANING_CODES:
            return "cleaning"
        if code in PAUSED_CODES:
            return "paused"
        return None

    @property
    def map_busy(self) -> bool:
        """Whether a map write is in progress or the robot cannot safely edit its map."""
        return self.map_lock.locked() or self.start_refused() is not None

    async def _robot_working(self) -> bool:
        """Read live status before a map operation; the coordinator cache may be stale."""
        status = await self.hass.async_add_executor_job(self.client.get_status)
        return status.get("status_code") not in DOCKED_CODES

    def expect_restore(self, backup_id: int, name: str | None, map_id: int) -> None:
        self.pending_restore = {"backup_id": backup_id, "name": name, "map_id": map_id}
        if self._restore_store is not None:
            self.hass.async_create_task(self._restore_store.async_save(self.pending_restore))

    def _drop_restore(self, pending: dict | None = None) -> None:
        if pending is not None and self.pending_restore != pending:
            return
        self.pending_restore = None
        if self._restore_store is not None:
            self.hass.async_create_task(self._restore_store.async_remove())

    async def _maybe_finish_restore(self) -> None:
        """Reapply the saved setup after a deleted map has been restored and saved in the app."""
        pending = self.pending_restore
        if not pending:
            return
        restored = next((m for m in self.maps if m.get("id") == pending.get("backup_id")), None)
        if not restored or restored.get("saved") is False:
            return
        from . import setup_apply

        snap = await self.hass.async_add_executor_job(
            setup_apply.find_snapshot, setup_apply.snapshot_folders(self.hass, self), pending.get("backup_id"))
        if snap is None:
            _LOGGER.warning("Restored map %s is saved, but no setup snapshot is available", pending.get("backup_id"))
            self._drop_restore(pending)
            return
        try:
            await setup_apply.apply_setup(self.hass, self, pending["backup_id"], snap)
        except Exception as exc:
            _LOGGER.warning("Could not reapply setup to restored map %s: %s", pending.get("backup_id"), exc)
            return
        _LOGGER.info("Reapplied saved setup to restored map %s", pending.get("backup_id"))
        self._drop_restore(pending)

    @property
    def _map_cycles(self) -> int:
        return max(1, MAP_INTERVAL // self.poll_interval)

    def _map_cycles_for(self, status_code) -> int:
        interval = DOCKED_MAP_INTERVAL if status_code in DOCKED_CODES else MAP_INTERVAL
        return max(1, interval // self.poll_interval)

    @staticmethod
    def _just_docked(prev_code, new_code) -> bool:
        """True right on the poll a clean (or anything else active) ends and the robot
        docks - the one poll that must render now rather than wait for the docked
        cadence, since its map_tick built up against the shorter active threshold."""
        return prev_code is not None and prev_code not in DOCKED_CODES and new_code in DOCKED_CODES

    async def async_set_poll_interval(self, seconds: int) -> None:
        seconds = max(MIN_POLL_INTERVAL, min(MAX_POLL_INTERVAL, int(seconds)))
        self.poll_interval = seconds
        self.update_interval = timedelta(seconds=seconds)
        if self.entry is not None:
            self.hass.config_entries.async_update_entry(
                self.entry, options={**self.entry.options, CONF_POLL_INTERVAL: seconds})
        self.async_update_listeners()

    # ---- polling -----------------------------------------------------------------
    async def _async_update_data(self) -> dict[str, Any]:
        if not self._restore_loaded and self._restore_store is not None:
            self._restore_loaded = True
            try:
                self.pending_restore = await self._restore_store.async_load()
            except Exception as exc:
                _LOGGER.warning("Could not load pending map restore: %s", exc)
        if not self._info_fetched:
            try:
                info = await self.hass.async_add_executor_job(self.client.get_device_info)
                self.device_name = info["name"]
                self.device_model = info["model"]
                self.device_mac = info.get("mac") or self.device_mac
                self.fw_version = info.get("fw_ver")
                self._info_fetched = True
            except AuthError as exc:
                raise ConfigEntryAuthFailed(str(exc)) from exc
            except WrongDevice as exc:
                raise UpdateFailed(str(exc)) from exc
            except Exception as exc:
                _LOGGER.debug("Device info fetch failed: %s", exc)

        if not self._caps_fetched:
            await self._fetch_capabilities()

        data = await self._fetch_status()

        # Full map render + settings on first load and every MAP_INTERVAL; in
        # between, re-read the map data so position and current room track.
        # While docked the robot isn't moving and nothing on the map can have
        # changed, so that cadence is stretched out (DOCKED_MAP_INTERVAL) - but
        # the moment it just finished cleaning and docked, render now: the tick
        # built up against the short, active-cleaning threshold, and comparing
        # it against the long docked one instead would otherwise delay the
        # final render (showing the run that just finished) by a long time.
        docked_now = data.get("status_code") in DOCKED_CODES
        just_docked = self._just_docked((self.data or {}).get("status_code"), data.get("status_code"))
        map_cycles = self._map_cycles_for(data.get("status_code"))
        self._map_tick += 1
        if self._map_base is None or just_docked or self._map_tick >= map_cycles:
            self._map_tick = 0
            try:
                await self.hass.async_add_executor_job(self._refresh_map, docked_now)
            except Exception as exc:
                # The robot refuses map data while manoeuvring (-3016); with a
                # map already rendered that is routine, so keep it out of the log.
                if self._map_base is None:
                    _LOGGER.warning("Map refresh failed: %s", exc)
                else:
                    _LOGGER.debug("Map refresh skipped: %s", exc)
                    self._map_tick = map_cycles - 1   # try again next poll
            await self._maybe_finish_restore()
            try:
                await self._refresh_settings()
            except AuthError as exc:
                raise ConfigEntryAuthFailed(str(exc)) from exc
            except Exception as exc:
                _LOGGER.debug("Settings refresh failed; keeping last settings: %s", exc)
        elif self.map_id is not None:
            try:
                await self.hass.async_add_executor_job(self._refresh_position, docked_now)
            except Exception as exc:
                _LOGGER.debug("Position refresh failed: %s", exc)

        data["settings"] = self.settings
        data["settings_read_at"] = self.settings_read_at
        data["schedules"] = self.schedules
        await self._maybe_render_last_clean(data.get("status_code"))
        data["bool_settings"] = self.bool_settings
        data["presets"] = self.presets
        data["current_room"] = self.current_room
        data["position_mm"] = self.vac_pos
        data["path_points"] = len(self.path_points)
        data["charging"] = data.get("status_code") == 5
        dev = self.settings.get("device") or {}
        data["rssi"] = dev.get("rssi")
        data["signal_level"] = dev.get("signal_level")
        data["firmware"] = self.settings.get("firmware") or {}
        await self._fire_events(self.data, data)
        return data

    # ---- events ------------------------------------------------------------------
    def _event_base(self) -> dict:
        device_id = None
        if self.entry:
            registry = dr.async_get(self.hass)
            ident = (DOMAIN, self.entry.entry_id)
            if hasattr(registry, "async_get_device_by_identifier"):
                # HA 2026.8+: identifiers/connections are no longer unique
                # across config entries, so async_get_device is deprecated
                # in favor of this entry-scoped lookup.
                dev = registry.async_get_device_by_identifier(ident, self.entry.entry_id)
            else:
                dev = registry.async_get_device(identifiers={ident})
            device_id = dev.id if dev else None
        return {"entry_id": self.entry.entry_id if self.entry else None, "device_id": device_id,
                "device": self.device_name, "model": self.device_model}

    async def _fire_events(self, prev: dict | None, new: dict) -> None:
        """Fire HA events on clean start/finish and on a new error."""
        if prev is None:
            self._note_latest_record()
            return
        change = clean_transition(prev.get("status_code"), new.get("status_code"), CLEANING_CODES, PAUSED_CODES)
        if change == "started":
            self.hass.bus.async_fire(EVENT_CLEAN_STARTED, {**self._event_base(), "status_code": new.get("status_code"),
                                                           "current_room": self.current_room})
        elif change == "finished":
            record = await self._fetch_new_record()
            self.hass.bus.async_fire(EVENT_CLEAN_FINISHED, {**self._event_base(), "status_code": new.get("status_code"),
                                                            **({"record": record} if record else {})})
        prev_err = (prev.get("error_codes") or [0])[0]
        new_err = (new.get("error_codes") or [0])[0]
        if new_err and new_err != prev_err:
            self.hass.bus.async_fire(EVENT_ERROR, {**self._event_base(), "code": new_err,
                                                   "error": ERROR_CODES.get(new_err, f"Code({new_err})"),
                                                   "current_room": self.current_room})
        for p in new_prompts(prev, new):
            self.hass.bus.async_fire(EVENT_PROMPT, {**self._event_base(), **p})

    async def _load_freshness(self) -> None:
        if self._freshness_loaded or self._freshness_store is None:
            return
        self._freshness_loaded = True
        try:
            data = await self._freshness_store.async_load() or {}
            self.rooms_last_cleaned = dict(data.get("rooms") or {})
            self.rooms_last_run = dict(data.get("last_run") or {})
            self._record_mins = {int(t): {str(k): int(v) for k, v in m.items()}
                                 for t, m in (data.get("mins") or {}).items()}
            self._processed_records = set(int(t) for t in data.get("processed") or [])
            if "log" in data:
                self.rooms_clean_log = {k: [int(t) for t in v] for k, v in (data["log"] or {}).items()}
            else:
                # Stored before the clean log existed: fold the records the robot still lists
                # again, so the Rooms graph is filled in from them the same gentle way.
                self._processed_records = set()
        except Exception as exc:
            _LOGGER.debug("Room freshness store unreadable: %s", exc)

    def room_min_coverage(self, key: str) -> int:
        """Percent of a room a run must cover to count as cleaning it: the planner's per-room
        setting, else ROOM_DONE_PCT."""
        planner = getattr(self, "planner", None)
        cfg = getattr(planner, "config", None)
        return room_min_coverage(cfg, key) if isinstance(cfg, dict) and "rooms" in cfg else ROOM_DONE_PCT

    @staticmethod
    def _fold_coverage(record: dict, detail: dict, live_map: dict | None,
                       live_pixels: bytes | None, map_id: int | None,
                       rooms: list[dict], min_pct: dict[str, int] | None = None,
                       last_run: dict[str, dict] | None = None) -> dict[str, dict]:
        """Compute room freshness without mutating coordinator state in an executor.

        Returns the rooms this run counts as cleaned (coverage >= that room's minimum, default
        ROOM_DONE_PCT). When ``last_run`` is given it is filled with every room the run entered,
        passed or not, as {ts, coverage, passed, min, name}."""
        if live_map is None or live_pixels is None or detail.get("map_id") != map_id:
            return {}
        names = {r["id"]: b64name(r.get("name", "")) for r in rooms}
        ts = int(record.get("timestamp") or 0)
        updates = {}
        for rid, (done, total) in room_coverage(detail, live_map, live_pixels).items():
            if total == 0 or done == 0:
                continue
            pct = round(100 * done / total)
            key = f"{map_id}:{rid}"
            need = (min_pct or {}).get(key, ROOM_DONE_PCT)
            name = names.get(rid, f"Room {rid}")
            passed = pct >= need    # below: crossed or only partly done (aborted / failed run): not a clean
            if last_run is not None:
                last_run[key] = {"ts": ts, "coverage": pct, "passed": passed, "min": need, "name": name}
            if passed:
                updates[key] = {"last_cleaned": ts, "coverage": pct, "name": name}
        return updates

    def rooms_for_clean(self, started: int | None) -> list[str]:
        """Which rooms a clean record actually covered, from the same per-room coverage
        folded into rooms_clean_log/rooms_last_cleaned for the Rooms freshness graph - not
        the room_list a room clean was asked to cover, which the robot doesn't hand back.
        Empty when the record predates that log (CLEAN_LOG_DAYS) or covered no single room
        well enough (e.g. a whole-house clean, or one the robot only crossed)."""
        if started is None:
            return []
        names = {info["name"] for key, times in self.rooms_clean_log.items()
                 if started in times and (info := self.rooms_last_cleaned.get(key))}
        return sorted(names)

    async def _maybe_render_last_clean(self, status_code) -> None:
        """Render the newest clean record's map once it exists and the robot is not
        working, and fold every unseen record into the per-room freshness table
        (a few records per poll, so a long history is backfilled gently)."""
        planner = getattr(self, "planner", None)
        if planner is not None and not getattr(planner, "loaded", True):
            return      # the per-room minimums are not loaded yet (first refresh): fold on a later poll
        await self._load_freshness()
        await self._prune_history()
        recs = (self.settings.get("records") or {}).get("record_list") or []
        if not recs or status_code in CLEANING_CODES or status_code in PAUSED_CODES or status_code == 4:
            return
        newest = max(recs, key=lambda r: r.get("timestamp") or 0)
        ts = newest.get("timestamp") or 0
        # A record grows while its run is going (mid-run docks list it early), so one folded
        # before the run ended would keep its partial coverage: fold again when it changed.
        newest_two = {int(r.get("timestamp") or 0) for r in sorted(recs, key=lambda r: r.get("timestamp") or 0)[-2:]}
        refold = {int(r.get("timestamp") or 0) for r in recs
                  if int(r.get("timestamp") or 0) in self._processed_records
                  and self._record_sigs.get(int(r.get("timestamp") or 0)) != _record_sig(r)
                  and (int(r.get("timestamp") or 0) in self._record_sigs or int(r.get("timestamp") or 0) in newest_two)}
        pending = sorted((r for r in recs if int(r.get("timestamp") or 0) not in self._processed_records
                          or int(r.get("timestamp") or 0) in refold),
                         key=lambda r: r.get("timestamp") or 0)
        if ts == self._record_rendered_ts and not pending:
            return
        changed = False
        todo = pending[:3]
        render_only = ts != self._record_rendered_ts and all(int(r.get("timestamp") or 0) != ts for r in todo)
        if render_only:
            todo = todo + [newest]      # already folded in (e.g. after a restart): just redraw it
        for rec in todo:
            rts = int(rec.get("timestamp") or 0)
            already = rts in self._processed_records and rts not in refold
            if rts in refold:
                self._record_sigs[rts] = _record_sig(rec)   # one refold try per change: no retry loop
            folded = already
            try:
                detail = await self.hass.async_add_executor_job(
                    self.client.get_clean_record_detail, rec.get("record_index", 0))
                if not already and self._live_map is not None and self._live_pixels is not None \
                        and detail.get("map_id") == self.map_id:
                    folded = True
                    self._record_sigs[rts] = _record_sig(rec)
                    thresholds = {f"{self.map_id}:{r['id']}": self.room_min_coverage(f"{self.map_id}:{r['id']}")
                                  for r in self.rooms}
                    thresholds.update(self._record_mins.get(rts, {}))    # a refold keeps the original judgement
                    seen: dict[str, dict] = {}
                    updates = await self.hass.async_add_executor_job(
                        self._fold_coverage, rec, detail, self._live_map, self._live_pixels,
                        self.map_id, list(self.rooms), thresholds, seen)
                    for key, value in seen.items():
                        self._record_mins.setdefault(rts, {}).setdefault(key, int(value["min"]))
                        current = self.rooms_last_run.get(key)
                        if current is None or value["ts"] >= int(current.get("ts") or 0):
                            self.rooms_last_run[key] = value
                    for key, value in updates.items():
                        current = self.rooms_last_cleaned.get(key)
                        if current is None or value["last_cleaned"] >= int(current.get("last_cleaned") or 0):
                            self.rooms_last_cleaned[key] = value
                        log = self.rooms_clean_log.setdefault(key, [])
                        if int(value["last_cleaned"]) not in log:
                            log.append(int(value["last_cleaned"]))
                            log.sort()
                await self._keep_run(rec, detail)
                if rts == ts:
                    self.last_clean_image_bytes = await self.hass.async_add_executor_job(
                        lambda d=detail: _png(render_record(d)))
                    self.last_clean_hash = str(rts)
                    self.last_clean_info = {**decode_clean_record(rec),
                                            "map_name": b64name(detail.get("map_name", "")),
                                            "map_id": detail.get("map_id")}
                    self._record_rendered_ts = ts
            except Exception as exc:
                _LOGGER.debug("Clean record %s failed: %s", rec.get("record_index"), exc)
                if rts == ts:
                    self._record_rendered_ts = ts     # do not retry every poll on a bad record
            if not already:
                if not folded:
                    # Fetch failed or no matching live map yet: retry on the next poll, but give
                    # up after a few tries so a corrupt/other-floor record cannot block forever.
                    self._record_attempts[rts] = self._record_attempts.get(rts, 0) + 1
                    if self._record_attempts[rts] < MAX_RECORD_ATTEMPTS:
                        continue
                    _LOGGER.warning("Clean record %s could not be folded into room freshness after %d tries",
                                    rec.get("record_index"), MAX_RECORD_ATTEMPTS)
                self._record_attempts.pop(rts, None)
                self._processed_records.add(rts)
                changed = True
        if changed and self._freshness_store is not None:
            keep = sorted(self._processed_records)[-200:]
            self._processed_records = set(keep)
            self._record_mins = {t: m for t, m in self._record_mins.items() if t in self._processed_records
                                 or t in self._record_sigs}
            cutoff = time.time() - CLEAN_LOG_DAYS * 86400
            for key, times in self.rooms_clean_log.items():
                self.rooms_clean_log[key] = [t for t in times if t >= cutoff]
            await self._freshness_store.async_save({"rooms": self.rooms_last_cleaned, "last_run": self.rooms_last_run,
                                                    "mins": {str(t): m for t, m in self._record_mins.items()},
                                                    "processed": keep,
                                                    "log": self.rooms_clean_log})

    # ---- clean map history ----------------------------------------------------------------
    @property
    def history_retention(self) -> str:
        value = self.entry.options.get(OPT_HISTORY_KEEP) if self.entry else None
        return value if value in cleanhistory.RETENTION_DAYS else cleanhistory.DEFAULT_RETENTION

    @property
    def history_limit(self) -> int:
        try:
            value = int(self.entry.options.get(OPT_HISTORY_LIMIT, cleanhistory.DEFAULT_LIMIT)) if self.entry \
                else cleanhistory.DEFAULT_LIMIT
        except (TypeError, ValueError):
            value = cleanhistory.DEFAULT_LIMIT
        return max(cleanhistory.MIN_LIMIT, min(cleanhistory.MAX_LIMIT, value))

    def history(self) -> cleanhistory.CleanHistory | None:
        """This robot's kept clean maps, in a folder named like its map backups (by MAC, so
        re-adding the integration finds them again)."""
        if self.entry is None:
            return None
        folder = os.path.join(self.hass.config.path(DOMAIN, "clean_history"), robot_key(self))
        if self._history is None or self._history.folder != folder:
            self._history = cleanhistory.CleanHistory(folder)
        return self._history

    async def _keep_run(self, rec: dict, detail: dict) -> None:
        """Keep a finished run's map, from the record already read (no extra robot call)."""
        hist = self.history()
        rts = int(rec.get("timestamp") or 0)
        if hist is None or cleanhistory.retention_days(self.history_retention) == 0 or not rts:
            return
        meta = {**decode_clean_record(rec), "map_name": b64name(detail.get("map_name", "")) or None}
        try:
            if await self.hass.async_add_executor_job(hist.add, rts, meta, detail):
                await self._prune_history(force=True)
        except Exception as exc:
            _LOGGER.warning("Could not keep the map of the clean at %s: %s", rts, exc)

    async def _prune_history(self, force: bool = False) -> None:
        """Apply the retention settings: at most hourly, and whenever they or the runs change."""
        now = time.time()
        if not force and now - self._history_pruned_at < 3600:
            return
        self._history_pruned_at = now
        hist = self.history()
        if hist is None:
            return
        try:
            removed = await self.hass.async_add_executor_job(
                hist.prune, now, cleanhistory.retention_days(self.history_retention), self.history_limit)
        except Exception as exc:
            _LOGGER.debug("Clean map history prune failed: %s", exc)
            return
        if removed:
            self._history_png.clear()

    @property
    def map_rotation(self) -> int:
        """How the map is rotated wherever it is shown (0/90/180/270): one setting for the
        whole integration entry, not per browser, so every viewer and device agrees."""
        try:
            value = int(self.entry.options.get(OPT_MAP_ROTATION, 0)) if self.entry else 0
        except (TypeError, ValueError):
            value = 0
        return value if value in (0, 90, 180, 270) else 0

    async def async_set_map_rotation(self, degrees: int) -> None:
        if self.entry is None or int(degrees) not in (0, 90, 180, 270):
            return
        opts = dict(self.entry.options)
        opts[OPT_MAP_ROTATION] = int(degrees)
        self.hass.config_entries.async_update_entry(self.entry, options=opts)
        self.async_update_listeners()

    @property
    def locating_animation(self) -> bool:
        """Hand-drawn "locating" animation in the sidebar page in place of a map image
        that isn't available yet (just off the dock, not yet localised); on by default."""
        return bool(self.entry.options.get(OPT_LOCATING_ANIMATION, True)) if self.entry else True

    async def async_set_locating_animation(self, on: bool) -> None:
        if self.entry is None:
            return
        opts = dict(self.entry.options)
        opts[OPT_LOCATING_ANIMATION] = bool(on)
        self.hass.config_entries.async_update_entry(self.entry, options=opts)
        self.async_update_listeners()

    async def async_set_history(self, retention: str | None = None, limit: int | None = None) -> None:
        """Change how long (and how many) clean maps are kept; applied at once."""
        if self.entry is None:
            return
        opts = dict(self.entry.options)
        if retention is not None:
            if retention not in cleanhistory.RETENTION_DAYS:
                raise ValueError(f"unknown retention {retention!r}")
            opts[OPT_HISTORY_KEEP] = retention
        if limit is not None:
            opts[OPT_HISTORY_LIMIT] = max(cleanhistory.MIN_LIMIT, min(cleanhistory.MAX_LIMIT, int(limit)))
        self.hass.config_entries.async_update_entry(self.entry, options=opts)
        await self._prune_history(force=True)
        self.async_update_listeners()

    async def async_history_list(self) -> dict:
        """Kept runs and the runs still on the robot, newest first, with the settings and the
        space used. A run that is only on the robot can still be drawn (read on demand)."""
        hist = self.history()
        kept = await self.hass.async_add_executor_job(hist.entries) if hist else []
        usage = await self.hass.async_add_executor_job(hist.usage) if hist else {"runs": 0, "bytes": 0}
        recs = (self.settings.get("records") or {}).get("record_list") or []
        robot = {int(r.get("timestamp") or 0): r for r in recs if r.get("timestamp")}
        runs = [{**m, "kept": True, "on_robot": m.get("started") in robot} for m in kept]
        seen = {m.get("started") for m in kept}
        runs += [{**decode_clean_record(r), "kept": False, "on_robot": True}
                 for ts, r in robot.items() if ts not in seen]
        runs.sort(key=lambda m: m.get("started") or 0, reverse=True)
        return {"runs": runs, "retention": self.history_retention, "limit": self.history_limit,
                "retention_options": list(cleanhistory.RETENTION_DAYS), "usage": usage}

    async def async_history_image(self, started: int) -> bytes:
        """One run's map as a PNG: from the kept copy if there is one, else read from the robot
        (and kept, if history is on). The last few drawn are held in memory."""
        started = int(started)
        if started in self._history_png:
            self._history_png.move_to_end(started)
            return self._history_png[started]
        hist = self.history()
        detail = await self.hass.async_add_executor_job(hist.get, started) if hist else None
        if detail is None:
            recs = (self.settings.get("records") or {}).get("record_list") or []
            rec = next((r for r in recs if int(r.get("timestamp") or 0) == started), None)
            if rec is None:
                raise cleanhistory.HistoryError("that clean was not kept and the robot no longer has it")
            code = self.status_code
            if code in CLEANING_CODES or code in PAUSED_CODES or code == 4 or self.map_lock.locked():
                raise cleanhistory.HistoryError(f"{self.device_name} is busy; this clean was not kept, so its "
                                                "map is read from the robot once it is docked")
            detail = await self.hass.async_add_executor_job(
                self.client.get_clean_record_detail, rec.get("record_index", 0))
            await self._keep_run(rec, detail)
        png = await self.hass.async_add_executor_job(lambda: _png(render_record(detail)))
        self._history_png[started] = png
        while len(self._history_png) > 6:
            self._history_png.popitem(last=False)
        return png

    async def async_history_delete(self, started: int) -> bool:
        hist = self.history()
        self._history_png.pop(int(started), None)
        return bool(hist and await self.hass.async_add_executor_job(hist.delete, int(started)))

    def room_freshness(self) -> dict[str, dict]:
        """{room name: {last_cleaned, coverage}} for the current map."""
        out = {}
        for key, v in self.rooms_last_cleaned.items():
            if key.startswith(f"{self.map_id}:"):
                out[v.get("name") or key] = {"last_cleaned": v.get("last_cleaned"), "coverage": v.get("coverage")}
        for key, v in self.rooms_last_run.items():
            if key.startswith(f"{self.map_id}:"):
                out.setdefault(v.get("name") or key, {"last_cleaned": None, "coverage": None}).update({
                    "last_run": v.get("ts"), "last_run_coverage": v.get("coverage"),
                    "last_run_passed": v.get("passed"), "last_run_min": v.get("min"), "min_coverage": self.room_min_coverage(key)})
        return out

    def consumables_percent(self) -> dict[str, int]:
        """Remaining life per consumable as a percentage, by label."""
        raw = (self.data or {}).get("consumables") or {}
        out = {}
        for key, limit_h in CONSUMABLE_LIMITS_H.items():
            mins = raw.get(key)
            if mins is None:
                continue
            out[CONSUMABLE_LABELS[key]] = max(0, min(100, round(100 * (1 - mins / 60 / limit_h))))
        return out

    def _note_latest_record(self) -> None:
        recs = (self.settings.get("records") or {}).get("record_list") or []
        if recs:
            self._last_record_ts = max(r.get("timestamp") or 0 for r in recs)

    async def _fetch_new_record(self) -> dict | None:
        """The clean record the robot just wrote, if it is newer than any seen."""
        try:
            raw = await self.hass.async_add_executor_job(self.client.get_clean_records)
        except Exception as exc:
            _LOGGER.debug("Records fetch after clean failed: %s", exc)
            return None
        self.settings["records"] = raw
        recs = raw.get("record_list") or []
        if not recs:
            return None
        newest = max(recs, key=lambda r: r.get("timestamp") or 0)
        ts = newest.get("timestamp") or 0
        if not ts or (self._last_record_ts is not None and ts <= self._last_record_ts):
            return None   # no usable timestamp on the newest record, or nothing new
        self._last_record_ts = ts
        return decode_clean_record(newest)

    CAPS_ATTEMPTS = 5

    async def _fetch_capabilities(self) -> None:
        """Component list and which optional settings and dock actions answer. Read
        once, but a probe that ended in a transport error (the robot's Wi-Fi still
        waking after a Home Assistant restart, say) is inconclusive and is repeated on
        a later poll, up to CAPS_ATTEMPTS, so an entity is not missing until the next
        restart just because one request timed out."""
        complete = True
        try:
            self.components = await self.hass.async_add_executor_job(self.client.get_components)
        except AuthError as exc:
            raise ConfigEntryAuthFailed(str(exc)) from exc
        except Exception as exc:
            complete = False
            _LOGGER.debug("getComponentList failed: %s", exc)
        try:
            probed, ok = await self.hass.async_add_executor_job(self.client.probe_bool_settings)
            complete = complete and ok
            # keep anything found on an earlier attempt
            merged = {**self.bool_settings, **probed}
            self.bool_settings_supported = list(merged)
            self.bool_settings = merged
        except Exception as exc:
            complete = False
            _LOGGER.debug("Settings probe failed: %s", exc)
        try:
            actions, ok = await self.hass.async_add_executor_job(self.client.probe_dock_actions)
            complete = complete and ok
            self.dock_actions = sorted(set(self.dock_actions) | set(actions))
        except Exception as exc:
            complete = False
            _LOGGER.debug("Dock probe failed: %s", exc)
        self._caps_attempts += 1
        if complete or self._caps_attempts >= self.CAPS_ATTEMPTS:
            if not complete:
                _LOGGER.info("%s: capability probe still inconclusive after %d attempts; "
                             "using what answered (restart to probe again)", self.device_name, self._caps_attempts)
            self._caps_fetched = True
        else:
            _LOGGER.debug("%s: capability probe inconclusive, trying again next poll", self.device_name)

    async def _refresh_settings(self) -> None:
        self.settings = await self.hass.async_add_executor_job(self.client.get_settings)
        self.settings_read_at = time.time()
        self._decode_schedules()
        if self._last_record_ts is None:
            self._note_latest_record()
        if self.bool_settings_supported:
            self.bool_settings = await self.hass.async_add_executor_job(
                self.client.get_bool_settings, self.bool_settings_supported)
        try:
            self.presets = await self.hass.async_add_executor_job(self._read_presets)
        except Exception as exc:
            _LOGGER.debug("Preset read failed: %s", exc)

    def _read_presets(self) -> list[dict]:
        rules = self.client.get_presets()
        if not rules:
            return []
        names = self.map_names()
        out = []
        for rule in rules:
            map_id = rule.get("map_id")
            try:
                detail = self.client.get_preset_detail(map_id, rule["rule_id"])
            except Exception as exc:
                _LOGGER.debug("Preset %s detail failed: %s", rule.get("rule_id"), exc)
                detail = None
            room_names = ({r["id"]: b64name(r.get("name", "")) for r in self.rooms}
                          if map_id == self.map_id else self._room_names_for(map_id))
            out.append(decode_preset(rule, detail, room_names, names.get(map_id)))
        return out

    def _room_names_for(self, map_id: int) -> dict[int, str]:
        if map_id not in self._room_name_cache:
            try:
                md = self.client.get_map_data(map_id)
                self._room_name_cache[map_id] = {a["id"]: b64name(a.get("name", ""))
                                                 for a in md.get("area_list", []) if a.get("type") == "room"}
            except Exception:
                return {}
        return self._room_name_cache[map_id]

    def find_preset(self, ref) -> dict | None:
        """Preset by id, or by name (accent-insensitive, exact then partial)."""
        try:
            rid = int(ref)
            for p in self.presets:
                if p["id"] == rid:
                    return p
        except (TypeError, ValueError):
            pass
        wanted = fold(str(ref).strip())
        exact = [p for p in self.presets if fold(p["name"]) == wanted]
        partial = [p for p in self.presets if wanted and wanted in fold(p["name"])]
        hits = exact or partial
        return hits[0] if len(hits) == 1 else None

    async def _fetch_status(self) -> dict[str, Any]:
        """get_status with a short retry so one dropped packet doesn't flip
        every entity to unavailable. Tracks reachability for the repair issue
        and adapts the poll interval to what the robot is doing."""
        delay = STATUS_RETRY_DELAY
        for attempt in range(1, STATUS_RETRIES + 1):
            try:
                data = await self.hass.async_add_executor_job(self.client.get_status)
            except AuthError as exc:
                raise ConfigEntryAuthFailed(str(exc)) from exc
            except Exception as exc:
                if not isinstance(exc, (RequestConnectionError, RequestTimeout, OSError)):
                    raise UpdateFailed(f"Failed to fetch vacuum status: {exc}") from exc
                if attempt == STATUS_RETRIES:
                    self._note_failure()
                    raise UpdateFailed(f"Failed to fetch vacuum status: {exc}") from exc
                _LOGGER.debug("Status fetch failed (attempt %d/%d): %s", attempt, STATUS_RETRIES, exc)
                await asyncio.sleep(delay)
                delay *= 2
                continue
            self._note_success()
            self._adapt_interval(data.get("status_code"))
            return data
        raise UpdateFailed("unreachable")   # pragma: no cover

    def _adapt_interval(self, status_code) -> None:
        active = status_code in CLEANING_CODES or status_code == 4
        seconds = min(self.poll_interval, ACTIVE_POLL_INTERVAL) if active else self.poll_interval
        if self.update_interval != timedelta(seconds=seconds):
            self.update_interval = timedelta(seconds=seconds)

    def _note_success(self) -> None:
        self._last_ok = self.hass.loop.time()
        self._first_fail = None
        if self._issue_open:
            ir.async_delete_issue(self.hass, DOMAIN, f"{ISSUE_UNREACHABLE}_{self.entry.entry_id if self.entry else self.client.host}")
            self._issue_open = False

    def _note_failure(self) -> None:
        """After UNREACHABLE_AFTER seconds of failures on a robot that used to
        answer, raise a repair pointing at the known firmware regression."""
        now = self.hass.loop.time()
        if self._last_ok is None:
            return
        if self._first_fail is None:
            self._first_fail = now
            return
        if now - self._first_fail >= UNREACHABLE_AFTER and not self._issue_open:
            ir.async_create_issue(
                self.hass, DOMAIN, f"{ISSUE_UNREACHABLE}_{self.entry.entry_id if self.entry else self.client.host}",
                is_fixable=False, severity=ir.IssueSeverity.WARNING, translation_key=ISSUE_UNREACHABLE,
                translation_placeholders={"name": self.device_name, "host": self.client.host},
                learn_more_url="https://github.com/epg-pers/tapo-rv30-ha#known-issue-firmware-updates-and-local-access",
            )
            self._issue_open = True

    async def async_refresh_soon(self) -> None:
        """Re-poll at 2, 5 and 10 s after a command.

        The robot takes a few seconds to report its new status and the normal poll
        is 30 s, so without this every UI shows the old state for up to 30 s.
        """
        async def _poll() -> None:
            for delay in (2, 3, 5):
                await asyncio.sleep(delay)
                await self.async_refresh()
        self.hass.async_create_task(_poll())

    @callback
    def set_bool_setting_local(self, key: str, value: bool) -> None:
        """Reflect a successful write immediately, before the re-read confirms it."""
        self.bool_settings[key] = value
        if self.data is not None:
            self.data["bool_settings"] = self.bool_settings
        self.async_update_listeners()

    async def async_settings_changed_later(self, delay: float = 2.0) -> None:
        async def _later() -> None:
            await asyncio.sleep(delay)
            await self.async_settings_changed()
        self.hass.async_create_task(_later())

    async def async_settings_changed(self) -> None:
        """Re-read settings right after a write so switches don't wait for the slow cycle."""
        try:
            await self._refresh_settings()
        except AuthError as exc:
            raise ConfigEntryAuthFailed(str(exc)) from exc
        except Exception as exc:
            _LOGGER.debug("Settings refresh after write failed; keeping last settings: %s", exc)
            return
        if self.data is not None:
            self.data["settings"] = self.settings
            self.data["schedules"] = self.schedules
            self.data["bool_settings"] = self.bool_settings
            self.data["presets"] = self.presets
        self.async_update_listeners()

    def _decode_schedules(self) -> None:
        names = {r["id"]: (b64name(r.get("name", "")).strip() or f"Room {r['id']}") for r in self.rooms}
        rules = (self.settings.get("schedules") or {}).get("rule_list") or []
        self.schedules = [decode_schedule(r, names, self.settings.get("dnd")) for r in rules]

    # ---- map ---------------------------------------------------------------------
    def _refresh_position(self, docked: bool) -> None:
        map_data = self.client.get_map_data(self.map_id)
        self._apply_position(map_data, docked)

    def _apply_position(self, map_data: dict, docked: bool, pixels: bytes | None = None) -> None:
        """docked is the status this same poll just fetched, passed in rather than read
        from self.status_code - self.data (and so self.status_code) isn't updated to this
        poll's status until after _async_update_data returns, so reading it here would
        always be one poll stale. That mattered little while docked only widened which
        coordinate was tried; now that it decides which one is tried FIRST, a stale docked
        on the one poll the robot actually just docked would still prefer the vacuum's own
        (possibly pre-dock) coordinate over the dock's."""
        self.vac_pos = map_data.get("real_vac_coor")
        self.current_room = room_at_vac(map_data, pixels)
        self._update_path(map_data)
        # Computed before the base-image check below, so the path attribute stays current
        # even while there is no picture yet. Attribute only: a malformed map must not
        # cost the position update.
        try:
            self.path_px = path_pixels(map_data, self.path_points)
        except Exception as exc:
            _LOGGER.debug("Path pixels failed: %s", exc)
            self.path_px = []
        if self._map_base is None:
            return
        img = self._map_base.copy()
        try:
            if len(self.path_points) > 1:
                to_px = _px_transform(map_data)
                img = draw_clean_path(img, to_px, self.path_points, map_data.get("resolution"))
            vac = vacuum_position_grid(map_data, docked=docked)
            if vac:
                gx, gy, from_dock = vac
                vx, vy = _grid_px(gx, gy, map_data["height"])
                if from_dock:
                    # Centred on the dock, the marker (sized to the sweep width) is wider
                    # than the dock plate and hides it completely. Nudge it above the dock
                    # (towards the room, away from the wall the dock backs onto) so both
                    # read as separate objects, the way the Tapo app shows it - not a real
                    # "in front of the dock" (no heading is available to know which way the
                    # dock actually opens), just enough offset that nothing's hidden. Only
                    # when this really is the dock's own coordinate (vacuum_position_grid
                    # can still fall back to the vacuum's own, stale or not, while docked)
                    # and clamped so a dock near the image edge can't push the marker off it.
                    vy = max(vy - dock_marker_offset_px(map_data.get("resolution")), 0)
                _draw_vacuum(img, vx, vy, resolution=map_data.get("resolution"))
            # Furniture is baked into _map_base underneath the path/vacuum just drawn, so
            # today's base layer always wins there - the trail and the marker never show
            # through it. Redraw it once more, slightly see-through, on top of both: the
            # same thing the Tapo app itself does when the robot is cleaning under a piece
            # of furniture, instead of either hiding the marker or hiding the furniture.
            furniture = map_data.get("furniture_list") or []
            if furniture and self.draws_furniture:
                _draw_furniture(img, furniture, _px_transform(map_data), alpha=0.75)
        except Exception as exc:
            # The position/path overlay is decoration: a map without origin
            # data or a malformed path must never cost the whole rendered
            # image (the failure used to abort before map_image_bytes was
            # set, leaving the map image entity "unknown"). Warn once —
            # this can fail on every poll of a fresh map.
            if not self._overlay_warned:
                self._overlay_warned = True
                _LOGGER.warning("Map position overlay failed, drawing the bare map: %s", exc)
            else:
                _LOGGER.debug("Map position overlay failed: %s", exc)
        else:
            self._overlay_warned = False    # a later failure (e.g. new map) warns again
        self.map_image_bytes = _png(img, fast=True)

    def _update_path(self, map_data: dict) -> None:
        """Read the run's path while the robot is active (new path_id = new run)."""
        path_id = map_data.get("path_id")
        code = self.status_code
        active = code in CLEANING_CODES or code in PAUSED_CODES or code == 4
        if path_id is None or not active:
            return
        if path_id != self._path_id:
            self._path_id = path_id
            self.path_points = []
        try:
            r = self.client.get_path(path_id, 0)
            if r.get("pos_array") and r.get("pos_len"):
                self.path_points = decode_path(r["pos_array"], int(r["pos_len"]))
        except Exception as exc:
            _LOGGER.debug("Path fetch failed: %s", exc)

    async def async_request_map_refresh(self) -> None:
        """Re-render the map on the next poll (after set_map).

        Uses the current status to pick the threshold, since while docked
        (the only state the map editor can save in) that threshold is the
        larger, docked one - the undocked one could be smaller and leave the
        forced render still short of it.
        """
        self._map_tick = self._map_cycles_for(self.status_code)
        await self.async_refresh_soon()

    def _refresh_map(self, docked: bool) -> None:
        self._room_name_cache.clear()
        current_id, map_list = self.client.get_map_info()
        self.maps = [{"id": m["map_id"], "name": b64name(m.get("map_name", "")), "current": m["map_id"] == current_id,
                      "saved": m.get("is_saved", True) is not False}
                     for m in map_list]
        map_data = self.client.get_map_data(current_id)
        self.map_id = current_id
        self.map_name = b64name(map_data.get("map_name", ""))
        self.rooms = [a for a in map_data.get("area_list", []) if a.get("type") == "room"]
        self._map_layers = {"map_id": current_id, "map_name": self.map_name,
                            "area_list": list(map_data.get("area_list") or []),
                            "furniture_list": list(map_data.get("furniture_list") or [])}
        try:
            mapsnapshot.auto_snapshot(self.hass, self, self._map_layers)
        except Exception as exc:
            _LOGGER.warning("Map auto-snapshot failed: %s", exc)
        render_started = time.monotonic()
        pixels = grid_pixels(map_data)
        self._map_base, self.room_geometry, self.map_geometry = render_map(
            map_data, draw_furniture=self.draws_furniture, pixels=pixels)
        render_ms = (time.monotonic() - render_started) * 1000
        self._live_map = {k: map_data.get(k) for k in ("width", "height", "pix_len", "map_data", "resolution", "real_origin_coor", "area_list", "map_id")}
        self._live_pixels = pixels
        self._apply_position(map_data, docked, pixels)
        # Timed so a slow full-map render (the heaviest thing this integration does
        # periodically) shows up directly in debug logs instead of only as a CPU graph
        # with nothing to pin the cause on.
        _LOGGER.debug("Map rendered: %d bytes, %d rooms, %d furniture, render %.0f ms",
                      len(self.map_image_bytes or b""), len(self.rooms),
                      len(map_data.get("furniture_list") or []), render_ms)

    def rooms_named(self) -> list[dict]:
        """Rooms of the current map with the decoded name under name_text."""
        return [{**r, "name_text": b64name(r.get("name", "")).strip() or f"Room {r['id']}"} for r in self.rooms]

    def map_names(self) -> dict[int, str]:
        """{map_id: name} for every map stored on the vacuum."""
        _, map_list = self.client.get_map_info()
        return {m["map_id"]: b64name(m.get("map_name", "")) for m in map_list}

    def list_rooms_all_maps(self) -> tuple[int | None, list[tuple[int, str, list[tuple[int, str]]]]]:
        """(active map id, [(map_id, map_name, [(room_id, room_name), ...]), ...])
        in one live read. The active id comes from the same getMapInfo answer
        as the map list — not from the cached self.map_id, which can lag until
        the next full map refresh when the map is switched in the Tapo app."""
        current_id, map_list = self.client.get_map_info()
        out = []
        for map_id, map_name in {m["map_id"]: b64name(m.get("map_name", "")) for m in map_list}.items():
            map_data = self.client.get_map_data(map_id)
            rooms = [(a["id"], b64name(a.get("name", "")).strip() or f"Room {a['id']}")
                     for a in map_data.get("area_list", []) if a.get("type") == "room"]
            out.append((map_id, map_name, rooms))
        return current_id, out

    def segment_index(self) -> tuple[int, dict[int, set[int]], dict[int, str]]:
        """(active map id, {map_id: room ids}, {map_id: name}) read live, for clean_area."""
        current_id, map_list = self.client.get_map_info()
        known, names = {}, {}
        for m in map_list:
            mid = m["map_id"]
            names[mid] = b64name(m.get("map_name", ""))
            try:
                data = self.client.get_map_data(mid)
            except Exception as exc:
                if mid == current_id:
                    raise
                _LOGGER.debug("Map %s unreadable for clean_area: %s", mid, exc)
                continue
            known[mid] = {a["id"] for a in data.get("area_list", []) if a.get("type") == "room"}
        return current_id, known, names

    def start_refused(self) -> str | None:
        """Why a new clean cannot start right now (or None if clear to start)."""
        if self.map_lock.locked() or getattr(self, "_map_busy", False):
            return "is updating map data; wait a moment"
        code = self.status_code
        if code in PAUSED_CODES:
            return "is paused; resume or stop it first"
        if code in CLEANING_CODES or code == 4:
            return "is cleaning; stop it first"
        return None

    def resolve_rooms_live(
        self, name_patterns: list[str], map_name: str | None = None,
        map_id: int | None = None, room_ids: list[int] | None = None,
    ) -> tuple[list[int], int]:
        """Resolve room names (or check room ids) against the vacuum's live maps ->
        (room_ids, map_id)."""
        current_map_id, map_list = self.client.get_map_info()
        return resolve_rooms(current_map_id, map_list, self.client.get_map_data,
                             name_patterns, map_name, map_id, room_ids)
