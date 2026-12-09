# Dashboard & sidebar panel

## The Vacuum sidebar page

TapoVac-ADV registers a custom sidebar page called **Vacuum**, enabled by
default (toggle it off in [Configuration](configuration.md#options)). It
is a full control surface for the robot, organized as tabs:

- **Home** - the default landing tab: a **Needs attention** list (low
  consumables, overdue rooms, rooms not linked to a Home Assistant area, a
  schedule that falls inside Do Not Disturb, or a reported robot problem),
  each entry tapping straight to the tab that explains it, and a
  **Catch-up** card - a from-to log of the last 5 actual cleaning runs,
  each with the room(s) it covered when that was clear from the robot's
  own measured coverage (not shown otherwise, e.g. a whole-house clean),
  and a shortcut to the full History tab. Tapping a run opens a detail
  dialog with its map (if it can still be read), rooms, area, duration
  and any error. A **Relative catch-up times** toggle in Settings shows
  each run as "2 h ago" instead of the weekday and time - a per-browser
  preference, not synced between devices.
- **Vacuum** - the live map with tappable rooms, quick cleaning controls and
  saved presets. **Clean selected** asks for confirmation (listing the
  chosen rooms) before the robot starts. While no map image is available yet (e.g. just off the
  dock, not yet localised), a hand-drawn "locating" animation stands in
  for it - turn it off with the [Locating Animation
  switch](entities.md#switch) to leave that area empty instead.
- **Schedules** - the robot's own schedule store (the same one
  [`add_schedule`/`set_schedule`](services.md#schedules) manage).
- **Planner** - settings and status for the [smart cleaning
  planner](planner.md), plus its last 40 decision-log steps.
- **Auto-empty** - a Home Assistant schedule with a 1–30 day frequency and
  run time, plus an **Empty now** action. When enabled, it disables the
  vacuum's firmware auto-empty switch and runs the same Empty Bin command
  when the vacuum is docked. You can turn the schedule on right away -
  it no longer requires a successful **Empty now** first; if your model
  doesn't actually support the command, the run will fail and the error
  shows up as "Last empty" fails to update. **Empty now** is disabled
  while the vacuum is cleaning or paused - dock it (or wait for the run
  to finish) first. If a scheduled run fails it is retried after 15
  minutes; turn **Retry after an error** off to skip it and wait for the
  next scheduled run instead.
- **History** - past cleans, including a **View** action that opens a
  clean-history map directly in the sidebar page instead of only
  downloading it.
- **Room freshness** - how long since each room was last cleaned.
- **Remote drive** - manual driving controls, backed by the
  [`remote_drive`](services.md#remote_drive) service, plus a live map
  (or the same locating animation, until one is available) below the
  controls so you can see where the robot actually is while driving it.
  **Suction** and **mop water** selects sit under the driving buttons so
  you can pick how strong the robot cleans while you steer it around,
  without switching to the Settings tab.
- **Maintenance** - consumable wear and reset buttons.
- **Maps** - switch which saved map is active (multi-floor homes, like
  changing floor in the app), rename, copy, lock/unlock or delete a saved
  map (see [Services → Maps](services.md#maps)), and the map editor for
  no-go zones, virtual walls and furniture.
- **Backups** - local and TP-Link cloud map backups, with restore (see
  [Services → Backups](services.md#backups)).
- **Settings** - every settings entity the robot answers (switches,
  selects, numbers, times) in one place.

A robot switcher at the top of the page lets you flip between multiple
vacuums without leaving the page.

A left-hand panel stays visible next to every tab: quick Clean/Pause/Dock
controls, a **Live status** card (Battery, Mop, Current room, Cleaning
progress, Area cleaned, Cleaning time - each opens the entity's more-info
dialog), and a **Cleaning levels** card with **Suction** and **Mop water**
selects, so you can change how hard the robot vacuums or mops without
switching tabs. The Mop water select only shows up while a mop is
attached.

## Stock-card Lovelace dashboard

If you'd rather not use the sidebar page - or want a starting point for
your own - [`jarvis_dashboard.yaml`](https://github.com/jan-tdy/TapoVac-ADV/blob/main/jarvis_dashboard.yaml)
at the repository root is a Lovelace view built entirely from stock Home
Assistant tile cards (the `sections` view type). No third-party card
library is required for the controls themselves; only
[card-mod](https://github.com/thomasloven/lovelace-card-mod) is needed,
and only to rotate the map camera image to match
[Map Rotation](configuration.md#options).

To use it: open the file, copy its contents into a new dashboard view in
raw YAML mode, and replace the entity IDs with your own vacuum's.

## Rendering the schedule list

The `Schedules` sensor's state is just a count; the actual entries live in
its `schedules` attribute. See
[Protocol notes - schedules → Viewing schedules in a dashboard](protocol/schedules.md#viewing-schedules-in-a-dashboard)
for a Markdown card that renders it as a table, including two YAML/Jinja
gotchas that silently break the table if you copy the snippet
incorrectly.
