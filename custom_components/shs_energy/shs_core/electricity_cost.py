"""Dated billing totals from the existing grid and supplier calculations."""

from datetime import date, datetime, time, timedelta, timezone
from itertools import groupby
from zoneinfo import ZoneInfo

from .tariff import calculate_month, display_components, MissingTariffInputError


def grid_cost_history(catalog, readings):
    """Recalculate month-to-date grid charges at each covered day's end.

    Keep the current and previous billing months for the dashboard's 30-day
    graph. Use the tariff engine, including its demand and effective-date rules,
    rather than allocating a monthly invoice in proportion to consumption.
    """
    tz = ZoneInfo(catalog['timezone'])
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
                            missing_grid_days=calculation['missing_days']))
    return history


def electricity_cost_history(grid_history, supplier_costs, tz):
    """Join matching coverage dates; missing prices never become free energy."""
    supplier = {row['date']: row for row in supplier_costs}
    history = []
    for grid in grid_history:
        first = date.fromisoformat(grid['billing_month'])
        last = date.fromisoformat(grid['date'])
        missing = set(grid['missing_grid_days'])
        covered_from = date.fromisoformat(grid['coverage_start'])
        missing.update((first + timedelta(days=offset)).isoformat()
                       for offset in range((covered_from - first).days))
        supplier_net = 0.0
        for offset in range((last - first).days + 1):
            day = first + timedelta(days=offset)
            start = datetime.combine(day, time.min, tz).astimezone(timezone.utc)
            end = datetime.combine(day + timedelta(days=1), time.min, tz).astimezone(timezone.utc)
            row = supplier.get(day.isoformat())
            if row is None or row['priced_hours'] != (end - start).total_seconds() / 3600:
                missing.add(day.isoformat())
            else:
                supplier_net += row['import_cost_sek'] - row['export_credit_sek']
        grid_variable = round(grid['grid_cost_sek'] - grid['fixed_grid_fee_sek'], 2)
        history.append(dict(date=grid['date'], billing_month=grid['billing_month'],
                            coverage_start=grid['coverage_start'], coverage_end=grid['date'],
                            grid_variable_cost_sek=grid_variable,
                            fixed_grid_fee_sek=grid['fixed_grid_fee_sek'],
                            supplier_cost_sek=None if missing else round(supplier_net, 2),
                            variable_cost_sek=None if missing else round(grid_variable + supplier_net, 2),
                            total_cost_sek=None if missing else round(grid['grid_cost_sek'] + supplier_net, 2),
                            missing_days=sorted(missing)))
    return history
