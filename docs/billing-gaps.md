# Billing across a gap in the meter readings

Owner requirement, 22 December 2026. The "Variable electricity cost" sensor had
shown no figure since 17 December, and its month-to-date graph had stopped on
the 16th. Asked what had happened and shown the cause, the owner asked for "the
proper fix" rather than a figure that only skips the day.

## What happened

On 17 December Home Assistant restarted and Recorder wrote no hourly rows for
the grid import and export meters for three hours. The first row after the gap
is the difference of two sums, so it covers the skipped hours too and is not
that hour's own energy. `counter_changes` already leaves it out for that
reason. The day was therefore four hours short:

- the grid tariff engine drops a part-metered day whole and lists it under
  `missing_days` (`tariff._normalize_readings`);
- the supplier cost had 20 priced hours instead of 24;
- `electricity_cost_history` gives no total for a month with a missing day, so
  the sensor was unknown for the rest of the month.

Each rule is right for a day whose energy is not known. This day's energy was
known: the meters are cumulative counters, they carried on counting, and the
reading after the gap is exactly the earlier reading plus the row's change.
Twenty measured hours were being discarded because nobody knew when, within
the other four, their energy was used.

## Decision

Energy a counter carried across a gap is billed, and the day is marked as an
estimate. A day whose energy is not known stays missing, and a month with a
missing day still has no total. "Missing prices never become free energy" is
unchanged.

- **What counts as carried.** A statistics row that follows skipped periods
  and whose change equals the difference of the readings on either side
  (`CounterRow.bridged_from`). A counter that restarted, was replaced or gave a
  bad reading inside the gap does not qualify, and its day stays missing.
- **Measured and carried energy stay apart.** `CounterIntervals.bridged` and
  `HourlyGridReadings.bridged` hold the carried energy beside the measured
  intervals. Nothing that reads the measured intervals changes, so
  `COUNTER_PROCESSING_REVISION` is not incremented.
- **Grid charges.** The carried energy is spread evenly over the hours of the
  gap (`billing_readings`). That is exact for a charge per kWh. A charge that
  depends on the hour (a demand peak, a load-dependent export credit) is
  approximate on such a day.
- **Supplier cost.** Nobody measured when inside the gap the energy was used,
  so import is valued at the gap's highest hourly price and export at its
  lowest (`bridged_supplier_costs`). The estimate can be too dear, never too
  cheap. A gap with an hour that has no price cannot be valued and its days
  stay missing.
- **Saying so.** The sensor lists the affected dates in `estimated_days`,
  beside `missing_days`. A row of its `history` carries `estimated_days` only
  when it has one, because the whole history is a state attribute and is
  already close to the 16 kB Recorder stores.
- **The website is sent measured values only.** The uploaded tariff
  calculations and supplier daily costs are built from the measured hours
  exactly as before, so the website still records the day as incomplete. An
  estimate is recomputed from Recorder on every nightly pass and is never
  stored as if it were measured.

## Not built

- Showing the estimate on the website. That needs the upload contract
  (`ha-energy-ingest`), a column for estimated days and the energy history
  pages to carry it, and the owner's approval.
- A counter that stalls and catches up in one step (`retract_catch_ups`). Its
  total is equally real, but it is found from a power limit rather than from
  the readings, and it is still left out of billing.
- A counter that restarts inside a gap, such as a daily counter over midnight.
  Recorder books the new reading in full and what was used before the restart
  is not known.

## Tests

`tests/test_electricity_cost.py` (`BridgedGapTests`, and the two upload tests
in `DurableElectricityCostTests`) and `tests/test_counter_changes.py`. The
readings in them are synthetic.
