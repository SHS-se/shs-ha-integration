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
  included, in one settings commit. A deleted entity is asked about once per
  context; it then reads as missing, as before.
- The gateway rewrites the same name in SHS's captured device settings (the
  baseline kept for a device SHS controls) when Home Assistant reports the
  rename, before the new context settles. Only names change: nothing is released
  or commanded, so control continuity is unchanged.
- Room thermometer lists keep following renames by ID as before.

## A device's meter is not renamed

An Energy Dashboard device is keyed by its energy meter. That key identifies the
device in the settings, in SHS's records of controlling it and on the website.
Renaming it would give the device a new identity, so the app leaves the old name
in place and shows a warning naming the device, with the old and new names. The
warning clears once the meter has its old name back or the settings no longer
name it. Carrying a device's identity across a rename of its meter needs a
separate design that includes the website.

## Not covered

- A rename made while the SHS integration is not running in Home Assistant is
  followed in the settings, but not in the captured device settings, which only
  learn of renames from Home Assistant's event.
- An older gateway without the `entity_names` lookup: the entity reads as
  missing, as before.
