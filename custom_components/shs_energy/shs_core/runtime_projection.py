"""Compact app-owned values projected into stable HA entities and editors."""
from copy import deepcopy
from .operational_attention import execution_attention, merge_attention
from .planning_warnings import warning_attention

# The dashboard consumes these fields locally. The gateway gets its own
# native entities. Diagnostics and writer snapshots are read on demand.
FIELDS = ('operational_status', 'attention_items', 'forecast_accuracy',
          'forecast_accuracy_error', 'input_accuracy')


def runtime_projection(household, cached, repairs, *, plan):
    battery = household.battery_runtime
    status = battery.snapshot()
    values = {key: deepcopy(getattr(household, key)) for key in FIELDS}
    values['optimisation_plan'] = plan
    values['attention_items'] = merge_attention(values['attention_items'], execution_attention(household.controller.status,status,cached['devices']),
        warning_attention(plan.get('planning_warnings', []) if plan else [], household.optimisation_warnings, household.exchange_warnings, status.get('planning_warnings', [])))
    return dict(schema=1, values=values, controllers=deepcopy(household.controller.status),
                repairs=deepcopy(repairs))
