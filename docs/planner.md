# Smart cleaning planner

The planner starts room cleans on its own when rooms come due, inside
cleaning windows you define - independent of (and in addition to) the
robot's own schedule store described in
[Protocol notes - schedules](protocol/schedules.md). It is ported from
upstream's v0.20.0 planner and rebuilt to be fully configurable.

Settings live on the **Planner** tab of the [Vacuum sidebar
page](dashboard.md#the-vacuum-sidebar-page), saved per robot, not as
separate Home Assistant entities (aside from the on/off switch and the
status and "starting soon" entities below) - this keeps the settings in
one place rather than spread across dozens of helper entities.

## Safe by default

- The planner is **off** until you turn on its [switch
  entity](entities.md#switch).
- Even when on, it starts in **preview** mode (the default): it only logs
  what it would have cleaned, via the Planner Status sensor and the
  decision log, without actually starting a clean. Flip it to live mode on
  the Planner tab once you're happy with what it would do.

## Cleaning windows

Each day kind - weekdays and weekends - has a **first cleaning window** and an
optional **second window**, for example `07:00-09:00` and `18:00-20:00`. The
two windows of a day must not overlap. Each window runs its own run policy
below, so a run in the morning does not stop the evening window from running.

## Run policy

Choose, per cleaning window:

- **Once per window** - a single run, even if more rooms become due
  during the window.
- **Repeat** - keep running while rooms remain due, with a configurable
  minimum gap between runs so it doesn't restart immediately after
  finishing.

## Away condition

The planner can require nobody home before it starts a run:

- Watch specific **person** entities (as upstream does), or
- Watch **any entity** - an `input_boolean`, a device tracker, a group -
  with your own list of "home" states.

If the house never empties, set **Clean anyway after waiting** (15 minutes
to 4 hours; default *never*). Once a run is otherwise ready (inside the
window, robot docked and charged, a room due) and someone has been home that
long, the planner starts anyway. The wait is counted from the moment the run
first became ready, and a run started this way is not sent back to the dock
when someone is home.

## Warn before starting

By default the robot starts the moment a run is ready. Set **Warn before
starting** (off, or 5 minutes to 2 hours) on the Planner tab to have it
wait that long first: the `binary_sensor` **Cleaning Starting Soon** turns
on and names the rooms about to be cleaned (via its `rooms` and
`starts_in_minutes` attributes), and only once the wait is over does the
planner actually start the robot - giving you time to react (close a
door, pick things up off the floor) before it moves. If the due set stops
being ready while waiting (someone comes home, the window closes), the
wait is cancelled and the sensor turns back off without starting anything.

## Room occupancy, without motion sensors

Rooms map to Home Assistant areas, and the planner treats a room as
occupied when any of the following is true:

- A motion, occupancy or presence sensor assigned to the room's area is
  on.
- A **person** entity's state equals the area's own name (so you don't
  need a dedicated presence sensor in every room a person might be in).
- Any entity you've added for that room reports one of its configured
  "busy" states.

Per-room **ignore occupancy** is available for rooms where occupancy
should never block a clean.

## Notifications

Optional, and off by default. Any combination of targets, each with **any
number of destinations** - add two (or more) `notify` services to reach two
phones, several `input_text` helpers, several `text` entities:

- A persistent notification.
- Writing a summary into any number of your own `input_text` helpers.
- Writing a summary into any number of `text` entities.
- Calling any number of `notify` services.

Which events actually notify is its own switch per event:

- **A run starts** (on by default).
- **A due set keeps waiting** - at most every 30 minutes, e.g. because
  someone is home.
- **A run finishes** - the robot has sat in standby, charged or sleeping for 3 minutes after a planner-started clean. Docking in the middle of a run (recharging, emptying the bin, washing the mop) does not end it, and the planner treats the robot as busy until it does.
- **A run fails to start** - the robot refused the start or could not be
  reached.

Planners configured before v7.9.0 (a single target per kind, and "notify
when" a run starts, or starts or keeps waiting) keep working unchanged -
they are read as the matching new-style settings.

## Rooms and what is coming up

The **Rooms** card shows each room's freshness over the last 4 days, in percent
of its target, with the exact current percentage beside the room name. The
graph has a percent axis (0, 50, 100 %) and a time axis. The line drops to 0
at every clean and rises towards 100 % (due, dashed line). A green dot marks
each clean; a red dot marks the moment the room fell due; a blue dot marks
now.

The **Upcoming** timeline projects the next several cleaning windows,
starting with today's while it has not closed yet. Each window lists the
rooms that fall due during it, with the time each one falls due (for example
`Kitchen 15:25`); rooms due before the window opens are listed without a time.
Today's window is left out once it has been skipped or has already run.

A room counts as cleaned only when a run covered at least 75 % of it, measured
from the robot's own path. The 75 % is a default: each room has a **Needs**
selector on the Rooms card to lower (or raise) it, which helps for rooms whose
map includes areas the robot cannot reach, such as a shower or the space under a
bed. The card also shows how much of the room the latest run covered, including
runs that fell short and so did not reset its freshness. A changed minimum
applies to runs recorded from then on. A run that failed or was stopped partway therefore
resets just the rooms it finished: with 2 of 5 rooms done, those 2 are
credited and the other 3 stay due.

The freshness history comes from a per-room log of clean times, kept for 8
days in the integration's storage. Cleans recorded before the log existed are
filled in from the runs the robot still lists, a few at a time, so the graph
may take a few polls to fill in after an upgrade.

## Preferred time per room

Each room can have a **preferred time**, for example `19:00`, with a tolerance
of 90 minutes by default (30 to 240 minutes in the Rooms card). The planner
then cleans the room as soon as the time is within that tolerance of the
preferred time: from `17:30` to `20:30` in the example. Until then a due room
waits, while other due rooms are cleaned as usual.

The preference is only a preference. It is skipped when:

- the room's window or the tolerance band does not fall inside today's
  cleaning window, so a run is not possible at that time;
- someone came or went, so the run is started by presence;
- you press **Clean due rooms now**.

Leave the time empty to clean the room whenever it is due, as before.

## Suction and mop water per room

Each room can have a preferred **suction** (Quiet, Standard, Turbo, Max,
Ultra) and a preferred **mop water** level (Off, Low, Medium, High) in its
row on the Rooms card. The water level is only used and only editable while
a mop is attached; without a mop it is ignored. A level left on *robot's own*
is not changed, so the robot keeps whatever it is set to.

The robot takes one suction and one water level for a whole run and does not
store per-room levels, so the planner starts the rooms that agree: the most
overdue room sets the levels, and any other due room joins it only if its
preferences are exactly the same (a room on *robot's own* is not mixed with a
room that sets that level). The rooms left out stay due and are cleaned in the
next run (the next evaluation with **Repeat** runs, otherwise the next window).
**Clean due rooms now** follows the same rule.

## Status and logging

- **Planner Status** sensor reports what the planner is doing right now.
- **Cleaning Starting Soon** binary sensor is on while a due run waits out
  the **Warn before starting** lead time (see above); off the rest of the
  time, including when the lead time is off.
- The last 40 decision-log steps are shown on the Planner tab, which is
  the quickest way to understand why a run did or didn't happen.
- The pure decision logic (which rooms are due, whether the away
  condition is met, run-policy bookkeeping) is covered by
  `tests/test_planlogic.py` in the repository, independent of any real
  device.

## Known limitation

The "finish the current room, then dock when someone comes home"
behavior is implemented but **untested on real hardware** as of this
writing - treat it as beta and watch the decision log the first few times
it triggers.
