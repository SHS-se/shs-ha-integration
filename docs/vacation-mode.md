# Vacation mode: the controls

Owner requirement, 5 December 2026: a low-power mode for an empty house, set
with a switch and a date range that are entities in Home Assistant, with the
planner making the schedule. The design, its decisions and what is still to be
built are in the website repository,
[vacation mode](https://github.com/SHS-se/smart-home-solutions/blob/dev/docs/energy-optimisation/vacation-mode.md).
This document covers the app's part that is built.

## Entities

On the home's SHS device:

| Entity | Meaning |
|---|---|
| `switch` **Vacation mode** | On: the vacation below is in force. Off ends it at once. It switches itself off when the end passes. |
| `datetime` **Vacation start** | When it starts. None, or a moment already past, means from now. |
| `datetime` **Vacation end** | When the house is to be back to normal. None means until switched off. |
| `binary_sensor` **Vacation active** | On only between start and end with the switch on, for the household's own automations. |

Switching on is refused, with the reason shown, when the end is already past or
is not after the start. The moments of an earlier vacation are kept while the
switch is off and can be set in any order before switching on.

## Where it is kept

`shs_core/vacation.py` holds `{revision, enabled, start, end, since, away}` in
the gateway's durable record `vacation`, beside the room heating overrides, so
it survives restarts and can be changed while the app is not connected. The
moments are stored in UTC.

`since` is when the switch was last turned on. `away` is the stretches the
vacation was in force, oldest first, the last dozen: from its start, or from
when it was switched on if that was later, until its end or the moment it was
switched off or moved into the future. A record saved before these two existed
is kept and begins remembering.

## What the app does with it

- The app reads the record with each `synchronize` and puts it in every planning
  snapshot as `vacation`. The website decides what it means; the app chooses no
  temperature and writes to no device because of it.
- A change that a plan depends on (switched on or off, or a moment changed while
  on) asks each backend for a new plan itself, as the Replan button does (owner
  decision, 5 December 2026). The app remembers, per backend, which vacation its
  newest snapshot carried, so a change made while the app was stopped is planned
  for when it starts, and it asks again until a snapshot carries the change.
- Nothing else changes: execution follows the accepted plan, and
  [control continuity](control-continuity.md) is as it was.
- The plan says what it does for a vacation in two notes, `vacation_mode` and
  `vacation_hot_water`. They are what the household asked for, so the app lists
  them as routine (`shs_core/planning_warnings.py`) and never raises "Planning
  needs attention" for them. A vacation that could not be read is still raised.

## A vacation that runs to its end asks for no plan

Owner decision, 6 December 2026, on asking why a vacation and the normal plan
were each sent: "Why doesn't the vacation plan just replace the normal plan,
and vice versa?" A plan already knows the vacation's end and plans the
quarters after it as normal, so `planned_for` (`shs_core/vacation.py`) counts
a plan made under a vacation that has since run to its end as planning for
"off". Switching on, switching off before the end, or moving either moment
still asks for a plan.

## A vacation change moves the air conditioners at once

Owner decision, 6 December 2026: every new plan keeps the previous plan's
commands for its first hour. A heater still switches on and off at the newest
plan's setpoint, but a planned air conditioner run heats at the unit's own
setting, so after switching vacation on the TV room aircon kept heating a 23 °C
room for an hour. The snapshot's vacation record now carries `changed`: true
when vacation mode was switched on, off early or moved since this backend's
last plan (`planned_for` in `shs_core/vacation.py`). The planner then releases
the air conditioners, and only them, from the held hour. Heaters, pool,
battery, car and hot water keep their hold.

## A day at home is forecast from days at home

Owner decision, 5 December 2026: "labelling the days away is a good idea so
that we can avoid undercasting after returning from vacation."

Home Assistant keeps quarter-resolution energy for about ten days
(`OPTIMISATION_PROFILE_DAYS`), and the base load, every device's profile and
the hot water's daily energy are learned from that window alone. After a longer
vacation every quarter in it is an empty house's, so a label by itself is not
enough: there would be no day at home left to learn from.
`shs_core/home_days.py` therefore does three things with the record's
stretches:

- **Labels.** A quarter at home is forecast from quarters at home only, and
  the age that weights them is counted in time at home: the day before leaving
  is a day old on the day of coming home.
- **Remembers.** When a vacation begins, the house's quarters at home from the
  window are kept in one record (`shs_energy.home_days.<entry>`), shared by
  every backend's household. It is written while the vacation's first quarters
  arrive and then left alone. Back at home, each new day replaces the oldest
  kept one, and after ten days at home the record is emptied.
- **Leaves the vacation as it was.** A quarter of the plan that is inside the
  vacation is forecast from the last ten days as they were, exactly as before.
  A plan that spans the end forecasts an empty house up to it and a household
  at home after it.

The hot water's daily energy and each device's learned figures are always the
day-at-home ones. The snapshot's `vacation.away` tells the website the same
stretches, so it reads its own demand evidence the same way.

A routine note, `home_days_forecast`, says how many days were left out and how
many are remembered. It never raises "Planning needs attention".

None of this can fail a plan. A record that does not say when the home was
empty (none yet reported, or one from an older gateway) labels nothing and
leaves anything remembered untouched. A store that cannot be read or written
leaves thinner evidence and a log line. A home that has never been on vacation
is read exactly as before.

## Not built

Holding the vacation floors when there is no current plan (decision 8 in the
design). The owner's answer on 5 December 2026 was that planning continues
through a vacation, which it does, so it is not being built (decision 14).
[Control continuity](control-continuity.md) is unchanged: an outage longer
than a plan holds the last setting sent.

## A note for tests and scripts

`datetime.py`, like `select.py`, is a Home Assistant platform module named after
a standard-library module. Tests and scripts append the package directory to the
import path and never insert it at the front; `test_module_boundaries.py` checks it.
