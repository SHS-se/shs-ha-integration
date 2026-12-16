# Heat pump protection

**User requirement, 16 December 2026.** SHS must not be able to wear out a heat
pump by switching it on and off. A circuit breaker for every heat pump stops
repeated starts whatever caused them, and the user gets a push notification
when it trips. The switching seen that day also had to be explained and fixed.

## What happened

On 16 December 2026 SHS switched a room air conditioner between Heat and Off
about 45 times in ten minutes, every 2 to 60 seconds. The same had happened for
three minutes on 14 December, about every two seconds.
The unit was set to Verification by hand to stop it. Its compressor does not
appear to have started during the switching: its frequency sensor stayed at 0 Hz.
Left in Heat afterwards it took about two minutes to start and nine to reach
full power.

Two rules answered the same question differently:

1. **Starting.** An air conditioner waiting in Off was not part of
   [live priority](run-priority.md): only a thermostat already in Heat was. Its
   start was decided by the whole-house check alone. When that check found no
   room, the start was *claimed*, and a charging battery gave way to the claim.
2. **Running.** Once in Heat it took part in live priority. The battery was the
   more pressing run, so it was given the whole budget and the air conditioner
   nothing. A heater with no share that is not yet drawing power was paused at
   once, without any measured overload. For an air conditioner a pause is Off.

Off again, it claimed the power again. The battery's charge was held back by
the claim throughout, and house import stayed well below the limit. This is the fault the car charger had on
20 November 2026 (see [live priority](run-priority.md#sharing-the-import-limit)),
in the other device that starts on power the battery has to release.

## The fix

A room heat pump is a unit switched between Heat and Off (`heat_pump_by_mode`).

- **One decision for starting and running.** A scheduled heat pump waiting in
  Off takes part in live priority, sized as it will be once it runs. It starts
  only at a share it would keep. While a more pressing battery or car needs the
  power it waits in Off; when it is the more pressing run the others give way
  first, and it starts once that power is measurably free.
- **A start is not taken back before it shows.** After SHS sends Heat, the
  unit's full demand stays reserved for ten minutes, or until it draws that
  much, so a battery cannot grow into power the compressor is about to use.
- **A heat pump in Heat is paused only on measured import above the limit**,
  as the live priority rules already said for heating. Thermostats whose pause
  only moves a setpoint are unchanged.

## The circuit breaker

It is independent of the fix. It sits where SHS sends the command, after every
other decision, so it also stops switching caused by a fault nobody has found.

| | |
|---|---|
| Protects | Every room heat pump (an Inverter load) and the pool heater, whichever way it is switched. |
| Counts | Starts SHS sends: a command that turns the unit from off to on. Repeating a command that is still landing is not another start. |
| Trips | When SHS would start the same unit a fourth time within 60 minutes. That start is not sent. |
| While tripped | SHS does not start the unit. It is already off, so nothing is written. Stopping it is always allowed. Every other device keeps running. |
| Tries again | After 60 minutes, with one start. If SHS wants another within the next 60 minutes it trips again. After 60 minutes without that, it is back to normal. |
| Reset by hand | Set the device to Verification and back to Controlling. |
| Shown | The device needs attention, with the reason and when SHS will try again. |

Trips retry by themselves because leaving heating off for good in an empty
house in winter is its own damage. The limits are constants in
`shs_core/heat_pump_protection.py`, not settings.

Three starts an hour is above what a plan should ask for: the planner counts a
heat pump start as 1.5 kWh, so it avoids short runs.

This is the one exception to [minimum run time retired](minimum-run-time.md).
It does not lengthen a run or delay a stop, and does nothing until the limit is
reached. It does not change [control continuity](control-continuity.md): it only
withholds a start. An explicit handover back to the captured settings is not
blocked or counted.

The start count and a trip are kept in the device's ownership record, so a
restart of Home Assistant or the app does not clear them.

Changes made outside SHS are not counted. They start the device's override, in
which SHS sends nothing.

## Not included

- The planner is not told about a trip, so a plan can still assume the heat.
  The device status and the notification say that it is not being delivered.
- Nothing here measures the compressor. A unit that cycles by itself while SHS
  leaves it in Heat is not detected.
