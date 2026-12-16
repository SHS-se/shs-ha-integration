# Requirements for planner and controller constraints

User requirement, 17 September 2026. This decision supersedes earlier proposals
for invented validity bounds or timestamp-based event ordering.

Do not invent arbitrary validity constraints. Do not add or restore such a
constraint unless the user explicitly states it as a requirement. Statistical
confidence, forecast error, assumed timing or an implementation convenience is
not authority to introduce a rejection condition. Every new validity constraint
must identify the explicit requirement it implements.

Base-load forecasts estimate future quarter-hour energy demand for economic
planning. They do not specify what instantaneous house consumption is allowed
to be. Base-load confidence bounds have been removed from calculation, snapshot
and plan contracts, validation and forecast storage. Do not reintroduce them,
rename them as another admissibility range, or replace them with a different
prediction-based gate without an explicit user requirement.

The controller uses measured instantaneous consumption, solar production and
battery state to execute the planner's strategy under the
[plan-execution and deviation-accounting specification](controller-plan-execution.md).
The planner owns economic decisions and recovery authority. Energy deviations
are accounted for; they are not new forecast-validity gates or grid-use caps.
An ordinary difference between forecast and measurement calls for a different
action when appropriate; it must not cause the controller to give up solely
because the prediction was wrong. Unmodelled appliances remain part of measured
house demand.

User requirement, 10 November 2026. In a slot already authorising grid charging,
the app may use power that the measured house leaves unused in the accepted
budget. It still observes the import limit, hardware ratings, EV current
envelope and accepted charge targets. The accepted charging allocations take
priority over optional increases; filling the house battery first was an incident
response, not a permanent controller policy. Unused capacity never creates a
charging slot. When a scheduled device start needs import capacity, reserve its
pending draw and reduce battery charging only by the capacity needed.

User clarification, 10 November 2026: react to measured overload by reducing car
or house-battery charging, or both, before applying a heater setback. Restore
the accepted settings as demand falls. Pending command effects remain separate
from settled measured draw. A missing required reading holds the last setting;
it must not reset a charger from its optional increase to its nominal setting.

User requirement, 10 November 2026 (later): live priority across each whole run
replaces that charger-first order. The car, the house battery and eligible
heaters share the measured import limit by how much each run can still give up
and meet its objective; shortfalls carry across quarters, and work that must
move uses the existing replan path. A controller-driven thermostat pause keeps
Heat selected and changes only the setpoint. The hold on missing readings and
the separation of pending effects from measured draw are unchanged. See
[live priority across whole runs](run-priority.md).

User requirement, 27 November 2026. Controlling can activate Heat on a reviewed
Off room thermostat that advertises Heat and Off. The normal house import and
live priority checks apply before the mode command, even if the planned target
is below the saved target. Verification models the same operation without a
device write. Explicit handover restores the captured mode and saved target as
described in [control continuity](control-continuity.md).

Process events in the order received. Our own locally generated revisions may
track that order and identify superseded work. Timestamps from devices or other
sources must not be used to infer event ordering or reject a later received
update as time going backwards.

User requirement, 23 September 2026: realistic measured state beyond a desired
target — a car above its charge limit, a pool warmer than its stop temperature,
a pack below a raised cut-off, an empty car — is
neither infeasibility nor invalid input. A reading no device can produce isolates
only its own device and is named for both interfaces; it never discards otherwise
valid household planning. See
[measured state and impossible readings](authoritative-plan-contract.md#measured-state-and-impossible-readings).

Configured equipment limits, user permissions and explicitly required data or
command checks retain their stated purpose. Do not turn them into a general
exception permitting invented checks, or confuse physical capability with
statistical prediction. Prefer removing unnecessary validation and state over
adding compensating mechanisms around it.

User requirement, 4 October 2026: an EV mapping's saved Minimum value and
Maximum value define the operating range of its Power or current control
entity. The entity's live `min` and `max` attributes do not invalidate that
configured range or block household planning. In particular, a saved 5–16 A
range remains valid when `number.tesla_model_y_charge_current` reports `max: 5`.
Use the configured range in the planning snapshot; retain the unit, step and
command checks for their existing purposes.

User requirement, 15 October 2026: source-report age is diagnostic information,
not a configuration error or an admission gate. An available, valid reading
remains usable even when its source timestamp is old or differs from the other
sensors. Do not require unchanged sensors to report on an invented cadence.
This applies to device execution and verification, battery capture/supply, and
planning inputs, including forecasts and SOC. Retain source timestamps and ages
in diagnostics. Unknown/unavailable readings, invalid values/units, local
transport/session validity, command acknowledgement and plan expiry keep their
existing purposes. Only explicit user settings release equipment.

User requirement, 15 October 2026: imperfect history and model quality produce
nonblocking diagnostic warnings, never missing configuration fields. Preserve
single usable quarter observations; interpolate empty historical profile quarters
and disclose estimates. With no history, use current measured residual demand as
an explicitly uncertain estimate. Five empty quarters elevate severity, not
admission. Incoming ignored-history warnings and plan warnings share the same
attention surface and clear when current evidence is usable.

Disagreeing device and household power meters must not stop the native battery
runtime. Preserve raw excluded demand, reconcile eligible supply within the
existing permission partition, log the discrepancy and show diagnostic attention.
The scheduled device executor no longer executes battery plans or confirms them
against source timestamps. Only the durable native battery runtime may write
battery settings. Switching to Verification stops control at the current settings.
Restart, metadata changes, missing plans and data gaps also hold the last settings.
Retired writer journals are fenced on load, never re-enabled as an
alternative executor.

The planner installation address owns location. HA has no competing PV coordinate
editors or coordinate mismatch gate. Pool intent transports an explicit permission
separately from forecast watts so missing statistical evidence cannot fabricate an
OFF request. Known physical limits and permission boundaries remain enforced.

User requirement, 16 October 2026: whole-house plan rejection is reserved for
unreadable or ambiguous executable contracts. Admission must not re-run the
planner's economic/service workload decisions or gate on configuration snapshots,
forecast completeness, comparison scenarios, descriptive copies, arbitrary
horizon lengths, statistical values or forecast-to-command equality. A partial
plan's usable instructions remain executable. Per-device command errors hold and
report only that device; current permissions and configured/native equipment
limits remain authoritative. Battery contract, receipt and objective accounting
checks retain their purpose, but a failed battery handover retains its accepted
account and must not discard other devices' replacement instructions. Report
configuration confirmation failures independently of accepting a delivered plan.
Only explicit mode/exclusion/override actions release equipment.

User requirement, 17 October 2026: normal collection of history, model learning
and limited fit observations do not create warning banners. Keep their evidence
in diagnostics and informational logs. Operational failures, including an
unavailable savings comparison, remain visible. Forecast quality is separate
from device permissions and plan admission.

User requirement, 17 October 2026: house import admission credits the
controlled battery's measured discharge, as the planner's grid balance does.
Solar production earns no credit. See
[house import safety](house-import-safety-2026-10.md#one-physical-admission-boundary).

User requirement, 17 October 2026 (evening): the planner states each interval's
battery mode — follow demand, cover demand above an import target, or a fixed
figure that also defends the house limit — and the exact load partition that
defines base load and the battery's eligible demand. HA executes that law and
does not infer membership from its own device list. While a capped instruction
is in force, house import admission also credits the discharge it promises. See
[battery execution contract v2](battery-execution-contract-v2.md).

User requirement, 19 October 2026: heaters need no minimum or maximum
temperature in Home Assistant. The room's comfort schedule on the website owns
the setpoint range and every setpoint command carries it. HA writes the planned
target rounded to the thermostat's own step, halves rounded up: a 22.5 °C plan
on a whole-degree thermostat (such as the BHT-002) is 23 °C. A rounded value
outside the command's range is still written, never rejected; the thermostat's
resolution, not a second local envelope, decides what can be executed.

User requirement, 16 December 2026: the battery installation's own losses are
counted once. The plan adds them from the battery's conversion model in every
quarter, idle, charging or discharging. The grid, solar and battery meters have
already measured them, so the app takes them out of the household quarters before
it learns the base load (`without_battery_losses`), with the same model it sends
to the planner. Quarters remembered from before a vacation keep only their total
and are lowered by what the total included in the typical measured quarter. The
uploaded measurements are unchanged.

User requirement, 23 October 2026: an unplugged car retains future charging
planning and truthful cable telemetry. When a scheduled load cannot execute and
its work must move, forced household replanning is mandatory, including for pool
heating, battery charging and other devices. Release only the affected owner's
commitments needed to remove or reschedule the unexecutable work, including its
source and destination slots. All other executable loads retain the normal
next-hour hold (four quarters at a quarter boundary,
including intersecting slots for a partial current quarter). No household-wide
unlock or manual-click requirement is permitted for this case. Preserve actuals,
outstanding service, original deadlines, equipment limits and permissions. See
[execution-failure replanning and selective commitment release](authoritative-plan-contract.md#execution-failure-replanning-and-selective-commitment-release)
for trigger, retry, accounting and acceptance requirements. The implemented
integration owns durable per-owner evidence, automatic capture and the common
receipt/acknowledgement path; ordinary captures retain unresolved faults.
Verification and unchanged failures do not create physical failure requests.
Integration, app replay and browser regressions verify this path; deployment
remains separate.

User requirement, 24 October 2026: vehicle snapshots use `charge_limit_soc` for
its physical charge ceiling and contain no EV departure time. The planner values
ongoing range readiness; the vehicle charge limit does not impose a deadline.
The integration and app ship this shared producer together with the backend
contract. There is no alias for the retired cap field. Capture fresh measurements
and generate a fresh plan after the coordinated roll-forward.

User requirement, 26 October 2026: a battery shortfall never forces a replan while
the remaining work can still run, whatever its size. When battery work cannot run
(a fault or absence), it forces a replan only if the blocked quarter schedules at
least 100 Wh. This 100 Wh threshold is that explicit requirement. Battery planning
efficiency is measured from the data, not a hard-coded or configured constant; see
[controller plan execution](controller-plan-execution.md).

User requirement, 12 November 2026. Hold accepted settings through short
source gaps. Returning readings trigger ordinary evaluation against the
accepted plan. Only qualifying blocked work or recovery of previously
suppressed work may force a replacement. See the
[admission rules](authoritative-plan-contract.md#mandatory-automatic-trigger)
and [live capacity thresholds](run-priority.md).

# Vehicle location readiness — 22 November 2026

An optional Vehicle location setting selects a Home Assistant device tracker.
When configured, arriving `home` restarts the 60-hour readiness clock; any known
non-home zone freezes its elapsed time. Replans, reports and app/HA restarts do
not restart that clock. Cable state remains truthful execution telemetry and
does not control this clock. Neither location nor cable removes future charging.
Without this setting, the existing cable-based readiness behavior remains.
Ordered location receipts and their derived clock commit together, shared by
all planning backends. Missing readings never imply away or a fresh arrival:
planning continues with an explicitly estimated mature readiness target until
observations can repair it. Removing the setting returns to cable readiness.

User requirement, 27 November 2026: room planning supplies only when to heat and
when not to heat, in whole quarters. Native Setpoint equipment receives
`heating_schedule` with a Boolean `heating` field, never a planner-selected
numeric target. The controller resolves that state from live ambient temperature
and the supported native setting grid, strictly crossing a 1 C call margin in
the requested direction. Unexpressible settings or missing ambient hold settings
and report the device; they do not fabricate a successful heat request. The
existing Heat activation, shared import priority, verification and explicit
handover contracts still apply. Fixed-full-load and duty-cycle room heaters are
planned at full measured operating power while heating; only inverter ON draw
may vary with its measured model.

User correction, 5 December 2026: whole-quarter heating commands are economic
requests, not the room temperature requirement. The website publishes each
room's configured off/frost, setback or comfort target and mode for each quarter,
independently of model availability and retained economic commands. Execution
maintains that target from the configured room thermometer/group even when the
economic request is OFF. Economic ON may still preheat above the current target.
The configured frost target remains a floor in off mode and in summer.

An explicit timed room override replaces both scheduled floor and economic
preheat until cancelled or expired. All room members share its target. The
Number control displays override target when active and scheduled target
otherwise; +/- immediately starts or edits the timed override from that value.
Room edits use the website Comfort editor's existing 5–30 C domain and 0.1 C
precision, independently of native equipment ranges. Native ambient and grid
only translate resolved heat demand into actuator instructions. Capacity admission
and explicit curtailment still bound physical demand. Missing policy or room
observation holds existing settings with a device-specific explanation, never a
fabricated target or baseline write. Expiry/resume reads the current schedule.

User requirement, 5 December 2026: a room heat pump is switched, not set. Until
this day every `climate` entity on a Setpoint control was driven the same way,
so an air conditioner had its temperature setting rewritten every time its own
reading moved, exactly as a floor thermostat does. For a room heating device
whose load type is Inverter and whose one control is a `climate` entity, heat is
the unit's Heat mode at the setting chosen on the unit itself and no heat is
Off. SHS never chooses or writes that unit's temperature setting: not for
scheduled heat, a room floor, a room override, import relief or making room for
another room's override. The owner can change the setting on the unit at any
time and SHS follows it; it is not an outside change to switch back. This
replaces, for these units only, the 27 November native setting and the
10 November pause by setpoint. Floor and other resistive thermostats are
unchanged: they stay in Heat and receive the ambient-following setpoint.

- Heat from Off goes through the existing admitted Heat activation. Off needs no
  capacity. A pause for the house import limit or for another room's override is
  Off, and the unit returns to Heat through the same admitted activation.
- A unit in any other mode (cooling, drying, fan, automatic) is left to its
  owner and reported; nothing is written. A unit that does not offer both Heat
  and Off holds its settings and is reported.
- A mode changed outside SHS while Controlling, to Heat, Off or any other mode,
  starts the unit's device override, as for every Controlling device (user
  requirement, 11 December 2026; see
  [control continuity](control-continuity.md)). When the override ends, a unit
  still in another mode is switched Off and the plan resumes from there.
- Explicit handover returns the captured mode. It returns a temperature setting
  only if an earlier version of SHS wrote one; see
  [control continuity](control-continuity.md).
- Known limit: a room floor or a room override switches the unit by the room
  thermometer with the same 0.25 C deadband as a relay. No minimum run or pause
  is imposed here; the planner states the preference for fewer, longer runs.

## Restored room controller targets — 5 December 2026

The owner requested restoration of the varying room setpoint, including
preheating, for every room. Each slot carries the configured mode and minimum
in `room_targets`, and a separate finite `room_control_targets` value. The latter
is the room controller's actual target, shown by its Number and used as the
initial value for +/- overrides. It is not the native thermostat setting or a
label attached to an unconstrained temperature forecast.

Economic interval opportunities remain Boolean. A member with an ON opportunity
maintains the compiled room target; an OFF member maintains the configured
frost/setback/comfort minimum. Both use the existing 0.25 °C heating latch. An
unexpectedly warm room therefore stops heating at its finite target. This
supersedes the earlier rule that an economic ON bypasses any room target.
Overrides replace both demands; cancellation and expiry restore the current
slot's target, not the target from when the override began.

The planner scores the actual floor-controlled thermal and electrical trace,
then compiles the smallest existing 0.1 °C grid target that reproduces the
selected economic opportunity trace. The proof includes the quarter's start,
minute boundaries, delayed-heat peaks, final boundary and member latch state;
the finite-target replay must have the same heat and electricity. Retained
opportunities and targets stay paired, with the current minimum still enforced.
All-OFF, summer, empirical and unmodelled room policies retain their configured
minimum; they do not invent a preheat target. Summer disables economic preheat,
not frost/setback protection. Physical import admission remains authoritative.

The target is shared by the room's members and evaluated against its configured
room thermometer/group. Equipment ambient temperature only translates a request
for a resistive thermostat. Inverter room climates still receive Heat/Off only:
their owner's native temperature setting is never written. Automatic room goals
are not clipped to the manual editor's domain or the equipment's target grid.
Missing or malformed room instructions/readings hold that room's last settings
and report the existing actionable notice; other rooms continue. Restarts and
source gaps do not change release or continuity behavior.

## Inverter heating runs — 5 December 2026

The owner subsequently required inverter air conditioners to follow planned
heating runs and ramp down naturally, without the app interrupting them with
the small room deadband. For a reviewed inverter climate control, economic ON
therefore requests Heat throughout the interval, even above the finite room
target. The unit regulates at its own setting; SHS writes neither temperature
nor fan speed. This supersedes finite-target regulation of economic ON for
these units only. Resistive members still maintain the finite room goal.

Economic OFF still maintains the configured room floor with the existing
0.25 °C latch. Explicit timed room overrides replace the schedule and keep
their target latch. Import relief and override capacity pauses still suspend
Heat, with normal admission on resumption. Missing policy/readings, release
and Verification retain the existing continuity contract.

Both learned and ordinary inverter projections follow this same demand.
Finite goal inference applies only to resistive members; inverter-only rooms
publish their configured floor as the numeric room target. Retained inverter
ON instructions remain runs even if their previous plan carried a higher goal.
When rolling out this change, update the app before publishing the planner's
floor-valued inverter targets; an old app would still thermostat those targets.
