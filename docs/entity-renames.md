# Entities renamed in Home Assistant

User requirement, 3 December 2026: a user can rename any entity in Home
Assistant, and SHS must follow the rename for every entity its settings name,
not only room thermometers.

## How it works

- The gateway sends the app Home Assistant's permanent registry ID of every
  entity the settings name, beside those of the temperature sensors
  (`entity_registry_ids` in the context).
- The app keeps the last ID it saw for each of them in `entity_identities.json`,
  beside the settings, so a rename made while the app was stopped is still
  followed.
- When a named entity is no longer in Home Assistant, the app asks the gateway
  which entity now has its ID (`entity_names`). If another entity has it, the
  settings are rewritten with the new name wherever the old one appears, keys
  included, in one settings commit. A device's key is the exception, below. A deleted entity is asked about once per
  context; it then reads as missing, as before.
- The gateway rewrites the same name in SHS's captured device settings (the
  baseline kept for a device SHS controls) when Home Assistant reports the
  rename, before the new context settles. Only names change: nothing is released
  or commanded, so control continuity is unchanged.
- Room thermometer lists keep following renames by ID as before.

## A device keeps its identity when its meter is renamed

Owner's decision, 15 December 2026, in his words: "Fix the entity id dependency
so that the website does not need it and doesn't care if it changes. One name it
should always reflect though is the device name as written in the HA energy
dashboard. If I change the device name there, I would like the device name
updated in the website too. How it tracks the permanent device id independent of
name changes should be hidden from users."

This replaces "A device's meter is not renamed" of 3 December, under which the
app left the old name in place and asked for the meter to be renamed back. On
14 December a renamed meter kept its device under control but stopped its
electricity from being uploaded; choosing the new name in the Energy Dashboard
would have made a new device and retired the old one with its choices.

### The key

- Every Energy Dashboard device has one permanent key. The settings, the
  captured settings of a device SHS controls, plans, learned models and every
  row on the website are filed under it. It is never shown as the device's
  identity and never changes.
- A device known before 15 December keeps the key it had: the entity ID its
  meter had then. No data is moved, here or on the website.
- A device first seen afterwards gets a key made from Home Assistant's
  permanent registry ID of its meter (`sensor.shs_meter_<id>`). It is entity
  shaped, so the settings carry it like every other device key, but it is not
  an entity in Home Assistant and no later entity can take it. A meter Home
  Assistant keeps no ID for (one without a unique ID) cannot be renamed there
  and is its own key.
- The key is also the name the app and the website know the meter by. The
  statistic ID sent to the website is the key, so it does not change either.
  The website stores it as a label and reads nothing from Home Assistant by it.

### The meter behind the key

- The `device_meters` setting holds, for each device whose meter is not named
  by its key, the entity the meter is today. It is a setting so that the entity
  is observed, its registry ID is remembered and a later rename is followed by
  the same path as every other entity. It is absent while no meter differs.
- `device_identities.json`, beside the settings, holds the registry ID of each
  device's meter and the Energy Dashboard ID each device has been listed under.
  The dashboard does not follow a rename, so it can go on listing a name the
  meter no longer has; the record says which device that row is. The gateway
  names the registry ID of every dashboard meter in the catalogue
  (`meter_registry_ids`).
- When a meter is no longer in Home Assistant, the app asks which entity has
  its ID now and records it. This happens while the app runs, and at the next
  start for a rename made while it was stopped, whether the dashboard still
  lists the old name, was edited to the new one, or lists both. The device
  keeps its key, settings, control mode, captured settings, plans and history.
  Nothing is released or commanded.
- Only the places that read Home Assistant translate a key to its entity: the
  live readings, the recorder reads (statistics and states) and the entity
  names and rooms the app looks up. Home Assistant moves a renamed entity's
  recorded history to its new name, so the quarter in which the rename happened
  is read like any other.
- A renamed meter raises no warning. A meter deleted from Home Assistant raises
  one that names the device, while the Energy Dashboard still lists the device: SHS keeps the device, its settings and the last
  setting it sent ([control continuity](control-continuity.md)), and has no
  electricity readings for it. A different meter chosen in the dashboard has
  another registry ID and is a new device.
- A device leaves the inventory only when the Energy Dashboard no longer lists
  it, never because a name changed.

### The name

- A device is named as it is written in the Energy Dashboard (the `name` of its
  entry), sent to the website with every inventory, so a change there changes
  the name in the app and on the website at the next exchange.
- An entry with no name of its own is shown by the dashboard under its meter's
  name. SHS uses that name with a trailing "energy", "power" and the like
  removed, as it always has.
- Before 15 December the meter's own name took precedence over the dashboard's.

## Not covered

- A rename made while the SHS integration is not running in Home Assistant is
  followed in the settings, but not in the captured device settings, which only
  learn of renames from Home Assistant's event.
- The Energy Dashboard itself: Home Assistant does not rewrite it when a meter
  is renamed, and SHS does not edit it. Until the user chooses the new name
  there, Home Assistant's own dashboard shows no energy for that device, and
  the app cannot save the device's room (it is saved against the listed meter).
- A dashboard entry's power meter (`stat_rate`) is not followed.
- An older gateway without the `entity_names` lookup: the entity reads as
  missing, as before.
