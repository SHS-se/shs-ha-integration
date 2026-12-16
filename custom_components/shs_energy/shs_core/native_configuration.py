"""The execution boundary's subset of resolved SHS configuration.

Cloud, price, planning sources and UI preferences remain private to the app.
Native owners need reviewed mappings, device permissions, ratings and overrides.
Source subscriptions travel separately and confer no control permission.
"""
from copy import deepcopy

PREFIXES=('battery_','pool_','ev_','notify_')
FIELDS=frozenset({'rooms','device_modes','device_control_mappings','control_override_entity','excluded_device_readings',
                  'notification_entities',
                  'planning_mode','house_consumption_power_entity','solar_production_power_entity','grid_power_entity'})

def native_options(options):
    return {key:deepcopy(value) for key,value in options.items() if key in FIELDS or key.startswith(PREFIXES)}
