# Control continuity

**Normative. Updated by the user on 11 November 2026 for every device,
including the battery.** This document takes precedence where older documents
describe a different mode transition.

**Do not change either half of this rule without an explicit user requirement.**
It has been broken twice by unrelated work; read [History](#history) first.

## Rule

- Restarts are normal. An HA restart, an integration update, reload or unload, and
  an entity that becomes unavailable, stops reporting or comes back, MUST NOT make
  SHS change any device's state. Each device keeps operating at the last setting
  SHS sent.
- SHS MUST NOT toggle a switch or hand a device back to its own settings because
  of a restart or an unavailable entity.
- Switching the execution-mode select from Controlling to Verification ends
  SHS ownership at the device's current settings. Cancel queued and prepared
  commands and any pending restoration. Keep tracking effects of commands
  already sent to Home Assistant.
- Returning to Controlling starts from the device's current settings.

An enabled charger, heater or pool relay can keep running. A thermostat keeps
its current mode and target. The app shows current equipment settings in
Verification and identifies a previous mapped actuator that is still active.
SHS accounts for held loads and issued commands when admitting other devices.
Only a current battery writer can promise discharge for a new load.

## Room thermostat Heat activation

User requirement, 27 November 2026. Controlling may switch a reviewed room
heating thermostat from Off to Heat for the accepted room setpoint. Before
activation, the gateway captures its native mode and saved target, checks the
thermostat readings and advertised Heat/Off modes, and admits the heater's full
startup demand. The saved target can call for heat immediately. After Heat is
reported, SHS applies the planned target. Live priority may keep the thermostat
Off. Other HVAC modes remain with their existing owner. Verification simulates
the same settings in memory.

User requirement, 5 December 2026. A room heat pump (an Inverter load on one
`climate` control) is switched between Heat and Off and its own temperature
setting is never written; see
[the constraint requirements](constraint-requirements.md). Its Heat activation
is this same admitted activation at the unit's own saved setting, with no target
applied afterwards.

## What restores captured settings

These explicit actions can return a device SHS still owns to the baseline
captured when SHS first took control.

| Trigger | Why it is explicit |
|---|---|
| The device leaves the select after website demotion, exclusion in HA, or disabling its system | The device's execution permission was explicitly removed |
| A configured manual-override entity turns on | A control the user configured for exactly this |

If the actuator is unavailable when a release is due, the handover waits and
completes as soon as it reports (status `pending`, then `fault` after five
minutes). Returning to Controlling or switching to Verification cancels it.

For a room thermostat captured in Off, an explicit release restores Off before
restoring its saved target with Off selected. A device that cannot confirm both
settings stays pending. A target changed externally since SHS last set it is
preserved. An external change to a different HVAC mode is also preserved. Older
ownership records with a numerical thermostat target were captured in Heat;
loading them records that original Heat mode independently of the current mode.

For a room heat pump the baseline is its mode. A unit captured in Heat that SHS
switched Off, for the schedule or as a pause, is returned to Heat; a unit
captured Off is returned to Off. Its temperature setting is the owner's and is
not written, except that a setting an earlier version of SHS wrote is returned
to the captured one unless it has been changed since.

Re-admission after a change to what the group executes starts in Verification.
It follows the same no-write rule as choosing Verification on the select.

## Changes made outside SHS start a device override

User requirement, 11 December 2026. This replaces the 18 October 2026 rule
that switched such changes back, and the 20 November one-minute car pause
below.

A genuine outside change to a Controlling device starts a **device override**
for that device alone. A genuine outside change is one where the actuator is
available but not in the setting SHS last sent. It counts whoever made it: a
person in Home Assistant, the unit's own remote or buttons, another automation,
a scene or Node-RED. The rule is the same for every device SHS executes:

- **Hold as set.** For the override time SHS writes nothing to the device and
  leaves it exactly as it was changed. That includes the mode, the setpoint and
  modes SHS never uses, such as Cool or Fan only on an aircon. The status is
  `manual` with the time control resumes.
- **The override time** is the device's own **Override duration**: 60 minutes
  unless the user sets another value on that device. It is a setting each
  Controlling device has, kept in the gateway's heating record so it survives
  restarts. The dashboard's - and + step the remaining time by the same
  duration. A further outside change during the override starts the time
  again. A room setpoint override lasts the longest Override duration of the
  room's heaters. The room-level *Override time* number is retired; with no
  override running, setting a room's minutes sets its heaters' durations.
- **Ending.** When the time runs out, or the device's **override time** is
  set to 0, SHS accepts the device as it was left. It resumes the plan from
  there with its normal admitted commands. A room heat pump left in a mode
  other than Heat or Off is switched Off first. Setting a heater's override
  time also sets, or ends, a room setpoint override covering that heater.
- **Visible only while active.** Each executed device has an "override ends"
  timestamp and an "override time" number of minutes left. Both are
  unavailable unless the device is overridden. The user removed the separate
  End override button the same day: stepping the time down to 0 is enough.
- **Not a release.** Ownership and the captured baseline stay journalled. The
  override and its end time survive restarts: an override still running
  resumes its hold, and one that ended while Home Assistant was down ends at
  the first evaluation. The execution-mode select, exclusion and a
  configured manual-override entity release as before.
- **SHS's own writes are not outside changes.** A setting SHS sent less than 90
  seconds ago may still be landing. A mismatch in that window is still switched
  back, never treated as an override. An unavailable actuator is unknown, never
  a change. A room heat pump's own temperature setting is the owner's
  (5 December 2026) and is compared only by mode.

The room-level *Return to plan* button is removed. Each device's override time
replaces it.

The battery runs through its own runtime and does not take part yet.

Node-RED's own heating overrides apply only while SHS has the device in
Verification. They are gated by each device's execution-mode select, as
Node-RED's heater controls are.

### Car charging stopped outside SHS

Superseded on 11 December 2026 by the device override above: a stop made
outside SHS starts the car's override (60 minutes) instead of a one-minute
pause. The detection below of what counts as an outside stop is unchanged.

User requirement, 20 November 2026: a car cannot be unplugged while it is
charging. When the car's charge switch reported charging after SHS switched it
on, and then reports off without SHS commanding it off, planned charging pauses
for one minute instead of being switched back. If the car is still connected
after the minute, planned charging resumes. Each further stop made outside SHS
starts another one-minute pause. The pause is journalled with the charger's
ownership record, so a restart during it does not restart charging early. The
pause is not a release: the captured baseline, ownership and every other rule
here are unchanged. Tessie echoes SHS's switch-on before the call returns and
writes the switch again only when it changes, so the car counts as charging once
it reports on after that call returns, or once the switch turns off at least 30
seconds after it. An off within those 30 seconds is still SHS's own command
landing. On 20 November 2026 an outside stop 60 seconds after SHS started the
car was switched back on 0.6 seconds later, because only a fresh report counted.

To operate a device by hand, change it: a change outside SHS starts its device
override (above). To hand it back for good, use what releases it: the select or
a configured manual-override entity. This supersedes the earlier `overridden` latch, which
left the manual setting alone and handed the rest of the device back; a latch
journalled by an older version is discarded on load and control resumes.

## What never releases

| Situation | Behaviour |
|---|---|
| HA restart, integration update, reload or unload | No handover at stop and none at start. Ownership and the captured baseline stay journalled, and control resumes from them. |
| An unavailable reading, actuators included | Hold: nothing is written. `pending` with `unavailable_since` for five minutes, then `fault`, which needs attention. |
| The entity returns | Its own state change starts the next evaluation immediately. |
| An unavailable actuator | Unknown, never an external change. |
| No current plan, a plan with no command for the device, or website choices that cannot be read | Hold, with the reason on the device card. |
| A fault: setup error, rejected or ambiguous service call, invalid plan | Hold and report. Latched until the plan, slot or configuration changes. |
| A configuration change that keeps the device Controlling (other devices, admissions, migrations) | No effect on ownership. |
| A Home Assistant metadata change: an entity renamed, added or moved to another area, another integration reloading, a core setting | No effect on ownership, the battery included (user requirement, 3 October 2026). The gateway refuses commands only until the app has received the new context; it does not revoke the battery writer, so nothing is handed back. That refusal is a wait (`pending`), never a fault. |
| A changed control entity | Refused with a fault until the select goes to Verification and back to Controlling, which captures the new entity. |

When an entity returns, SHS only carries out what the current plan and the select
already require. If the device is already in the planned state, nothing is sent.

The five-minute status threshold calls for attention. The separate
[replan admission rule](authoritative-plan-contract.md#mandatory-automatic-trigger)
requires a fresh observation of the same missing source after 15 minutes and
due work that it blocks. When the reading returns, the app evaluates the
current accepted work using the new observation.

## Pool intervals without a new instruction

User requirement, 25 October 2026: if missing pool observations prevent a new
schedule, retain the accepted pool instructions. A published interval with
`pool_permitted: null` explicitly contains no new instruction. Hold existing
settings before intent encoding, verification or device execution, and explain
that hold on the device card. Forecast consumption is not a command and must
not trigger an execution-failure replan. This does not release ownership or
change the explicit handover rules above.

## Hot-water scheduled permission

User requirement, 14 October 2026: the planner supplies a binary daily allowance
schedule. A scheduled inhibition waits while an already permitted heater draws
at least 500 W, and applies once power falls strictly below 500 W. Meter events
reevaluate this within the quarter. This supersedes the earlier house-demand
gate. See [hot-water completion](hot-water-demand-control.md).

This measured completion rule changes scheduled inhibition only. It does not
introduce minimum-on/off timers or alter explicit mode handover, manual override,
or continuity on missing plans/readings. Native equipment protections remain.

## Available readings do not expire by report age

User requirement, 15 October 2026: an old source timestamp must not interrupt
execution or verification, create configuration attention, or exclude equipment
from planning. An available value remains current until HA changes it or reports
it unavailable. Preserve report times/ages in diagnostics. This supersedes the
older source-age holds described in the historical requirements and tests; it
does not change ownership, explicit release or handover. Local transport and
command deadlines still distinguish a lost app/session from a quiet sensor.

## Status values

| State | Meaning |
|---|---|
| `pending` (Waiting to resume) | An interrupted reading within the five-minute grace, or a handover waiting for its actuator. |
| `fault` | Needs attention. The device still holds its last setting. |
| `idle` | Holding with no current plan, or with unreadable website choices. |

## Removing the integration

Set each device to Verification before removing SHS to stop its commands.
The device continues with its current settings.

## Implementation

`controller.py`: `inactive_status` lists the only release reasons, `hold_reason`
holds on unreadable website choices, `report_gap` reports interrupted readings,
`check_targets` refuses a changed control entity. `async_start` and `async_stop`
send nothing. Tests:
`tests/test_control_continuity.py` and `tests/test_pool_switch_gap.py`.

## Battery

User requirement, 3 October 2026 (0.9.0-beta.72 and .73): the battery is released
only when its control mode says so. Otherwise it stays in the mode the controller
last set. The earlier exceptions (releasing to Maximum Self Consumption on a
restart, a lost app, a settings change, an expired plan, stale measurements or a
refresh error) are removed.

The battery runs through its own runtime (`battery_runtime.py`, the
`home_runtime.py` reducer and Home Assistant's `battery_gateway.py`). All three
follow the rule:

| Situation | Behaviour |
|---|---|
| The app stops, restarts, crashes or loses its connection; HA stops or restarts; the integration reloads | Nothing is written. HA fences the writer, so no stale command can be sent, and leaves the settings alone. The runtime resumes from them when it returns. |
| The connection ends while a battery command is being prepared or sent | The outcome is unknown, not a fault, and it never requests a replan: a reported fault makes the planner leave the battery idle. The next session reads the actual settings and sends only what is missing. A command that then fails is a fault. |
| No current plan or slot, a plan without battery instructions, an expired plan reference | Hold, status `idle` with the reason. |
| A required reading becomes unavailable | Hold. Show `pending` for five minutes, then `fault` with the reason. |
| A refresh fails for another reason | Hold and show the failure with its reason. |
| A settings change that keeps the battery Controlling | The new settings are bound in place. Changed meters keep the command journal. A changed control entity is refused with a fault until the select goes to Verification and back. |
| A manual-override entity that cannot be read | Hold. |

The battery returns to Maximum Self Consumption at its rated limits if it
leaves the select through demotion, exclusion or disabling, or a configured
manual override turns on. Home Assistant completes that handover if the app is
disconnected. Returning to Controlling before it finishes cancels it.

Switching the battery to Verification leaves its current mode and charge and
discharge limits in place and retires any pending handover.

Consequence accepted with this requirement: a held command cannot follow the
house. A held grid charge keeps charging at its last limit when the house load
rises or the plan ends, and a held discharge keeps discharging, until SHS can
see and plan again or the battery's own protections stop it. The main fuse is
then protected only by the equipment's own limits.

Tests: `tests/test_battery_continuity.py`, `tests/test_battery_gateway.py`,
`tests/test_gateway_metadata.py` and the session tests in
`app/tests/test_engine.py`.

## History

This rule has had to be fixed more than once. Each time it was lost through work
on something else, with the tests rewritten to match the new behaviour. Keep this
record so that it is not reimplemented differently again.

| When | What happened |
|---|---|
| 21 September 2026 (`07e111e`, `e726f4f`) | The rule was written here and implemented for the scheduled controller (pool, EV, generic devices) after the pool switch was being flipped to its baseline on restarts. The battery was left out and listed as not yet conforming, pending a decision on holding a command without live measurements. |
| 25 September 2026 (`7c5453a`) | The minimum-run-time work changed Controlling → Verification to relinquish a device without handing it back, for every device and the battery, and rewrote the continuity tests to expect that. No requirement asked for it, and this document and `ha-execution-mode-entities.md` kept describing the handover. The restore path already waits for a minimum run, so the change was not needed for that feature. |
| 27 September 2026 (`014a18e`) | The move of the runtime into the app added a Home Assistant handback of the battery whenever its writer was lost: an app restart or dropped socket, an HA stop, a settings revision, an expired grant. Ordinary devices kept their continuity. Nothing tested the battery against the rule. |
| 3 October 2026 | A one-second preparation timeout closed the app's gateway session at most quarter-hour boundaries, and the handback above flipped the battery to Maximum Self Consumption and back each time. The user restated the rule: only a control-mode change releases a device, the battery included, and Controlling → Verification hands it back. Both halves were restored for every device (`e97b71a`, `3649055`, `a2be5e3`, `909f5d0` and the commit adding this section). |
| 18 October 2026 | Another automation (Node-RED) kept switching the water boiler on outside its allowance. SHS latched the boiler as `overridden` 3 seconds after its first planned stop and stopped commanding it for the rest of the day. The user required SHS to own Controlling devices and switch external changes back; the latch was removed. Releases are unchanged. |
| 11 November 2026 | The user changed the rule for every device. Switching to Verification stops control immediately, cancels any command SHS can still cancel, and leaves external settings as they are. |
| 11 December 2026 | Changing an aircon's mode by hand was switched back 1.5 seconds later during vacation mode, while Node-RED's own override timer counted down without effect. The user required every change made outside SHS, by anyone, to start a timed device override instead of being switched back. It holds the device as set, its time can be changed or ended per device, and it replaces the room's Return to plan. Releases are unchanged. |
| 18 December 2026 | Home Assistant restarted while SHS was sending a battery discharge limit. The app reported `battery_command_failed`, the forced replan treated the battery as faulted and left it idle for the whole plan, and SHS put it in Standby until a second replan 50 seconds later. The user confirmed this was a bug: a connection that ends under a battery command is no longer evidence about the battery. |

What to take from it:

- A restart, a lost app or socket, a settings or metadata change, a missing or
  expired plan, stale readings and faults are never a reason to write to a
  device. Do not add a handback, a fallback target or a "safe default" for them.
- Verification always relinquishes control at the current settings. An explicit
  exclusion or manual override still has its own baseline handover.
- A change to either needs the user's explicit requirement, an update to this
  document, and the tests listed above and in `tests/test_control_continuity.py`,
  `tests/test_pool_switch_gap.py`, `tests/test_minimum_run.py` and
  `tests/test_verification.py`. Rewriting those tests to fit new behaviour is the
  signal to stop and ask.

### 5 December 2026 — configured room floors

The owner explicitly required scheduled setback/comfort/frost protection even
when a quarter's economic heating request is OFF. A valid current room target
and live configured room observation may therefore request heating. This is
normal execution of the accepted policy, including admitted Off-to-Heat activation.
It does not authorize writes on missing/expired plans, missing observations,
restarts or faults. Those cases still hold the last sent setting. A timed manual
room override replaces the scheduled floor and economic preheat; cancel/expiry
restores the current accepted schedule, with normal import admission.

### 5 December 2026 — room heat pumps switched by mode

The owner required that an air conditioner's temperature setting is never
written: heat is Heat at the unit's own setting and no heat is Off. This is
normal execution of the accepted schedule and changes neither half of the rule.
Off and Heat are sent only where a setpoint was sent before: for a current plan
with a current room target and observation, an admitted override, or measured
import relief. Missing or expired plans, missing observations, restarts and
faults still hold the last setting sent. Verification still relinquishes at the
current settings, and explicit handover returns the captured mode as described
under "What restores captured settings".

### 5 December 2026 — restored finite preheat targets

The owner's restoration request replaces unconditional economic ON demand with
the current compiled finite room target. OFF opportunities continue to protect
the configured floor. An override replaces that target; resume/expiry use the
current slot. Capacity restoration tests this same room demand, including floor
heat in an economic OFF slot. No restart, missing plan, missing reading or
Verification transition gains permission to write or release equipment.
The Heat/Off-only inverter rule and admitted activation remain unchanged.

### 5 December 2026 — uninterrupted planned inverter runs

The owner subsequently required planned inverter Heat runs to continue above
the room target so the unit can modulate naturally. This replaces finite-goal
regulation only for economic ON on reviewed inverter climate controls. OFF-slot
floor control, explicit timed override targets, capacity pauses and admission
are unchanged. Required current policy and observations are still checked
before resolving demand; gaps and faults still hold settings. The same demand
resolver serves execution, Verification and capacity restoration.
