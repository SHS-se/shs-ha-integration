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

## What is sent to the website

Built 3 December 2026 (`shs_core/room_humidity.py`). The design, with the
owner requirement behind each rule, is in the website repository:
`docs/energy-optimisation/room-humidity.md`.

- With the upload that carries the rooms' heating history, each room that
  names a humidity sensor sends that sensor's hourly statistics from Home
  Assistant: the hour's mean and its highest reading, in %. The list is
  `room_humidity`; each entry is one room's run of consecutive hours.
- Late or missing humidity is ordinary. An hour with no statistic is sent as
  unknown. If the humidity cannot be read at all, the upload goes without it
  and the same hours are read again next time. Nothing is reported as an
  error, and heating history, planning and execution never wait for it.
- A room's first upload carries its last 48 hours. After that the app sends
  from the last hour the website confirmed, and 30 days of older history per
  upload back to 400 days.
- Changing or removing a room's humidity sensor starts that room again. No
  other room is sent again.
- Nothing is read or sent until the website has answered
  `room_humidity_supported`, so an older website is never sent hours it would
  drop.

A renamed humidity sensor is followed like any other entity; see
[entity renames](entity-renames.md). After a rename the room's humidity is
sent again under the new name, which stores the same readings again.

## Not yet done

No planning or room model uses the readings yet. The model change waits for a
backtest the owner sees first; see the website design page.
