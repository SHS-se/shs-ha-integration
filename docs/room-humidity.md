# A room's humidity sensor

Decided 3 December 2026, at Phil's request.

Each room can name one humidity sensor. It is optional and is stored with the
room's other settings:

```json
"rooms": {"office": {"temperature_entity_id": "sensor.office_temperature",
                     "humidity_entity_id": "sensor.office_humidity"}}
```

## Why

The room thermal investigation of December 2026 found two things a thermometer
alone cannot see:

- A bathroom shower warms the room and wets the air at the same time.
- A door between a room and a warmer, damper room changes how much heat comes
  through. The difference in dew point between the two rooms shows whether the
  door is open: it stays small while the door is open and grows while it is
  shut. A room model told which state the door was in forecast such a room far
  better than one that was not.

## Where it is set

- On the room's page in the Rooms tab, in the Humidity panel. Only sensors that
  Home Assistant has in that room, in %, with the humidity device class and
  recorder statistics, are offered. Choosing "No humidity sensor" removes it.
- From a heater's card, under "Add a setting": "Add room humidity sensor" (or
  "Change room humidity sensor" once one is set) opens that room's panel.

The app checks the same conditions when saving (`save_room_humidity`). Saving a
room's thermometer, from the room or from a heater, keeps its humidity sensor,
and the reverse; a room entry is removed only when it names neither.

## Not yet done

Choosing the sensor does not yet send its readings to the website, and no
planning or room model uses them. That needs a wire and website change, designed
in the website repository's docs first. Until then the setting only records which
sensor belongs to the room. A renamed humidity sensor is followed like any other
entity; see [entity renames](entity-renames.md).
