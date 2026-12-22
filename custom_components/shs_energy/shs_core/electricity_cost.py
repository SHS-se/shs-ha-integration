"""Dated billing totals from the existing grid and supplier calculations.

A meter that Home Assistant could not read for some hours usually still knows
what was used across them: the counter carried on, and the first reading after
the gap holds the total. Billing counts that energy and marks the day as an
estimate, because only its timing is unknown. A day whose energy is not known
stays missing, and a month with a missing day still has no total. See
``docs/billing-gaps.md``.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from itertools import groupby
from zoneinfo import ZoneInfo

from .tariff import calculate_month, display_components, HourlyGridReading, MissingTariffInputError

HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class BridgedGridEnergy:
    """Grid energy a counter carried across hours that have no reading of their own.

    ``start`` is the first such hour and ``end`` the end of the hour whose
    reading closed the gap. The energy was used somewhere in between.
    """

    start: datetime
    end: datetime
    import_kwh: float = 0.0
    export_kwh: float = 0.0

    def hours(self):
        first = self.start.astimezone(timezone.utc)
        return [first + index * HOUR for index in range(round((self.end - self.start) / HOUR))]


class HourlyGridReadings(list):
    """Measured hourly readings, plus what the counters carried across gaps.

    The list holds measured hours only and is what is uploaded. ``bridged`` is
    for the local billing figures, which may show an estimate as long as they
    say so.
    """

    def __init__(self, readings=(), bridged=()):
        super().__init__(readings)
        self.bridged = list(bridged)


def billing_readings(readings, bridged):
    """Measured hours plus bridged energy spread evenly over each gap.

    Returns the readings and the hours that hold an estimate. An even spread is
    exact for a charge per kWh. Charges that depend on the hour (demand peaks,
    load-dependent export credits) are approximate on those days.
    """
    if not bridged:
        return list(readings), set()
    hourly = {}
    for row in readings:
        values = hourly.setdefault(row.start.astimezone(timezone.utc), [0.0, 0.0])
        values[0] += row.import_kwh
        values[1] += row.export_kwh
    estimated = set()
    for span in bridged:
        hours = span.hours()
        for hour in hours:
            values = hourly.setdefault(hour, [0.0, 0.0])
            values[0] += span.import_kwh / len(hours)
            values[1] += span.export_kwh / len(hours)
            estimated.add(hour)
    return [HourlyGridReading(hour, *values) for hour, values in sorted(hourly.items())], estimated


def bridged_supplier_costs(bridged, hourly_prices, measured_hours, tz):
    """Supplier cost of bridged energy, by local day.

    Nobody measured when inside the gap the energy was used, so import is
    valued at the gap's highest hourly price and export at its lowest: the
    estimate can be too dear, never too cheap. A gap with an hour that has no
    price cannot be valued, and its days are marked ``unpriced`` so that they
    stay missing. ``hours`` counts the gap's hours that no measured reading
    already accounts for.
    """
    measured = {hour.astimezone(timezone.utc) for hour in measured_hours}
    per_day = {}
    for span in bridged:
        hours = span.hours()
        prices = [hourly_prices.get(hour) for hour in hours]
        unpriced = any(price is None for price in prices)
        import_price = None if unpriced else max(price['import'] for price in prices)
        export_price = None if unpriced else min(price['export'] for price in prices)
        for hour in hours:
            day = per_day.setdefault(hour.astimezone(tz).date().isoformat(), dict(
                hours=set(), unpriced=False, import_kwh=0.0, import_cost_sek=0.0,
                export_kwh=0.0, export_credit_sek=0.0))
            if unpriced:
                day['unpriced'] = True
                continue
            if hour not in measured:
                day['hours'].add(hour)
            day['import_kwh'] += span.import_kwh / len(hours)
            day['import_cost_sek'] += span.import_kwh / len(hours) * import_price
            day['export_kwh'] += span.export_kwh / len(hours)
            day['export_credit_sek'] += span.export_kwh / len(hours) * export_price
    return {day: {**totals, 'hours': len(totals['hours'])} for day, totals in per_day.items()}


def grid_cost_history(catalog, readings, bridged=()):
    """Recalculate month-to-date grid charges at each covered day's end.

    Keep the current and previous billing months for the dashboard's 30-day
    graph. Use the tariff engine, including its demand and effective-date rules,
    rather than allocating a monthly invoice in proportion to consumption.
    ``bridged`` is energy the counters carried across gaps; the days it falls
    on are counted and listed as estimated.
    """
    tz = ZoneInfo(catalog['timezone'])
    readings, estimated_hours = billing_readings(readings, bridged)
    estimated_days = sorted({hour.astimezone(tz).date() for hour in estimated_hours})
    ordered = sorted(readings, key=lambda row: row.start)
    if not ordered:
        return []
    latest = ordered[-1].start.astimezone(tz).date().replace(day=1)
    earliest = (latest - timedelta(days=1)).replace(day=1)
    recent = [row for row in ordered if row.start.astimezone(tz).date() >= earliest]
    history = []
    month_rows = []
    month = None
    for day, rows in groupby(recent, key=lambda row: row.start.astimezone(tz).date()):
        if day.replace(day=1) != month:
            month = day.replace(day=1)
            month_rows = []
        month_rows.extend(rows)
        try:
            calculation = calculate_month(catalog, month_rows, month)
        except MissingTariffInputError:
            # A month can start with an incomplete recorder day. A later
            # complete day can still be priced by the tariff engine.
            continue
        if calculation['coverage_end'] != day.isoformat():
            continue
        fixed = round(sum(row['amount_sek'] for row in display_components(calculation)
                          if row['category'] == 'fixed_fee'), 2)
        history.append(dict(date=calculation['coverage_end'], billing_month=month.isoformat(),
                            coverage_start=calculation['coverage_start'],
                            grid_cost_sek=calculation['total_amount_sek'], fixed_grid_fee_sek=fixed,
                            missing_grid_days=calculation['missing_days'],
                            estimated_grid_days=[value.isoformat() for value in estimated_days
                                                 if month <= value <= day
                                                 and value.isoformat() not in calculation['missing_days']]))
    return history


def electricity_cost_history(grid_history, supplier_costs, tz, supplier_estimates=None):
    """Join matching coverage dates; missing prices never become free energy.

    ``supplier_estimates`` is ``bridged_supplier_costs``: a day counts as priced
    when its measured and bridged hours together cover it.
    """
    supplier = {row['date']: row for row in supplier_costs}
    estimates = supplier_estimates or {}
    history = []
    for grid in grid_history:
        first = date.fromisoformat(grid['billing_month'])
        last = date.fromisoformat(grid['date'])
        missing = set(grid['missing_grid_days'])
        covered_from = date.fromisoformat(grid['coverage_start'])
        missing.update((first + timedelta(days=offset)).isoformat()
                       for offset in range((covered_from - first).days))
        estimated = set(grid.get('estimated_grid_days', ()))
        supplier_net = 0.0
        for offset in range((last - first).days + 1):
            day = first + timedelta(days=offset)
            start = datetime.combine(day, time.min, tz).astimezone(timezone.utc)
            end = datetime.combine(day + timedelta(days=1), time.min, tz).astimezone(timezone.utc)
            row = supplier.get(day.isoformat()) or dict(priced_hours=0, import_cost_sek=0.0, export_credit_sek=0.0)
            estimate = estimates.get(day.isoformat())
            bridged_hours = estimate['hours'] if estimate else 0
            if (estimate and estimate['unpriced']) \
                    or row['priced_hours'] + bridged_hours != (end - start).total_seconds() / 3600:
                missing.add(day.isoformat())
                continue
            supplier_net += row['import_cost_sek'] - row['export_credit_sek']
            if estimate:
                supplier_net += estimate['import_cost_sek'] - estimate['export_credit_sek']
                estimated.add(day.isoformat())
        grid_variable = round(grid['grid_cost_sek'] - grid['fixed_grid_fee_sek'], 2)
        history.append(dict(date=grid['date'], billing_month=grid['billing_month'],
                            coverage_start=grid['coverage_start'], coverage_end=grid['date'],
                            grid_variable_cost_sek=grid_variable,
                            fixed_grid_fee_sek=grid['fixed_grid_fee_sek'],
                            supplier_cost_sek=None if missing else round(supplier_net, 2),
                            variable_cost_sek=None if missing else round(grid_variable + supplier_net, 2),
                            total_cost_sek=None if missing else round(grid['grid_cost_sek'] + supplier_net, 2),
                            missing_days=sorted(missing),
                            # Only where there is one: the sensor carries every row as an
                            # attribute, close to what Recorder will store.
                            **({'estimated_days': sorted(estimated - missing)} if estimated - missing else {})))
    return history
