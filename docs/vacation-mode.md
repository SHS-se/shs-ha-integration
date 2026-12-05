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

`shs_core/vacation.py` holds `{revision, enabled, start, end}` in the gateway's
durable record `vacation`, beside the room heating overrides, so it survives
restarts and can be changed while the app is not connected. The moments are
stored in UTC.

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

## Not built yet

Holding the vacation floors when there is no current plan (owner decision 8 in
the design). It changes control continuity and is to be written into that
document, with its tests, in the change that builds it.

## A note for tests and scripts

`datetime.py`, like `select.py`, is a Home Assistant platform module named after
a standard-library module. Tests and scripts append the package directory to the
import path and never insert it at the front; `test_module_boundaries.py` checks it.
