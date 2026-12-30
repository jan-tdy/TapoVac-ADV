"""Planner decisions — the pure rules behind the smart cleaning planner.

Ported from upstream epg-pers/tapo-rv30-ha v0.20.0 (test_planlogic.py) and
extended with this fork's additions: busy_state (away/occupancy semantics for
any entity), and validate_changes for the new settings (runs policy, away
entity, occupancy sources, notifications).
"""
from datetime import UTC, datetime

import pytest

from custom_components.tapo_rv30.planlogic import (
    DAY,
    PlannerError,
    RoomState,
    Snapshot,
    busy_state,
    decide,
    due_chip,
    in_window,
    merged_config,
    merged_notify,
    next_window_start,
    room_score,
    room_status,
    schedule_soon,
    sensors_in_use,
    simulate_windows,
    freshness_history,
    freshness_marks,
    compatible_group,
    room_min_coverage,
    validate_changes,
    window_key,
)

TUE_11 = datetime(2026, 10, 20, 11, 0, tzinfo=UTC)      # a Tuesday
SAT_11 = datetime(2026, 10, 24, 11, 0, tzinfo=UTC)


def cfg(**over):
    c = merged_config({"enabled": True, "preview": False})
    c.update(over)
    return c


def snap(now=TUE_11, **over):
    t = now.timestamp()
    base = dict(now=now, robot_docked=True, robot_busy=None, robot_error=False, battery=90, dnd=None,
                people_home=[], schedules=[], skip_today=False, ran_window=None,
                rooms=[RoomState("1:2", "Kitchen", t - 3 * DAY, 2), RoomState("1:4", "Hall", t - 2.2 * DAY, 2),
                       RoomState("1:5", "Lounge", t - 0.2 * DAY, 2), RoomState("1:3", "Bedroom", t - 4 * DAY, 7)])
    base.update(over)
    return Snapshot(**base)


def test_away_override_cleans_after_waiting():
    c = cfg(away_override_minutes=30)
    assert decide(snap(people_home=["Ed"], people_wait_minutes=29), c).waiting_for == "people"
    assert decide(snap(people_home=["Ed"], people_wait_minutes=30), c).action == "clean"
    assert decide(snap(people_home=["Ed"], people_wait_minutes=999), cfg()).waiting_for == "people"   # 0 = never
    assert validate_changes({"away_override_minutes": 9999}, c) == {"away_override_minutes": 1440}


def test_config_merge_keeps_defaults():
    c = merged_config({"windows": {"weekends": ["08:00", "12:00"]}, "min_battery": 30, "junk": 1})
    assert c["windows"] == {"weekdays": ["09:00", "17:00"], "weekends": ["08:00", "12:00"]}
    assert c["min_battery"] == 30 and "junk" not in c and c["enabled"] is False and c["preview"] is True


def test_fork_defaults_are_safe():
    c = merged_config({})
    assert c["runs_per_window"] == "once" and c["min_run_gap_minutes"] == 120
    assert c["away_source"] == "persons" and c["away_entity"] is None
    assert c["away_home_states"] == ["home", "on"]
    assert c["occupancy_sources"] == {"area_sensors": True, "area_people": True, "manual": True}
    assert c["notify"] == {"persistent": False, "input_texts": [], "text_entities": [], "notify_services": [],
                           "events": {"start": True, "blocked": False, "done": False, "error": False}}


def test_scores_and_statuses():
    now = TUE_11.timestamp()
    assert room_score(now - 3 * DAY, 2, now) == 1.5 and room_score(None, 2, now) == 99.0
    assert room_score(now, 0, now) is None
    assert room_status(now - 3 * DAY, 2, now) == "Overdue"
    assert room_status(now - 2.2 * DAY, 2, now) == "Due today"
    assert room_status(now - 0.2 * DAY, 2, now) == "Fresh"
    assert room_status(now - 4 * DAY, 7, now) == "In 3 days"
    assert room_status(now - 1.5 * DAY, 2, now) == "In 1 day"
    assert room_status(None, 0, now) == "Left out"
    assert due_chip("Kitchen", now - 3 * DAY, 2, now) == "Kitchen 1 day overdue"
    assert due_chip("Hall", now - 2.2 * DAY, 2, now) == "Hall due today"


def test_windows():
    c = cfg()
    assert in_window(TUE_11, c) and not in_window(TUE_11.replace(hour=8), c)
    assert not in_window(TUE_11.replace(hour=17), c)
    assert in_window(SAT_11, c) and not in_window(SAT_11.replace(hour=16, minute=30), c)
    assert next_window_start(TUE_11.replace(hour=7), c).hour == 9
    nxt = next_window_start(TUE_11.replace(hour=18), c)
    assert (nxt.day, nxt.hour) == (21, 9)
    nxt = next_window_start(datetime(2026, 10, 23, 18, 0, tzinfo=UTC), c)   # Friday evening
    assert (nxt.day, nxt.hour) == (24, 10)


def test_cleans_due_rooms_most_overdue_first():
    d = decide(snap(), cfg())
    assert d.action == "clean" and d.names == ["Kitchen", "Hall"] and d.rooms == ["1:2", "1:4"]
    assert d.status == "Cleaning Kitchen and Hall"
    assert d.chips == ["Kitchen 1 day overdue", "Hall due today"]


def test_preview_says_would():
    d = decide(snap(), cfg(preview=True))
    assert d.action == "clean" and d.status == "Would clean Kitchen and Hall"


def test_each_condition_holds_it_back():
    c = cfg()
    assert decide(snap(), merged_config({})).waiting_for == "off"
    assert decide(snap(skip_today=True), c).waiting_for == "skipped"
    assert decide(snap(now=TUE_11.replace(hour=7)), c).status == "Waiting for the cleaning window at 09:00"
    assert decide(snap(ran_window="2026-10-20"), c).waiting_for == "ran"
    assert decide(snap(robot_error=True), c).waiting_for == "error"
    assert decide(snap(robot_docked=False), c).waiting_for == "busy"
    assert decide(snap(robot_busy="cleaning"), c).waiting_for == "busy"
    dnd = {"do_not_disturb": True, "s_min": 10 * 60, "e_min": 12 * 60}
    assert decide(snap(dnd=dnd), c).status == "Do Not Disturb until 12:00"
    assert decide(snap(battery=20), c).status == "Battery at 20%, waiting for 40%"
    assert decide(snap(people_home=["Ed"]), c).status == "Waiting: Ed is home"
    assert decide(snap(people_home=["Ed", "Kaj"]), c).status == "Waiting: Ed and Kaj are home"
    assert decide(snap(people_home=["Ed"]), cfg(require_away=False)).action == "clean"
    sched = [{"enabled": True, "time": "11:30", "days": ["Tue"]}]
    assert decide(snap(schedules=sched), c).status == "A schedule on the robot runs at 11:30"
    assert decide(snap(schedules=sched), cfg(avoid_schedules=False)).action == "clean"


def test_rooms_in_use_are_left_out_or_hold_the_run():
    t = TUE_11.timestamp()
    rooms = [RoomState("1:2", "Kitchen", t - 3 * DAY, 2, ["Kitchen motion"]), RoomState("1:4", "Hall", t - 2.2 * DAY, 2)]
    d = decide(snap(rooms=rooms), cfg())
    assert d.action == "clean" and d.names == ["Hall"]
    rooms[1].in_use_by = ["Hall presence"]
    d = decide(snap(rooms=rooms), cfg())
    assert d.waiting_for == "in_use" and "Kitchen (Kitchen motion)" in d.status
    assert decide(snap(rooms=rooms), cfg(skip_in_use=False)).action == "clean"


def test_nothing_due_and_room_skipped_today():
    t = TUE_11.timestamp()
    assert decide(snap(rooms=[RoomState("1:5", "Lounge", t - 0.2 * DAY, 2)]), cfg()).waiting_for == "nothing_due"
    rooms = [RoomState("1:2", "Kitchen", t - 3 * DAY, 2, skipped_today=True), RoomState("1:4", "Hall", t - 2.2 * DAY, 2)]
    assert decide(snap(rooms=rooms), cfg()).names == ["Hall"]
    assert decide(snap(rooms=[RoomState("1:2", "Kitchen", t - 9 * DAY, 0)]), cfg()).waiting_for == "nothing_due"


def test_schedule_soon_ignores_disabled_blocked_and_other_days():
    s = [{"enabled": False, "time": "11:20", "days": ["Tue"]}, {"enabled": True, "time": "11:20", "days": ["Wed"]},
         {"enabled": True, "time": "11:20", "days": ["Tue"], "blocked_by_dnd": True}, {"enabled": True, "time": "13:00", "days": ["Tue"]}]
    assert schedule_soon(TUE_11, s) is None
    assert schedule_soon(TUE_11, [{"enabled": True, "time": "11:59", "days": ["Tue"]}])


def test_sensors_in_use():
    now = TUE_11.timestamp()
    readings = [("Kitchen motion", True, now - 30), ("Hall motion", False, now - 5 * 60), ("Lounge motion", False, now - 20 * 60),
                ("Old", False, None)]
    assert sensors_in_use(readings, now, 10) == ["Kitchen motion", "Hall motion"]


# ---- this fork's additions ------------------------------------------------------------


def test_busy_state_any_entity():
    # a person or tracker is busy unless it is home
    assert busy_state("person.ed", "work", ["home", "on"]) is True
    assert busy_state("person.ed", "home", ["home", "on"]) is False
    assert busy_state("device_tracker.phone", "not_home", ["home"]) is True
    assert busy_state("device_tracker.phone", "home", ["home"]) is False
    assert busy_state("person.ed", "unavailable", ["home"]) is False   # unknown is not busy
    # anything else is busy when its state is one of the home_states
    assert busy_state("input_boolean.someone_home", "on", ["home", "on"]) is True
    assert busy_state("input_boolean.someone_home", "off", ["home", "on"]) is False
    assert busy_state("binary_sensor.door", "on", ["on"]) is True
    assert busy_state("binary_sensor.door", "off", ["on"]) is False


def test_validate_fork_new_keys():
    cur = merged_config({})
    out = validate_changes({
        "runs_per_window": "repeat", "min_run_gap_minutes": 45,
        "away_source": "entity", "away_entity": "input_boolean.someone_home",
        "away_home_states": ["Home", "on", "on"],
        "occupancy_sources": {"area_people": False},
        "notify": {"persistent": True, "input_texts": ["input_text.planner_log"],
                   "notify_services": ["notify.mobile_app_phone", "notify.mobile_app_phone", "notify.mobile_app_phone2"],
                   "events": {"blocked": True}},
    }, cur)
    assert out["runs_per_window"] == "repeat" and out["min_run_gap_minutes"] == 45
    assert out["away_source"] == "entity" and out["away_entity"] == "input_boolean.someone_home"
    assert out["away_home_states"] == ["home", "on"]        # normalised, sorted, deduped
    assert out["occupancy_sources"] == {"area_sensors": True, "area_people": False, "manual": True}
    note = out["notify"]
    assert note["persistent"] is True and note["input_texts"] == ["input_text.planner_log"]
    # two phones, deduplicated; blocked turned on without disturbing the start default
    assert note["notify_services"] == ["notify.mobile_app_phone", "notify.mobile_app_phone2"]
    assert note["events"] == {"start": True, "blocked": True, "done": False, "error": False}


def test_notify_migrates_pre_v7_9_config():
    # a single notify_service/input_text target and "when": "start_and_blocked", as stored
    # by any planner from before v7.9.0, still works and lands in the new shape.
    c = merged_config({"notify": {"persistent": True, "notify_service": "notify.mobile_app_phone",
                                  "input_text": "input_text.planner_log", "when": "start_and_blocked"}})
    note = merged_notify(c)
    assert note["persistent"] is True
    assert note["notify_services"] == ["notify.mobile_app_phone"]
    assert note["input_texts"] == ["input_text.planner_log"]
    assert note["events"] == {"start": True, "blocked": True, "done": False, "error": False}
    assert "notify_service" not in note and "when" not in note


def test_validate_pre_clean_lead_minutes():
    cur = merged_config({})
    assert cur["pre_clean_lead_minutes"] == 0
    assert validate_changes({"pre_clean_lead_minutes": 15}, cur)["pre_clean_lead_minutes"] == 15
    assert validate_changes({"pre_clean_lead_minutes": -5}, cur)["pre_clean_lead_minutes"] == 0
    assert validate_changes({"pre_clean_lead_minutes": 999}, cur)["pre_clean_lead_minutes"] == 180


def test_validate_fork_bad_values_refused():
    cur = merged_config({})
    for bad in ({"runs_per_window": "sometimes"}, {"away_source": "magic"}, {"away_entity": "no_dots"},
                {"away_home_states": []}, {"occupancy_sources": {"telepathy": True}},
                {"notify": {"events": {"maybe": True}}}, {"notify": {"nope": 1}},
                {"notify": {"notify_services": ["input_text.oops"]}}):
        with pytest.raises(PlannerError):
            validate_changes(bad, cur)


def test_validate_changes():
    cur = merged_config({})
    out = validate_changes({"enabled": 1, "min_battery": 150, "windows": {"weekdays": ["08:30", "16:00"]},
                            "rooms": {"1:2": {"target_days": 3, "add_sensors": ["binary_sensor.k", "light.x"]}},
                            "people": ["person.ed", "sensor.nope"]}, cur)
    assert out["enabled"] is True and out["min_battery"] == 100
    assert out["windows"] == {"weekdays": ["08:30", "16:00"], "weekends": ["10:00", "16:00"]}
    # the fork allows any entity as a manual occupancy source (a light "on" counts too),
    # unlike upstream which only accepted binary_sensor.*
    assert out["rooms"] == {"1:2": {"target_days": 3, "add_sensors": ["binary_sensor.k", "light.x"]}}
    assert out["people"] == ["person.ed"] and validate_changes({"people": None}, cur) == {"people": None}
    for bad in ({"nope": 1}, {"windows": {"weekdays": ["17:00", "09:00"]}}, {"windows": {"weekdays": ["9", "10:00"]}},
                {"rooms": {"1:2": {"target_days": 6}}}, {"rooms": {"1:2": {"colour": "red"}}}, {"on_return": "panic"}):
        with pytest.raises(PlannerError):
            validate_changes(bad, cur)


def test_freshness_history_climbs_and_resets_at_each_clean():
    now = TUE_11.timestamp()
    cleaned = now - 1.5 * DAY                       # cleaned a day and a half ago, target 2 days
    pts = freshness_history([cleaned], 2, now)
    assert pts[0][0] == pytest.approx(now - 4 * DAY) and pts[-1] == [now, pytest.approx(0.75)]
    # Before the first clean nothing is known; at the clean itself the line is back at 0.
    assert all(s is None for t, s in pts if t < cleaned)
    assert [s for t, s in pts if t == cleaned] == [0]
    # Hourly samples between cleans are one hour of ageing apart.
    after = [s for t, s in pts if cleaned < t < now]
    assert after == sorted(after) and after[0] == pytest.approx(1 / 24 / 2, abs=1e-3)


def test_freshness_marks_show_cleans_and_when_a_room_fell_due():
    now = TUE_11.timestamp()
    # Cleaned 3.5 days ago with a 2-day target: due 1.5 days ago, before the next clean.
    first, second = now - 3.5 * DAY, now - 0.5 * DAY
    marks = freshness_marks([first, second], 2, now)
    assert marks["clean"] == [first, second]
    assert marks["due"] == [pytest.approx(now - 1.5 * DAY)]
    # Cleaned again on the day it would fall due: no due mark for the first clean.
    assert freshness_marks([now - 3 * DAY, now - DAY], 2, now)["due"] == []
    # Due only in the future: no due mark yet; a room left out has no marks at all.
    assert freshness_marks([now - DAY], 2, now)["due"] == []
    assert freshness_marks([now - DAY], 0, now) == {"clean": [], "due": []}


def test_freshness_history_empty_when_room_left_out_and_unknown_without_cleans():
    now = TUE_11.timestamp()
    assert freshness_history([now - DAY], 0, now) == []
    pts = freshness_history([], 2, now)
    assert pts and all(s is None for _, s in pts)


KITCHEN_DUE = [RoomState("1:2", "Kitchen", TUE_11.timestamp() - 3 * DAY, 2)]
EVENING = {"weekdays": ["09:00", "21:00"], "weekends": ["10:00", "16:00"]}


def test_preferred_time_holds_a_due_room_until_its_band_opens():
    # Kitchen prefers 19:00 +/- 90 min in a 09:00-21:00 window: it waits until 17:30.
    c = cfg(windows=EVENING, rooms={"1:2": {"preferred_time": "19:00", "preferred_tolerance_minutes": 90}})
    early = decide(snap(now=TUE_11, rooms=KITCHEN_DUE), c)
    assert early.action == "wait" and early.waiting_for == "preferred"
    assert "17:30" in early.status
    late = decide(snap(now=TUE_11.replace(hour=18), rooms=KITCHEN_DUE), c)
    assert late.action == "clean" and late.names == ["Kitchen"]
    # Someone came or went (presence): the preferred time does not hold the run back.
    away = decide(snap(now=TUE_11, rooms=KITCHEN_DUE, presence_triggered=True), c)
    assert away.action == "clean" and away.names == ["Kitchen"]


def test_preferred_time_is_ignored_when_its_band_falls_after_the_window():
    # Default weekday window closes at 17:00, before Kitchen's 17:30 band: clean as usual.
    c = cfg(rooms={"1:2": {"preferred_time": "19:00"}})
    assert decide(snap(now=TUE_11, rooms=KITCHEN_DUE), c).action == "clean"


def test_simulate_windows_places_a_preferred_room_at_its_band():
    c = cfg(windows=EVENING, rooms={"1:2": {"preferred_time": "19:00"}})
    timeline = simulate_windows(snap(now=TUE_11, rooms=KITCHEN_DUE), c, count=1)
    assert timeline[0]["due"] == [{"name": "Kitchen", "at": datetime(2026, 10, 20, 17, 30, tzinfo=UTC).isoformat()}]


def test_validate_preferred_time_and_tolerance():
    cur = merged_config({})
    out = validate_changes({"rooms": {"1:2": {"preferred_time": "18:45", "preferred_tolerance_minutes": 999}}}, cur)
    assert out["rooms"]["1:2"] == {"preferred_time": "18:45", "preferred_tolerance_minutes": 360}
    assert validate_changes({"rooms": {"1:2": {"preferred_time": ""}}}, cur)["rooms"]["1:2"]["preferred_time"] is None
    with pytest.raises(PlannerError):
        validate_changes({"rooms": {"1:2": {"preferred_time": "25:00"}}}, cur)


TWO_WINDOWS = {"weekdays": [["09:00", "12:00"], ["18:00", "20:00"]], "weekends": ["10:00", "16:00"]}


def test_two_windows_a_day_and_each_runs_once():
    c = cfg(windows=TWO_WINDOWS)
    assert in_window(TUE_11, c) and not in_window(TUE_11.replace(hour=15), c)
    assert in_window(TUE_11.replace(hour=19), c)
    assert next_window_start(TUE_11.replace(hour=13), c).hour == 18
    # A run in the morning window does not block the evening one, but blocks its own window.
    assert decide(snap(now=TUE_11.replace(hour=19), rooms=KITCHEN_DUE, ran_window=window_key(TUE_11, 0)), c).action == "clean"
    assert decide(snap(now=TUE_11.replace(hour=19), rooms=KITCHEN_DUE, ran_window=window_key(TUE_11, 1)), c).waiting_for == "ran"


def test_simulate_windows_lists_both_windows_of_a_day():
    timeline = simulate_windows(snap(now=TUE_11, rooms=KITCHEN_DUE), cfg(windows=TWO_WINDOWS), count=2)
    assert [w["opens"] for w in timeline] == [datetime(2026, 10, 20, 9, 0, tzinfo=UTC).isoformat(),
                                              datetime(2026, 10, 20, 18, 0, tzinfo=UTC).isoformat()]


def test_validate_one_or_two_windows_per_day():
    cur = merged_config({})
    out = validate_changes({"windows": {"weekdays": [["18:00", "20:00"], ["09:00", "12:00"]]}}, cur)
    assert out["windows"]["weekdays"] == [["09:00", "12:00"], ["18:00", "20:00"]]
    assert validate_changes({"windows": {"weekdays": ["09:00", "17:00"]}}, cur)["windows"]["weekdays"] == ["09:00", "17:00"]
    for bad in ([["09:00", "12:00"], ["11:00", "13:00"]], [["09:00", "10:00"], ["11:00", "12:00"], ["13:00", "14:00"]], []):
        with pytest.raises(PlannerError):
            validate_changes({"windows": {"weekdays": bad}}, cur)


def test_simulate_windows_off_when_disabled():
    assert simulate_windows(snap(), cfg(enabled=False)) == []


def test_simulate_windows_projects_forward_and_resets_cleaned_rooms():
    # Tuesday evening: today's window (09:00-17:00) is already closed.
    now = datetime(2026, 10, 20, 20, 0, tzinfo=UTC)
    timeline = simulate_windows(snap(now=now), cfg(), count=3)
    assert len(timeline) == 3
    # First projected window is tomorrow (Wed) 09:00: Kitchen and Hall are still overdue,
    # most overdue first; neither Lounge nor Bedroom have reached their target yet.
    assert timeline[0]["today"] is False
    assert timeline[0]["names"] == ["Kitchen", "Hall"]
    # Once "cleaned" in the first window, they do not show up as due again right away; Lounge
    # falls due Thursday 15:12, inside Thursday's window.
    assert timeline[1]["names"] == ["Lounge"]
    assert timeline[1]["due"] == [{"name": "Lounge", "at": datetime(2026, 10, 22, 15, 12, tzinfo=UTC).isoformat()}]


def test_simulate_windows_keeps_todays_window_while_it_is_open():
    # Tuesday 11:00 - today's window (09:00-17:00) has opened but not closed: it stays first in
    # the timeline (as "today"), and the list then moves on to tomorrow.
    now = TUE_11
    timeline = simulate_windows(snap(now=now), cfg(), count=2)
    assert timeline[0]["today"] is True
    assert timeline[0]["opens"] == datetime(2026, 10, 20, 9, 0, tzinfo=UTC).isoformat()
    assert timeline[0]["names"] == ["Kitchen", "Hall"]
    assert timeline[1]["today"] is False
    assert timeline[1]["opens"] == datetime(2026, 10, 21, 9, 0, tzinfo=UTC).isoformat()
    assert timeline[1]["names"] == []


def test_simulate_windows_drops_todays_window_once_it_has_closed():
    now = datetime(2026, 10, 20, 17, 0, tzinfo=UTC)     # exactly at the close: the window is over
    timeline = simulate_windows(snap(now=now), cfg(), count=1)
    assert timeline[0]["today"] is False
    assert timeline[0]["opens"] == datetime(2026, 10, 21, 9, 0, tzinfo=UTC).isoformat()


def test_simulate_windows_scores_an_open_window_at_the_current_time():
    # Kitchen (1-day target) was cleaned Mon 10:30, so it falls due Tue 10:30: not yet at the
    # 09:00 opening, but due by 11:00 while the window is open, so it belongs in today's row.
    last = datetime(2026, 10, 19, 10, 30, tzinfo=UTC).timestamp()
    rooms = [RoomState("1:2", "Kitchen", last, 1)]
    timeline = simulate_windows(snap(now=TUE_11, rooms=rooms), cfg(), count=1)
    assert timeline[0]["today"] is True
    assert timeline[0]["names"] == ["Kitchen"]


def test_simulate_windows_lists_a_room_that_falls_due_later_in_todays_open_window():
    # Kitchen (1-day target) was cleaned Mon 15:00, so it falls due Tue 15:00 - after the
    # window has opened at 09:00 and now (11:00), but before it closes at 17:00: a run is due
    # today, at 15:00, and the timeline must say so.
    last = datetime(2026, 10, 19, 15, 0, tzinfo=UTC).timestamp()
    rooms = [RoomState("1:2", "Kitchen", last, 1)]
    timeline = simulate_windows(snap(now=TUE_11, rooms=rooms), cfg(), count=1)
    assert timeline[0]["today"] is True
    assert timeline[0]["names"] == ["Kitchen"]
    assert timeline[0]["due"] == [{"name": "Kitchen", "at": datetime(2026, 10, 20, 15, 0, tzinfo=UTC).isoformat()}]


def test_simulate_windows_leaves_out_todays_window_once_skipped():
    timeline = simulate_windows(snap(now=TUE_11, skip_today=True), cfg(), count=2)
    assert [w["today"] for w in timeline] == [False, False]
    assert timeline[0]["opens"] == datetime(2026, 10, 21, 9, 0, tzinfo=UTC).isoformat()


def test_simulate_windows_leaves_out_todays_window_once_it_has_run():
    timeline = simulate_windows(snap(now=TUE_11, ran_window=window_key(TUE_11)), cfg(), count=1)
    assert timeline[0]["today"] is False


def test_simulate_windows_eventually_surfaces_a_room_with_a_longer_target():
    # Bedroom's target is 7 days and it was last cleaned 4 days before `now`; walking far
    # enough forward it must eventually become due on its own, once Kitchen/Hall have
    # already been projected as cleaned.
    now = datetime(2026, 10, 20, 20, 0, tzinfo=UTC)
    timeline = simulate_windows(snap(now=now), cfg(), count=10)
    assert any("Bedroom" in w["names"] for w in timeline)


def test_room_levels_group_compatible_rooms_into_one_run():
    # Kitchen (most overdue) and Hall are due; they want different suction, so Kitchen goes first.
    c = cfg(rooms={"1:2": {"suction": "turbo"}, "1:4": {"suction": "quiet"}})
    d = decide(snap(), c)
    assert d.action == "clean" and d.rooms == ["1:2"]
    assert "Hall" in d.status and "other suction/water" in d.status
    assert len(d.chips) == 1 and d.chips[0].startswith("Kitchen")      # no reason for the deferred Hall
    same = cfg(rooms={"1:2": {"suction": "turbo"}, "1:4": {"suction": "turbo"}})
    assert decide(snap(), same).rooms == ["1:2", "1:4"]


def test_water_preference_ignored_without_a_mop():
    rooms = {"1:2": {"water": "high"}, "1:4": {"water": "low"}}
    assert compatible_group(["1:2", "1:4"], cfg(rooms=rooms), False) == (["1:2", "1:4"], {})
    group, levels = compatible_group(["1:2", "1:4"], cfg(rooms=rooms), True)
    assert group == ["1:2"] and levels == {"water": "high"}


def test_unset_levels_are_not_mixed_with_set_ones():
    c = cfg(rooms={"1:2": {"suction": "max"}, "1:4": {}, "1:3": {"suction": "max"}})
    assert compatible_group(["1:2", "1:4", "1:3"], c, True) == (["1:2", "1:3"], {"suction": "max"})
    assert compatible_group(["1:4", "1:2"], c, True) == (["1:4"], {})


def test_timeline_keeps_deferred_rooms_due_for_later_windows():
    c = cfg(rooms={"1:2": {"suction": "turbo"}, "1:4": {"suction": "quiet"}})
    tl = simulate_windows(snap(), c, count=3)
    assert tl[0]["names"] == ["Kitchen"] and tl[1]["names"] == ["Hall"]


def test_validate_suction_and_water():
    cur = merged_config({})
    out = validate_changes({"rooms": {"1:2": {"suction": "Turbo", "water": "LOW"}}}, cur)
    assert out["rooms"]["1:2"] == {"suction": "turbo", "water": "low"}
    assert validate_changes({"rooms": {"1:2": {"suction": ""}}}, cur)["rooms"]["1:2"]["suction"] is None
    for bad in ({"suction": "loud"}, {"water": "lots"}):
        with pytest.raises(PlannerError):
            validate_changes({"rooms": {"1:2": bad}}, cur)


def test_room_min_coverage_setting():
    cfg = merged_config(None)
    assert room_min_coverage(cfg, "1:2") == 75
    out = validate_changes({"rooms": {"1:2": {"min_coverage": "60"}}}, cfg)
    cfg = merged_config({**cfg, **out})
    assert room_min_coverage(cfg, "1:2") == 60 and room_min_coverage(cfg, "1:3") == 75
    for bad in (0, 101, "abc", True, 75.9):
        with pytest.raises(PlannerError):
            validate_changes({"rooms": {"1:2": {"min_coverage": bad}}}, cfg)
    # empty resets to the default
    cfg = merged_config({**cfg, **validate_changes({"rooms": {"1:2": {"min_coverage": None}}}, cfg)})
    assert room_min_coverage(cfg, "1:2") == 75
