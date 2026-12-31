"""Smart cleaning planner: the decisions, with no Home Assistant imports.

Ported from upstream epg-pers/tapo-rv30-ha v0.20.0 (planlogic.py) and
extended for this fork: a configurable run policy (one run per window or
repeat while something is due, with a minimum gap), an away condition that
can watch any entity instead of only person entities (an input_boolean
"someone is home" switch, a device tracker, a group), room-occupancy
sources that work without motion sensors (people assigned to a Home
Assistant area count as the room being in use), and configurable
notifications.

planner.py gathers a Snapshot of the house and the robot each minute (or
when something it watches changes) and asks decide() what to do.
Everything here is plain data in, plain data out, so every rule has a
unit test.
"""
from __future__ import annotations

import bisect
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

DAY = 86400.0
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
TARGET_CHOICES = (0, 1, 2, 3, 4, 5, 7, 14)          # 0 = leave this room out
RUN_CHOICES = ("once", "repeat")                     # once = one run per window (upstream)
SUCTION_CHOICES = ("quiet", "standard", "turbo", "max", "ultra")   # a room's preferred suction (None = robot's own)
DEFAULT_MIN_COVERAGE = 75                      # % of a room a run must cover to count as cleaning it (per-room override: min_coverage)
WATER_CHOICES = ("off", "low", "medium", "high")     # a room's preferred mop water, used only while a mop is attached

_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class PlannerError(Exception):
    """A planner request that cannot be done (shown to the user as is)."""


DEFAULT_CONFIG: dict = {
    "enabled": False,            # off until the user turns it on
    "preview": True,             # log what it would do, never start the robot
    "default_target_days": 2,
    "rooms": {},                 # "map_id:room_id" -> {target_days, add_sensors, remove_sensors, ignore_occupancy,
                                 #                      preferred_time, suction, water, min_coverage}
    "windows": {"weekdays": ["09:00", "17:00"], "weekends": ["10:00", "16:00"]},
    "require_away": True,
    "away_source": "persons",    # "persons" (upstream: the person entities below) or "entity" (one chosen entity)
    "away_entity": None,         # e.g. input_boolean.someone_home — its state decides, per away_home_states
    "away_home_states": ["home", "on"],   # states of away_entity that count as "the house is occupied"
    "people": None,              # None = every person entity; else the chosen ones (away_source "persons")
    "skip_in_use": True,
    "occupancy_sources": {"area_sensors": True, "area_people": True, "manual": True},
    # area_sensors: motion/occupancy/presence binary sensors in the room's areas
    # area_people:  person entities assigned to the room's area (state = the area's name)
    # manual:       per-room add_sensors (any entity, busy states = binary "on", person not "home")
    "clear_minutes": 10,         # a motion sensor counts as in use until it has been off this long
    "min_battery": 40,
    "avoid_schedules": True,     # hold off when one of the robot's own schedules starts within the hour
    "away_override_minutes": 0,  # 0 = wait for the house to be empty; N = after waiting N min for that, clean anyway
    "on_return": "finish_room",  # someone comes home mid-run: "finish_room" (then dock) or "keep_going"
    "runs_per_window": "once",  # "once" (upstream) or "repeat" while rooms are due
    "min_run_gap_minutes": 120,  # with "repeat": at least this long between planner runs
    "pre_clean_lead_minutes": 0,  # 0 = start as soon as due; N = warn N min first (binary_sensor), then start
    "notify": {
        "persistent": False,
        "input_texts": [], "text_entities": [], "notify_services": [],   # any number of each, e.g. two phones
        "events": {"start": True, "blocked": False, "done": False, "error": False},
        # start:   a run starts
        # blocked: a due set has been waiting a long time (the threshold is set by
        #          planner.py, which turns the wait reasons into notify texts)
        # done:    a planner-started run finishes (the robot docks)
        # error:   the robot refused or could not be reached when a run tried to start
    },
}

NOTIFY_EVENTS = ("start", "blocked", "done", "error")

_TRUE_FALSE = ("enabled", "preview", "require_away", "skip_in_use", "avoid_schedules")


def _migrate_notify(raw: dict) -> dict:
    """Pre-v7.9 notify config - a single `notify_service` / `input_text` / `text_entity`
    target and a `when` of "start" or "start_and_blocked" - translated into the current
    shape (any number of each target, one on/off switch per notification event)."""
    out = {k: v for k, v in raw.items()
           if k in ("persistent", "events", "notify_services", "input_texts", "text_entities")}
    if raw.get("notify_service") and not out.get("notify_services"):
        out["notify_services"] = [raw["notify_service"]]
    if raw.get("input_text") and not out.get("input_texts"):
        out["input_texts"] = [raw["input_text"]]
    if raw.get("text_entity") and not out.get("text_entities"):
        out["text_entities"] = [raw["text_entity"]]
    if "when" in raw and "events" not in out:
        out["events"] = {"start": True, "blocked": raw["when"] == "start_and_blocked",
                         "done": False, "error": False}
    return out


def merged_config(stored: dict | None) -> dict:
    """Stored config over the defaults, nested dicts merged one level deep."""
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT_CONFIG.items()}
    for key, value in (stored or {}).items():
        if key == "notify" and isinstance(value, dict):
            value = _migrate_notify(value)
        if key in cfg and isinstance(cfg[key], dict) and isinstance(value, dict):
            cfg[key].update(value)
        elif key in cfg:
            cfg[key] = value
    return cfg


def hhmm(value: str) -> int:
    h, m = str(value).split(":")[:2]
    return int(h) * 60 + int(m)


def fmt_hhmm(minutes: int) -> str:
    return f"{minutes // 60 % 24:02d}:{minutes % 60:02d}"


def room_min_coverage(cfg: dict, key: str) -> int:
    """Percent of the room a run must cover to reset its freshness (default 75)."""
    try:
        pct = int((cfg["rooms"].get(key) or {}).get("min_coverage", DEFAULT_MIN_COVERAGE))
    except (TypeError, ValueError):
        return DEFAULT_MIN_COVERAGE
    return pct if 1 <= pct <= 100 else DEFAULT_MIN_COVERAGE


def room_target(cfg: dict, key: str) -> int:
    return int((cfg["rooms"].get(key) or {}).get("target_days", cfg["default_target_days"]))


def room_score(last_cleaned: float | None, target_days: int, now_ts: float) -> float | None:
    """Days since cleaned divided by the target; 1 or more means due. None = left out."""
    if not target_days:
        return None
    if not last_cleaned:
        return 99.0                      # never cleaned since the map was made
    return max(0.0, (now_ts - last_cleaned) / DAY) / target_days


def room_status(last_cleaned: float | None, target_days: int, now_ts: float) -> str:
    if not target_days:
        return "Left out"
    if not last_cleaned:
        return "Overdue"
    since = max(0.0, (now_ts - last_cleaned) / DAY)
    if since >= target_days:
        return "Overdue" if since - target_days >= 1 else "Due today"
    if since < 1:
        return "Fresh"
    left = math.ceil(target_days - since)
    return "In 1 day" if left == 1 else f"In {left} days"


FRESHNESS_DAYS = 4                               # how far back the Rooms freshness graph reaches


def freshness_history(cleans: list[float], target_days: int, now_ts: float,
                      days: int = FRESHNESS_DAYS, step: float = 3600.0) -> list[list]:
    """A room's freshness (days since cleaned / target, 1 = due) over the last `days`, as
    [timestamp, score] points: hourly, plus every clean time, so the line drops to 0 at
    each clean. The score is None before the first known clean. Empty for a room left out."""
    if not target_days:
        return []
    start = now_ts - days * DAY
    ordered = sorted(set(cleans))
    times = {start, now_ts}
    t = math.ceil(start / step) * step
    while t < now_ts:
        times.add(t)
        t += step
    times.update(c for c in ordered if start <= c <= now_ts)
    out: list[list] = []
    for t in sorted(times):
        i = bisect.bisect_right(ordered, t)
        out.append([t, None if i == 0 else round((t - ordered[i - 1]) / DAY / target_days, 3)])
    return out


def freshness_marks(cleans: list[float], target_days: int, now_ts: float,
                    days: int = FRESHNESS_DAYS) -> dict[str, list[float]]:
    """The times within the last `days` when a room was cleaned ("clean") and when it fell due
    ("due"): a clean's target later, unless the room was cleaned again before that."""
    if not target_days:
        return {"clean": [], "due": []}
    start = now_ts - days * DAY
    ordered = sorted(set(cleans))
    due = []
    for i, c in enumerate(ordered):
        nxt = ordered[i + 1] if i + 1 < len(ordered) else math.inf
        d = c + target_days * DAY
        if start <= d <= now_ts and d < nxt:
            due.append(d)
    return {"clean": [c for c in ordered if start <= c <= now_ts], "due": due}


def due_chip(name: str, last_cleaned: float | None, target_days: int, now_ts: float) -> str:
    if not last_cleaned:
        return f"{name} not cleaned yet"
    over = (now_ts - last_cleaned) / DAY - target_days
    if over >= 1:
        n = int(over)
        return f"{name} {n} day{'s' if n != 1 else ''} overdue"
    return f"{name} due today"


DEFAULT_PREFERRED_TOLERANCE = 90    # minutes either side of a room's preferred time


def preferred_band_start(rc: dict, day: datetime) -> datetime | None:
    """Where a room's preferred band opens on `day` (its preferred time minus the tolerance),
    or None when the room has no preferred time."""
    pref = rc.get("preferred_time")
    if not pref:
        return None
    tol = int(rc.get("preferred_tolerance_minutes", DEFAULT_PREFERRED_TOLERANCE))
    m = max(0, hhmm(pref) - tol)
    return day.replace(hour=m // 60, minute=m % 60, second=0, microsecond=0)


def preferred_hold(rc: dict, now: datetime, windows: list[tuple[int, int]]) -> bool:
    """True while a room with a preferred time waits: its band opens later, and overlaps a
    cleaning window still ahead today (windows are (start, end) minutes). Otherwise the room is
    cleaned as usual."""
    band = preferred_band_start(rc, now)
    if band is None or band <= now:
        return False
    pref = hhmm(rc["preferred_time"])
    tol = int(rc.get("preferred_tolerance_minutes", DEFAULT_PREFERRED_TOLERANCE))
    m = now.hour * 60 + now.minute
    b0, b1 = max(0, pref - tol), pref + tol
    return any(start < b1 and end > max(b0, m) for start, end in windows)


def room_levels(rc: dict, mop_attached: bool) -> dict:
    """A room's preferred cleaning levels as {"suction": name, "water": name}: only what is set.
    The water level is dropped while no mop is attached (there is no tank to meter)."""
    out = {}
    if rc.get("suction") in SUCTION_CHOICES:
        out["suction"] = rc["suction"]
    if mop_attached and rc.get("water") in WATER_CHOICES:
        out["water"] = rc["water"]
    return out


def compatible_group(keys: list[str], cfg: dict, mop_attached: bool) -> tuple[list[str], dict]:
    """Rooms that can share one run, and the levels to run them with. The robot takes one suction
    and one water level per run (it stores no per-room levels), so the first room (the most
    overdue) sets the levels and only rooms with exactly the same preferences join it: a room that
    leaves a level on "robot's own" is not mixed with one that sets it. Rooms left out keep waiting."""
    group, levels = [], None
    for key in keys:
        want = room_levels(cfg["rooms"].get(key) or {}, mop_attached)
        if levels is None:
            levels = want
        if want == levels:
            group.append(key)
    return group, levels or {}


def windows_for_day(day: datetime, cfg: dict) -> list[tuple[int, int]]:
    """The cleaning windows of a day as (start, end) minutes after midnight: one or two, for
    weekdays or weekends. Stored as one "HH:MM" pair or a list of pairs."""
    kind = "weekends" if day.weekday() >= 5 else "weekdays"
    value = cfg["windows"][kind]
    pairs = [value] if value and isinstance(value[0], str) else value
    return [(hhmm(s), hhmm(e)) for s, e in pairs if hhmm(s) < hhmm(e)]


def current_window(now: datetime, cfg: dict) -> int | None:
    """Index (in windows_for_day) of the window open now, or None."""
    m = now.hour * 60 + now.minute
    for i, (start, end) in enumerate(windows_for_day(now, cfg)):
        if start <= m < end:
            return i
    return None


def in_window(now: datetime, cfg: dict) -> bool:
    return current_window(now, cfg) is not None


def window_instances(now: datetime, cfg: dict, days: int = 8) -> list[tuple[datetime, datetime, int]]:
    """Every cleaning window from now on, in order: (opens, closes, index in its day)."""
    out = []
    for offset in range(days):
        day = now + timedelta(days=offset)
        for i, (start, end) in enumerate(windows_for_day(day, cfg)):
            opens = day.replace(hour=start // 60, minute=start % 60, second=0, microsecond=0)
            close = day.replace(hour=end // 60, minute=end % 60, second=0, microsecond=0)
            if close > now:
                out.append((opens, close, i))
    return out


def next_window_start(now: datetime, cfg: dict) -> datetime:
    """The next time a window opens (later today if one still has to open, else a later day)."""
    for opens, _close, _index in window_instances(now, cfg):
        if opens > now:
            return opens
    return now + timedelta(days=1)


def window_key(now: datetime, index: int = 0) -> str:
    """One run per window: a window is identified by its date, and by its index when a day has two
    (the first keeps the plain date, so runs stored before there were two windows still match)."""
    day = now.strftime("%Y-%m-%d")
    return day if index == 0 else f"{day}#{index}"


def active_window_key(now: datetime, cfg: dict) -> str | None:
    index = current_window(now, cfg)
    return None if index is None else window_key(now, index)


def schedule_soon(now: datetime, schedules: list[dict], minutes: int = 60) -> dict | None:
    """An enabled robot schedule starting within `minutes` (that the robot will really run)."""
    m_now = now.hour * 60 + now.minute
    today, tomorrow = DAYS[now.weekday()], DAYS[(now.weekday() + 1) % 7]
    for s in schedules or []:
        if not s.get("enabled") or s.get("blocked_by_dnd"):
            continue
        try:
            start = hhmm(s.get("time", ""))
        except (ValueError, AttributeError):
            continue
        days = s.get("days") or []
        if s.get("date"):
            today_on = s["date"] == now.date().isoformat()
            tomorrow_on = s["date"] == (now + timedelta(days=1)).date().isoformat()
        else:
            today_on, tomorrow_on = today in days, tomorrow in days
        if (today_on and 0 <= start - m_now <= minutes) or (tomorrow_on and 0 <= start + 1440 - m_now <= minutes):
            return s
    return None


def _minutes(value) -> int:
    try:
        return int(float(value)) % 1440
    except (TypeError, ValueError, OverflowError):
        return 0


def dnd_until(dnd: dict | None, now: datetime) -> str | None:
    """The end time of the robot's Do Not Disturb if it covers now, else None."""
    if not dnd or not dnd.get("do_not_disturb"):
        return None
    start, end = int(dnd.get("s_min", 0)), int(dnd.get("e_min", 0))
    m = now.hour * 60 + now.minute
    inside = (start == end) or (start <= m < end if start < end else (m >= start or m < end))
    return fmt_hhmm(end) if inside else None


def sensors_in_use(readings: list[tuple[str, bool, float | None]], now_ts: float,
                   clear_minutes: int) -> list[str]:
    """Names of the sensors that make a room in use: on now, or off for less than clear_minutes.
    readings: (name, is_on, last_changed_ts)."""
    out = []
    for name, is_on, changed in readings:
        if is_on or (changed is not None and now_ts - changed < clear_minutes * 60):
            out.append(name)
    return out


def busy_state(entity_id: str, state: str, home_states: list[str]) -> bool:
    """Whether an entity's state counts as "the house is occupied": a person or
    tracker is busy unless it is home; anything else is busy when its state is
    one of home_states (an input_boolean "someone home" that is on, ...)."""
    domain = entity_id.split(".", 1)[0]
    if domain in ("person", "device_tracker"):
        return state not in ("home", "unavailable", "unknown")
    return state in home_states


def merged_notify(cfg: dict) -> dict:
    stored = cfg.get("notify") or {}
    events = dict(DEFAULT_CONFIG["notify"]["events"])
    events.update(stored.get("events") or {})
    return {
        "persistent": bool(stored.get("persistent", False)),
        "input_texts": list(stored.get("input_texts") or []),
        "text_entities": list(stored.get("text_entities") or []),
        "notify_services": list(stored.get("notify_services") or []),
        "events": events,
    }


@dataclass
class RoomState:
    key: str
    name: str
    last_cleaned: float | None
    target_days: int
    in_use_by: list[str] = field(default_factory=list)
    skipped_today: bool = False


@dataclass
class Snapshot:
    now: datetime
    robot_docked: bool
    robot_busy: str | None
    robot_error: bool
    battery: int | None
    dnd: dict | None
    people_home: list[str]
    schedules: list[dict]
    skip_today: bool
    ran_window: str | None
    rooms: list[RoomState]
    robot_now: datetime | None = None
    mop_attached: bool = False         # a mop is on the robot: rooms' water preference applies
    people_wait_minutes: float = 0.0   # how long the house has been occupied while a run was otherwise ready
    presence_triggered: bool = False   # evaluated because someone came or went: preferred times do not hold the run


@dataclass
class Decision:
    action: str                       # "clean", "wait" or "idle"
    status: str                       # one line for the page and the sensor
    rooms: list[str] = field(default_factory=list)      # room keys, most overdue first
    names: list[str] = field(default_factory=list)
    chips: list[str] = field(default_factory=list)       # why these rooms
    waiting_for: str | None = None    # short code: off, nothing_due, skipped, window, ran, busy, error, dnd, battery, people, schedule, in_use, gap, retry


def away_override_due(snap: Snapshot, cfg: dict) -> bool:
    """The house has stayed occupied for the configured wait, so clean anyway (0 = never)."""
    limit = int(cfg.get("away_override_minutes") or 0)
    return limit > 0 and snap.people_wait_minutes >= limit


def _names(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def decide(snap: Snapshot, cfg: dict) -> Decision:
    if not cfg.get("enabled"):
        return Decision("idle", "Planner is off", waiting_for="off")
    now = snap.robot_now or snap.now
    now_ts = now.timestamp()
    scored = []
    for r in snap.rooms:
        score = room_score(r.last_cleaned, r.target_days, now_ts)
        if score is not None and score >= 1 and not r.skipped_today:
            scored.append((score, r))
    scored.sort(key=lambda t: -t[0])
    due = [r for _, r in scored]
    chips = [due_chip(r.name, r.last_cleaned, r.target_days, now_ts) for r in due]
    keys, names = [r.key for r in due], [r.name for r in due]

    def wait(status: str, code: str) -> Decision:
        return Decision("wait", status, keys, names, chips, code)

    if not due:
        return Decision("idle", "Nothing is due", waiting_for="nothing_due")
    if snap.skip_today:
        return wait("Skipped for today", "skipped")
    if not in_window(now, cfg):
        opens = next_window_start(now, cfg)
        when = opens.strftime("%H:%M") if opens.date() == now.date() else opens.strftime("%a %H:%M")
        return wait(f"Waiting for the cleaning window at {when}", "window")
    if snap.ran_window == active_window_key(now, cfg):
        return wait("Already cleaned in today's window", "ran")
    if snap.robot_error:
        return wait("The robot reports a problem", "error")
    if snap.robot_busy or not snap.robot_docked:
        return wait("The robot is busy", "busy")
    until = dnd_until(snap.dnd, now)
    if until:
        return wait(f"Do Not Disturb until {until}", "dnd")
    if int(cfg.get("min_battery", 0)) and snap.battery is None:
        return wait("Battery level is unknown", "battery")
    if snap.battery is not None and snap.battery < int(cfg.get("min_battery", 0)):
        return wait(f"Battery at {snap.battery}%, waiting for {cfg['min_battery']}%", "battery")
    if cfg.get("require_away") and snap.people_home and not away_override_due(snap, cfg):
        n = len(snap.people_home)
        return wait(f"Waiting: {_names(snap.people_home)} {'is' if n == 1 else 'are'} home", "people")
    if cfg.get("avoid_schedules"):
        soon = schedule_soon(now, snap.schedules)
        if soon:
            return wait(f"A schedule on the robot runs at {soon.get('time')}", "schedule")
    ahead = [w for w in windows_for_day(now, cfg) if w[1] > now.hour * 60 + now.minute]
    held = [r for r in due if preferred_hold(cfg["rooms"].get(r.key, {}), now, ahead)]
    if held and not snap.presence_triggered:
        due = [r for r in due if r not in held]
        if not due:
            until = "; ".join(f"{r.name} from {preferred_band_start(cfg['rooms'][r.key], now):%H:%M}" for r in held)
            return wait(f"Waiting for the preferred time: {until}", "preferred")
    if cfg.get("skip_in_use"):
        free = [r for r in due if not r.in_use_by]
        if not free:
            busy = "; ".join(f"{r.name} ({', '.join(r.in_use_by)})" for r in due)
            return wait(f"Due rooms are in use: {busy}", "in_use")
        due = free
    group, _levels = compatible_group([r.key for r in due], cfg, snap.mop_attached)
    later = [r for r in due if r.key not in group]
    due = [r for r in due if r.key in group]
    names = [r.name for r in due]
    verb = "Would clean" if cfg.get("preview") else "Cleaning"
    status = f"{verb} {_names(names)}"
    if later:
        status += f" (then {_names([r.name for r in later])}, which need other suction/water levels)"
    chip_of = dict(zip(keys, chips))                  # reasons only for the rooms in this run
    return Decision("clean", status, [r.key for r in due], names, [chip_of[r.key] for r in due])


def simulate_windows(snap: Snapshot, cfg: dict, count: int = 6) -> list[dict]:
    """A forward-looking, optimistic preview for the Planner tab: for each of the next `count`
    cleaning windows (today's first, while it has not closed yet), which rooms fall due during
    that window and so get cleaned in it, and when - the moment each one falls due, or the start
    of the window (or now, if it is open already) for rooms due before. A room with a preferred
    time is placed at the start of its band. What decide() alone can say for *this* moment -
    whether the robot is free, charged, or the house is empty - cannot be known for a future
    window, so it is left out; this only projects room freshness forward, "cleaning" (resetting)
    a room's projected last_cleaned once it is picked in an earlier window, so the same room is
    not listed as due again in every window after it."""
    if not cfg.get("enabled"):
        return []
    now = snap.robot_now or snap.now
    last_cleaned = {r.key: r.last_cleaned for r in snap.rooms}
    out: list[dict] = []
    for opens, close, index in window_instances(now, cfg):
        if len(out) >= count:
            break
        # A window is left out once skipped (today) or already run, as decide() would refuse it.
        if (opens.date() == now.date() and snap.skip_today) or snap.ran_window == window_key(opens, index):
            continue
        start_ts = max(opens, now).timestamp()       # an open window can only run from now on
        close_ts = close.timestamp()
        due = []
        for r in snap.rooms:
            if not r.target_days:
                continue
            last = last_cleaned[r.key]
            due_ts = last + r.target_days * DAY if last else start_ts    # never cleaned: due at once
            if due_ts >= close_ts:
                continue                                                 # falls due only after this window
            score = room_score(last, r.target_days, start_ts) or 0
            at = max(start_ts, due_ts)
            band = preferred_band_start(cfg["rooms"].get(r.key, {}), opens)
            if band is not None and band.timestamp() < close_ts:
                at = max(at, band.timestamp())                           # held for its preferred time
            due.append((at, -score, r))
        due.sort(key=lambda t: (t[0], t[1]))
        # One run takes one set of suction / water levels: only the first compatible set is cleaned
        # in this window, the others stay due for the windows after it (as decide() would do).
        group, _ = compatible_group([r.key for _, _, r in due], cfg, snap.mop_attached)
        due = [t for t in due if t[2].key in group]
        out.append({"opens": opens.isoformat(), "today": opens.date() == snap.now.date(),
                    "names": [r.name for _, _, r in due],
                    "due": [{"name": r.name, "at": datetime.fromtimestamp(at, tz=opens.tzinfo).isoformat()}
                            for at, _, r in due]})
        for at, _, r in due:
            last_cleaned[r.key] = at
    return out


def validate_changes(changes: dict, current: dict) -> dict:
    """Check a partial config from the page; unknown keys and bad values are refused."""
    out: dict = {}
    for key, value in (changes or {}).items():
        if key not in DEFAULT_CONFIG:
            raise PlannerError(f"Unknown planner setting '{key}'")
        if key in _TRUE_FALSE:
            out[key] = bool(value)
        elif key == "default_target_days":
            if int(value) not in TARGET_CHOICES:
                raise PlannerError("Pick a target from the list")
            out[key] = int(value)
        elif key == "min_battery":
            out[key] = max(0, min(100, int(value)))
        elif key == "clear_minutes":
            out[key] = max(0, min(240, int(value)))
        elif key == "away_override_minutes":
            out[key] = max(0, min(24 * 60, int(value)))
        elif key == "min_run_gap_minutes":
            out[key] = max(0, min(24 * 60, int(value)))
        elif key == "pre_clean_lead_minutes":
            out[key] = max(0, min(180, int(value)))
        elif key == "on_return":
            if value not in ("finish_room", "keep_going"):
                raise PlannerError("on_return must be finish_room or keep_going")
            out[key] = value
        elif key == "runs_per_window":
            if value not in RUN_CHOICES:
                raise PlannerError("runs_per_window must be once or repeat")
            out[key] = value
        elif key == "away_source":
            if value not in ("persons", "entity"):
                raise PlannerError("away_source must be persons or entity")
            out[key] = value
        elif key == "away_entity":
            if value in (None, ""):
                out[key] = None
            elif isinstance(value, str) and "." in value:
                out[key] = value
            else:
                raise PlannerError("away_entity must be an entity id like input_boolean.someone_home")
        elif key == "away_home_states":
            states = [str(s).strip().lower() for s in value or [] if str(s).strip()]
            if not states:
                raise PlannerError("away_home_states needs at least one state (e.g. home, on)")
            out[key] = sorted(set(states))[:10]
        elif key == "people":
            out[key] = None if value is None else [str(v) for v in value if str(v).startswith("person.")]
        elif key == "occupancy_sources":
            src = dict(current.get("occupancy_sources") or {})
            for name, on in (value or {}).items():
                if name not in ("area_sensors", "area_people", "manual"):
                    raise PlannerError(f"Unknown occupancy source '{name}'")
                src[name] = bool(on)
            out[key] = src
        elif key == "notify":
            note = dict(current.get("notify") or {})
            prefixes = {"notify_services": "notify.", "input_texts": "input_text.", "text_entities": "text."}
            for name, val in (value or {}).items():
                if name == "persistent":
                    note["persistent"] = bool(val)
                elif name == "events":
                    events = dict(note.get("events") or DEFAULT_CONFIG["notify"]["events"])
                    for ev, on in (val or {}).items():
                        if ev not in NOTIFY_EVENTS:
                            raise PlannerError(f"Unknown notify event '{ev}'")
                        events[ev] = bool(on)
                    note["events"] = events
                elif name in prefixes:
                    prefix = prefixes[name]
                    items: list[str] = []
                    for entry in val or []:
                        entry = str(entry)
                        if not entry.startswith(prefix) or len(entry) <= len(prefix):
                            raise PlannerError(f"notify.{name} entries must be {prefix}* entities")
                        if entry not in items:
                            items.append(entry)
                    note[name] = items
                else:
                    raise PlannerError(f"Unknown notify setting '{name}'")
            out[key] = note
        elif key == "windows":
            windows = dict(current["windows"])
            for kind, spec in (value or {}).items():
                if kind not in ("weekdays", "weekends"):
                    raise PlannerError("Windows are HH:MM to HH:MM for weekdays and weekends")
                pairs = [spec] if spec and isinstance(spec[0], str) else spec
                if not 1 <= len(pairs) <= 2:
                    raise PlannerError("A day can have one or two cleaning windows")
                checked = []
                for pair in pairs:
                    if len(pair) != 2 or not all(_TIME.match(str(t)) for t in pair):
                        raise PlannerError("Windows are HH:MM to HH:MM for weekdays and weekends")
                    if pair[0] >= pair[1]:
                        raise PlannerError("A window has to end after it starts")
                    checked.append([str(pair[0]), str(pair[1])])
                checked.sort()
                if len(checked) == 2 and checked[1][0] < checked[0][1]:
                    raise PlannerError("The two cleaning windows of a day must not overlap")
                windows[kind] = checked[0] if len(checked) == 1 else checked
            out[key] = windows
        elif key == "rooms":
            rooms = {k: dict(v) for k, v in current["rooms"].items()}
            for room_key, rc in (value or {}).items():
                merged = rooms.get(room_key, {})
                for field_name, field_value in (rc or {}).items():
                    if field_name == "target_days":
                        if int(field_value) not in TARGET_CHOICES:
                            raise PlannerError("Pick a target from the list")
                        merged[field_name] = int(field_value)
                    elif field_name in ("add_sensors", "remove_sensors"):
                        merged[field_name] = sorted({str(s) for s in field_value or []
                                                     if "." in str(s) and not str(s).startswith("zone.")})
                    elif field_name == "ignore_occupancy":
                        merged[field_name] = bool(field_value)
                    elif field_name == "preferred_time":
                        if field_value in (None, ""):
                            merged[field_name] = None
                        elif _TIME.match(str(field_value)):
                            merged[field_name] = str(field_value)
                        else:
                            raise PlannerError("Preferred time is HH:MM, or empty for none")
                    elif field_name == "suction":
                        if field_value in (None, ""):
                            merged[field_name] = None
                        elif str(field_value).lower() in SUCTION_CHOICES:
                            merged[field_name] = str(field_value).lower()
                        else:
                            raise PlannerError(f"Suction is one of {', '.join(SUCTION_CHOICES)}, or empty for the robot's own")
                    elif field_name == "water":
                        if field_value in (None, ""):
                            merged[field_name] = None
                        elif str(field_value).lower() in WATER_CHOICES:
                            merged[field_name] = str(field_value).lower()
                        else:
                            raise PlannerError(f"Water is one of {', '.join(WATER_CHOICES)}, or empty for the robot's own")
                    elif field_name == "min_coverage":
                        if field_value in (None, ""):
                            merged.pop(field_name, None)        # back to the default
                        else:
                            try:
                                if isinstance(field_value, bool) or (isinstance(field_value, float)
                                                                     and not field_value.is_integer()):
                                    raise ValueError
                                pct = int(field_value)
                            except (TypeError, ValueError):
                                raise PlannerError("Minimum coverage is a whole number of percent") from None
                            if not 1 <= pct <= 100:
                                raise PlannerError("Minimum coverage is between 1 and 100 percent")
                            merged[field_name] = pct
                    elif field_name == "preferred_tolerance_minutes":
                        merged[field_name] = max(0, min(360, int(field_value)))
                    else:
                        raise PlannerError(f"Unknown room setting '{field_name}'")
                rooms[room_key] = merged
            out[key] = rooms
    return out


RUN_END_GRACE = 180   # seconds an at-rest status must hold before a run counts as finished
RUN_MAX_AGE = 8 * 3600  # a run still open after this long is dropped


def run_verdict(run: dict, code: int | None, now: float, error: bool = False) -> str | None:
    """Whether a followed planner run is "finished", "stale" or still going (None).

    Docking (charging, emptying dust, washing the mop) also happens mid-run, and the robot
    resumes afterwards, so only an at-rest status (standby / charge done / sleep / drying the
    mop) that holds for RUN_END_GRACE seconds ends a run. Drying the mop (which can take hours)
    only begins once all cleaning is done, so it closes the run instead of keeping the planner
    busy until it finishes. Tracks that hold in run["rest_since"].

    A robot error (e.g. empty clean-water tank) ends the run for good: once the robot is back
    on its dock the run will not resume, so any docked status (charging, drying the mop, ...)
    then counts as at rest - otherwise the run would stay "busy" until RUN_MAX_AGE.
    """
    from .const import DOCKED_CODES, RUN_END_CODES
    if error:
        run["errored"] = True
    rest_codes = RUN_END_CODES | DOCKED_CODES if run.get("errored") else RUN_END_CODES
    if code in rest_codes and now - run["started"] > 120:
        run.setdefault("rest_since", now)
    else:
        run.pop("rest_since", None)
    if "rest_since" in run and now - run["rest_since"] >= RUN_END_GRACE:
        return "finished"
    if now - run["started"] > RUN_MAX_AGE:
        return "stale"
    return None
