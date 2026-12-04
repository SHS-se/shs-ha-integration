"""Synthetic rooms and sensors: one room temperature from a group of thermometers."""
from copy import copy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from math import pi, sin
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from test_heating_history import PROBES, Recorder, binding, capture, owner, source_fixture
from household_fixture import Rig
from shs_core.heating_history import accepted_heating_cursor
from shs_core.household_ports import HouseholdReadError
from shs_core import room_thermometers as rt
from shs_core.room_thermometer_group import Member, report_step, resolve

BEGIN = datetime(2026, 3, 1, tzinfo=timezone.utc)
WINDOW = BEGIN + timedelta(days=9)
END = WINDOW + timedelta(days=1)
OWN, FINE, COARSE, CEILING, THIRD = "sensor.air_a", "sensor.second_air", "sensor.alarm_air", "sensor.ceiling_air", "sensor.third_air"
STEPS = {OWN: 0.5, FINE: 0.5, THIRD: 0.5, COARSE: 1.0, CEILING: 1.0}


def room(minute):
    """A room that cools all day and is heated twice: about four degrees up in under two hours."""
    hours = minute / 60
    heat = sum(max(0.0, 1 - abs((hours % 24) - peak) / 1.8) for peak in (5.5, 16.0))
    return 17.5 + 4.2 * heat + 0.4 * sin(2 * pi * hours / 24)


def heat(minute):
    hours = (minute / 60) % 24
    return sum(max(0.0, 1 - abs(hours - peak) / 1.8) for peak in (5.5, 16.0))


class Sensor:
    """A thermometer as the Recorder sees it: the value last reported, held until the next."""

    def __init__(self, *, offset=0.0, step=0.5, heartbeat=50, resolution=0.01, stratified=0.0, phase=0, shape=room):
        self.offset, self.step, self.heartbeat, self.resolution, self.stratified, self.phase = offset, step, heartbeat, resolution, stratified, phase
        self.shape = shape
        self.frozen_from = self.absent_from = self.resumed_from = None
        self.disturbed = {}

    def held(self, minutes):
        values, shown, since = [], None, 0
        for minute in range(minutes):
            at = BEGIN + timedelta(minutes=minute)
            if self.absent_from is not None and at >= self.absent_from:
                values.append(None)
                continue
            actual = self.shape(minute) + self.offset + self.stratified * heat(minute) + self.disturbed.get(minute, 0.0)
            actual = round(round(actual / self.resolution) * self.resolution, 4)
            frozen = self.frozen_from is not None and at >= self.frozen_from and (self.resumed_from is None or at < self.resumed_from)
            if shown is None or (not frozen and (abs(actual - shown) >= self.step or (minute + self.phase) % self.heartbeat == 0)):
                shown = actual
            values.append(shown)
        return values

    def rows(self, start, end, seconds):
        held = self.held(int((END - BEGIN).total_seconds() // 60))
        result, at = {}, start
        while at + timedelta(seconds=seconds) <= end:
            first = int((at - BEGIN).total_seconds() // 60)
            part = [value for value in held[first:first + seconds // 60] if value is not None]
            if len(part) == seconds // 60:
                result[at] = (sum(part) / len(part), min(part), max(part))
            at += timedelta(seconds=seconds)
        return result


def resolved(sensors, members, *, seconds=900, start=WINDOW, end=END, steps=STEPS, since=None, earliest=BEGIN):
    hourly = {entity: sensor.rows(earliest, start, 3600) for entity, sensor in sensors.items()}
    window = {entity: sensor.rows(start, end, seconds) for entity, sensor in sensors.items()}
    return (*resolve(OWN, members, hourly, window, steps=steps, reference_since=since), window)


def notes(resolution):
    return dict(resolution.notes)


class RoomThermometerGroupTests(unittest.TestCase):
    def test_a_coarse_source_watches_and_the_room_is_read_exactly_as_before(self):
        sensors = {OWN: Sensor(), COARSE: Sensor(offset=-0.4, step=1.0, heartbeat=60, resolution=0.0625, phase=7)}
        for seconds in (900, 3600):
            result, learned, window = resolved(sensors, [Member(COARSE)], seconds=seconds)
            self.assertEqual(len(result), 96 if seconds == 900 else 24)
            for at, resolution in result.items():
                self.assertEqual(resolution.value, round(window[OWN][at][0], 4))
                self.assertEqual(resolution.used, (OWN,))
                self.assertEqual(notes(resolution), {COARSE: "ready"})
            self.assertAlmostEqual(learned[COARSE].offset_c, -0.4, delta=0.15)
            self.assertTrue(learned[COARSE].follows)

    def test_a_source_as_fine_as_the_rooms_own_measures_with_it_and_does_not_move_its_level(self):
        sensors = {OWN: Sensor(), FINE: Sensor(offset=0.9, phase=11)}
        result, learned, window = resolved(sensors, [Member(FINE)])
        self.assertAlmostEqual(learned[FINE].offset_c, 0.9, delta=0.05)
        for at, resolution in result.items():
            self.assertEqual(resolution.used, (OWN, FINE))
            # Nearly a degree apart, and the room's temperature stays on its own sensor's scale.
            self.assertAlmostEqual(resolution.value, window[OWN][at][0], delta=0.3)
            self.assertAlmostEqual(resolution.value, (window[OWN][at][0] + window[FINE][at][0] - learned[FINE].offset_c) / 2, places=3)
        # A source whose step has not been measured does not measure; it stands by.
        result, _, window = resolved(sensors, [Member(FINE)], steps={OWN: 0.5})
        self.assertTrue(all(resolution.used == (OWN,) and notes(resolution) == {FINE: "ready"} for resolution in result.values()))

    def test_with_three_the_median_forms_the_value_and_a_disturbed_source_moves_nothing(self):
        third = Sensor(offset=-0.3, phase=23)
        at = WINDOW + timedelta(hours=10)
        first = int((at - BEGIN).total_seconds() // 60)
        third.disturbed = {minute: 6.0 for minute in range(first, first + 45)}  # held in a hand
        sensors = {OWN: Sensor(), FINE: Sensor(offset=0.9, phase=11), THIRD: third}
        plain, _, _ = resolved({OWN: sensors[OWN], FINE: sensors[FINE], THIRD: Sensor(offset=-0.3, phase=23)}, [Member(FINE), Member(THIRD)])
        result, _, window = resolved(sensors, [Member(FINE), Member(THIRD)])
        disturbed = [when for when in result if at <= when < at + timedelta(minutes=45)]
        self.assertEqual(len(disturbed), 3)
        for when in disturbed:
            self.assertEqual(notes(result[when]).get(THIRD), "left_out")
            self.assertEqual(result[when].used, (OWN, FINE))
            self.assertAlmostEqual(result[when].value, plain[when].value, delta=0.2)
        calm = WINDOW + timedelta(hours=2)
        self.assertEqual(result[calm].used, (OWN, FINE, THIRD))

    def test_a_stopped_room_sensor_is_noticed_and_another_stands_in_on_the_rooms_scale(self):
        own = Sensor()
        own.frozen_from = WINDOW - timedelta(hours=30)  # a flat battery: the last value is shown for ever
        sensors = {OWN: own, COARSE: Sensor(offset=-0.4, step=1.0, heartbeat=60, resolution=0.0625, phase=7)}
        result, learned, window = resolved(sensors, [Member(COARSE)])
        truth = Sensor().rows(WINDOW, END, 900)
        for at, resolution in result.items():
            self.assertEqual(notes(resolution).get(OWN), "stuck")
            self.assertEqual(resolution.used, (COARSE,))
            self.assertAlmostEqual(resolution.value, window[COARSE][at][0] - learned[COARSE].offset_c, places=3)
            # What the room's own sensor would have read, within the coarse source's lag.
            self.assertAlmostEqual(resolution.value, truth[at][0], delta=1.0)
        # The offset is from the hours before the sensor stopped, however long ago.
        self.assertAlmostEqual(learned[COARSE].offset_c, -0.4, delta=0.15)

    def test_a_source_that_has_shown_one_value_for_three_hours_is_stuck_whatever_the_room_did(self):
        own = Sensor()
        own.frozen_from = WINDOW + timedelta(hours=1)  # the room is still until it is heated at about four
        sensors = {OWN: own, COARSE: Sensor(offset=-0.4, step=1.0, heartbeat=60, resolution=0.0625, phase=7)}
        result, _, window = resolved(sensors, [Member(COARSE)])
        noticed = min(at for at, resolution in result.items() if notes(resolution).get(OWN) == "stuck")
        # Three hours after its last report, which may come up to its heartbeat before it stopped.
        last_change = max(at for at, row in window[OWN].items() if at < noticed and row[1] != row[2])
        self.assertEqual(noticed - (last_change + timedelta(minutes=15)), timedelta(hours=3))
        self.assertLessEqual(noticed - own.frozen_from, timedelta(hours=3))
        # Not a moment sooner: before that it forms the room's value.
        self.assertTrue(all(OWN in resolution.used for at, resolution in result.items() if at < noticed))
        # It stays stuck until it changes: nothing after is formed from it.
        self.assertTrue(all(OWN not in resolution.used for at, resolution in result.items() if at >= noticed))

    def test_a_stopped_room_sensor_in_a_room_that_barely_moves_is_stuck_and_teaches_no_offset(self):
        # A flat battery in a room that varies by about a degree a day. The source
        # beside it never moves far from the stopped value, so only time can tell.
        quiet = lambda minute: 20.0 + 0.6 * sin(2 * pi * minute / 1440)
        own, coarse = Sensor(shape=quiet), Sensor(offset=-0.4, step=0.25, heartbeat=60, resolution=0.0625, phase=7, shape=quiet)
        own.frozen_from = WINDOW - timedelta(days=6)
        sensors = {OWN: own, COARSE: coarse}
        result, learned, window = resolved(sensors, [Member(COARSE)])
        truth = Sensor(shape=quiet).rows(WINDOW, END, 900)
        for at, resolution in result.items():
            self.assertEqual(notes(resolution).get(OWN), "stuck")
            self.assertEqual(resolution.used, (COARSE,))
            self.assertAlmostEqual(resolution.value, truth[at][0], delta=0.35)
        # Learned before it stopped, not from the stopped value.
        self.assertAlmostEqual(learned[COARSE].offset_c, -0.4, delta=0.1)

    def test_a_room_sensor_given_a_new_battery_forms_the_rooms_value_again_once_it_changes(self):
        own = Sensor()
        own.frozen_from = WINDOW - timedelta(days=4)
        own.resumed_from = WINDOW + timedelta(hours=8, minutes=50)  # the battery changed
        sensors = {OWN: own, COARSE: Sensor(offset=-0.4, step=1.0, heartbeat=60, resolution=0.0625, phase=7)}
        result, learned, window = resolved(sensors, [Member(COARSE)])
        before = [resolution for at, resolution in result.items() if at < own.resumed_from - timedelta(minutes=15)]
        self.assertTrue(before and all(resolution.used == (COARSE,) and notes(resolution).get(OWN) == "stuck" for resolution in before))
        # From the first quarter in which it shows another value it is not stuck, and from
        # then on the room's value is its own again, on the room's scale as before.
        changed = min(at for at, row in window[OWN].items() if at >= own.frozen_from and row[1] != row[2])
        after = {at: resolution for at, resolution in result.items() if at >= changed}
        self.assertTrue(after and all(notes(resolution).get(OWN) != "stuck" for resolution in after.values()))
        settled = [resolution for at, resolution in after.items() if at >= changed + timedelta(minutes=15)]
        self.assertTrue(settled and all(resolution.used == (OWN,) for resolution in settled))
        self.assertTrue(all(resolution.value == round(window[OWN][at][0], 4) for at, resolution in after.items()
                            if resolution.used == (OWN,)))
        # The stand-in's offset is still the one from before the battery went flat.
        self.assertAlmostEqual(learned[COARSE].offset_c, -0.4, delta=0.15)

    def test_a_stopped_watcher_is_reported_and_changes_nothing(self):
        coarse = Sensor(offset=-0.4, step=1.0, heartbeat=60, resolution=0.0625, phase=7)
        coarse.frozen_from = WINDOW - timedelta(hours=20)
        result, _, window = resolved({OWN: Sensor(), COARSE: coarse}, [Member(COARSE)])
        for at, resolution in result.items():
            self.assertEqual(resolution.value, round(window[OWN][at][0], 4))
            self.assertEqual(notes(resolution), {COARSE: "stuck"})

    def test_two_that_disagree_with_nothing_to_say_which_is_right_give_no_reading(self):
        own = Sensor()
        at = WINDOW + timedelta(hours=10)
        first = int((at - BEGIN).total_seconds() // 60)
        own.disturbed = {minute: 6.0 for minute in range(first, first + 30)}  # the room's own sensor held in a hand
        sensors = {OWN: own, COARSE: Sensor(offset=-0.4, step=1.0, heartbeat=20, resolution=0.0625, phase=7)}
        result, _, window = resolved(sensors, [Member(COARSE)])
        held = [when for when in result if at <= when < at + timedelta(minutes=30)]
        self.assertEqual([(result[when].value, result[when].reason) for when in held], [(None, "disagree")] * 2)
        self.assertEqual(result[at - timedelta(hours=1)].used, (OWN,))
        self.assertEqual(result[at + timedelta(hours=1)].used, (OWN,))

    def test_a_source_that_does_not_follow_the_room_never_forms_its_temperature(self):
        # On the ceiling above the heater: three degrees more than the room whenever it is heated.
        ceiling = Sensor(offset=0.2, step=1.0, heartbeat=60, resolution=0.0625, stratified=3.0, phase=7)
        result, learned, window = resolved({OWN: Sensor(), CEILING: ceiling}, [Member(CEILING)])
        self.assertFalse(learned[CEILING].follows)
        for at, resolution in result.items():
            # It strays by degrees at every heating and voids nothing.
            self.assertEqual(resolution.value, round(window[OWN][at][0], 4))
            self.assertEqual(notes(resolution), {CEILING: "watching"})
        # With the room's own sensor gone it does not stand in: no reading is better than its reading.
        own = Sensor()
        own.absent_from = WINDOW + timedelta(hours=6)
        result, _, _ = resolved({OWN: own, CEILING: ceiling}, [Member(CEILING)])
        later = [resolution for at, resolution in result.items() if at >= own.absent_from]
        self.assertTrue(later and all(resolution.value is None and resolution.reason == "no_source" for resolution in later))
        # It can still show that the room's own sensor has stopped.
        own = Sensor()
        own.frozen_from = WINDOW - timedelta(hours=30)
        result, _, _ = resolved({OWN: own, CEILING: ceiling}, [Member(CEILING)])
        stopped = [resolution for resolution in result.values() if notes(resolution).get(OWN) == "stuck"]
        self.assertTrue(stopped and all(resolution.value is None for resolution in stopped))

    def test_a_source_counts_from_when_it_was_added_and_needs_a_day_beside_the_rooms_own(self):
        sensors = {OWN: Sensor(), FINE: Sensor(offset=0.9, phase=11)}
        added = WINDOW - timedelta(hours=10)
        result, learned, window = resolved(sensors, [Member(FINE, added)])
        self.assertEqual(learned, {})
        self.assertTrue(all(resolution.used == (OWN,) and notes(resolution) == {FINE: "learning"} for resolution in result.values()))
        # Given the time it has really been in the room, it is used at once.
        result, learned, _ = resolved(sensors, [Member(FINE, WINDOW - timedelta(days=5))])
        self.assertEqual(learned[FINE].hours, 120)
        self.assertTrue(all(resolution.used == (OWN, FINE) for resolution in result.values()))
        # One taken out counts for nothing from then on, and for everything before.
        result, _, _ = resolved(sensors, [Member(FINE, BEGIN, WINDOW + timedelta(hours=12))])
        self.assertTrue(all((resolution.used == (OWN, FINE)) == (at < WINDOW + timedelta(hours=12)) for at, resolution in result.items()))
        self.assertTrue(all(not resolution.notes for at, resolution in result.items() if at >= WINDOW + timedelta(hours=12)))

    def test_what_a_replaced_room_sensor_read_before_it_served_the_room_teaches_nothing(self):
        sensors = {OWN: Sensor(), FINE: Sensor(offset=0.9, phase=11)}
        result, learned, _ = resolved(sensors, [Member(FINE)], since=WINDOW - timedelta(hours=10))
        self.assertEqual(learned, {})
        self.assertTrue(all(resolution.used == (OWN,) for resolution in result.values()))

    def test_what_is_learned_does_not_depend_on_where_a_window_starts(self):
        sensors = {OWN: Sensor(), FINE: Sensor(offset=0.9, phase=11)}
        whole, _, _ = resolved(sensors, [Member(FINE)])
        late, _, _ = resolved(sensors, [Member(FINE)], start=WINDOW + timedelta(hours=14))
        self.assertTrue(late)
        self.assertEqual({at: whole[at].value for at in late}, {at: resolution.value for at, resolution in late.items()})

    def test_a_step_is_how_large_a_sources_changes_between_reports_are(self):
        fine = [value for value in Sensor().held(4 * 1440) if value is not None]
        coarse = [value for value in Sensor(step=1.0, heartbeat=60, resolution=0.0625).held(4 * 1440) if value is not None]
        reports = lambda held: [value for index, value in enumerate(held) if not index or value != held[index - 1]]
        self.assertAlmostEqual(report_step(reports(fine)), 0.5, delta=0.05)
        self.assertAlmostEqual(report_step(reports(coarse)), 1.0, delta=0.07)
        self.assertIsNone(report_step([20.0, 20.5, 20.5, None, 20.5, 21.0]))


def statistic(at, seconds, row):
    return {"start": at.timestamp(), "end": (at + timedelta(seconds=seconds)).timestamp(), "mean": row[0], "min": row[1], "max": row[2]}


def recorded(sensors, start=BEGIN, end=END):
    recorder = Recorder()
    recorder.temperatures("hour", start=WINDOW, count=24)
    for entity, sensor in sensors.items():
        recorder.rows["hour"][entity] = [statistic(at, 3600, row) for at, row in sorted(sensor.rows(start, end, 3600).items())]
        recorder.rows["5minute"][entity] = [statistic(at, 300, row)
            for at, row in sorted(sensor.rows(WINDOW - timedelta(hours=1), end, 300).items())]
    recorder.energy("sensor.energy_a", "hour", [.5] * 24, start=WINDOW)
    return recorder


class RoomThermometerGroupCaptureTests(unittest.IsolatedAsyncioTestCase):
    async def capture(self, sensors, members, **arguments):
        recorder = recorded(sensors)
        household = owner(recorder)
        return recorder, await household.capture_heating_history(
            read_energy=household._statistics_changes, bindings=[binding()],
            device_statistics={"heater": "sensor.energy_a"}, room_air_probes=PROBES, outdoor_entity="sensor.outdoors",
            start=WINDOW, end=END, room_groups={"room_a": members}, group_steps=STEPS, **arguments)

    async def test_a_room_without_further_thermometers_is_captured_exactly_as_before(self):
        sensors = {OWN: Sensor()}
        recorder, grouped = await self.capture(sensors, [])
        plain = await capture(recorded(sensors), start=WINDOW, end=END)
        self.assertEqual(grouped.observations, plain.observations)
        self.assertEqual(grouped.probe_observations, plain.probe_observations)
        self.assertEqual(grouped.room_groups, {})
        # Nothing more is read for a home that has no group.
        self.assertFalse(any(period == "hour" and len(entities) == 1 and entities == {OWN} for entities, period, _ in recorder.reads))

    async def test_a_stopped_room_sensor_is_replaced_in_the_rooms_row_and_in_what_its_neighbours_see(self):
        own = Sensor()
        own.frozen_from = WINDOW - timedelta(hours=30)
        coarse = Sensor(offset=-0.4, step=1.0, heartbeat=60, resolution=0.0625, phase=7)
        _, result = await self.capture({OWN: own, COARSE: coarse}, [Member(COARSE, BEGIN)])
        truth = Sensor().rows(WINDOW, END, 3600)
        rows = [row for row in result.observations if row["room_key"] == "room_a"]
        self.assertEqual([row["duration_s"] for row in rows], [3600] * 24)
        for row in rows:
            # Sent under the room's own key: the wire does not change.
            self.assertEqual(row["source_key"], binding().source_key)
            self.assertAlmostEqual(row["room_temperature_c"], truth[datetime.fromisoformat(row["start"])][0], delta=1.0)
        facts = [probe for interval in result.probe_observations for probe in interval["probes"] if probe["area_key"] == "room_a"]
        self.assertTrue(facts)
        self.assertTrue(all(fact["unchanged"] is None for fact in facts), "whether the stopped sensor moved says nothing about the stand-in")
        self.assertEqual({round(fact["mean"], 4) for fact in facts}, {row["room_temperature_c"] for row in rows})
        status = result.room_groups["room_a"]
        self.assertEqual(status["sources"][OWN]["state"], "stuck")
        self.assertEqual(status["sources"][COARSE]["state"], "standing_in")
        self.assertEqual(status["sources"][COARSE]["step_c"], 1.0)
        self.assertIsNone(status["reason"])

    async def test_intervals_in_which_two_sources_disagree_carry_no_room_temperature(self):
        own = Sensor()
        at = WINDOW + timedelta(hours=10)
        first = int((at - BEGIN).total_seconds() // 60)
        own.disturbed = {minute: 6.0 for minute in range(first, first + 30)}
        coarse = Sensor(offset=-0.4, step=1.0, heartbeat=20, resolution=0.0625, phase=7)
        _, result = await self.capture({OWN: own, COARSE: coarse}, [Member(COARSE, BEGIN)])
        rows = {datetime.fromisoformat(row["start"]): row for row in result.observations}
        # Neither the hour nor its first two quarters has a temperature; the two quarters after do.
        self.assertTrue(all(rows.get(at + timedelta(minutes=offset), {}).get("room_temperature_c") is None for offset in (0, 15)))
        self.assertTrue(all(rows[at + timedelta(minutes=offset)]["room_temperature_c"] is not None for offset in (30, 45)))
        self.assertIsNotNone(rows[at - timedelta(hours=1)]["room_temperature_c"])
        self.assertIsNotNone(rows[at + timedelta(hours=1)]["room_temperature_c"])
        self.assertEqual(result.diagnostics["thermometer_group_intervals_without_reading"], 2 + 1)

    async def test_an_offset_is_kept_from_the_last_time_both_sources_were_healthy(self):
        own = Sensor()
        own.frozen_from = WINDOW - timedelta(days=8)  # stopped before the week the group learns from, after a day beside the other
        coarse = Sensor(offset=-0.4, step=1.0, heartbeat=60, resolution=0.0625, phase=7)
        recorder, result = await self.capture({OWN: own, COARSE: coarse}, [Member(COARSE, BEGIN)])
        status = result.room_groups["room_a"]
        self.assertEqual(status["sources"][COARSE]["state"], "standing_in")
        self.assertAlmostEqual(status["sources"][COARSE]["offset_c"], -0.4, delta=0.2)
        # The longer look back is made only because the week held too little.
        looks = [entities for entities, period, kinds in recorder.reads if period == "hour" and entities == {OWN, COARSE}]
        self.assertEqual(len(looks), 2)

    async def test_the_hours_before_a_window_are_read_once_while_that_window_is_captured_again(self):
        own = Sensor()
        coarse = Sensor(offset=-0.4, step=1.0, heartbeat=60, resolution=0.0625, phase=7)
        recorder = recorded({OWN: own, COARSE: coarse})
        household = owner(recorder)
        memory = {}

        async def once():
            return await household.capture_heating_history(
                read_energy=household._statistics_changes, bindings=[binding()],
                device_statistics={"heater": "sensor.energy_a"}, room_air_probes=PROBES, outdoor_entity="sensor.outdoors",
                start=WINDOW, end=END, room_groups={"room_a": [Member(COARSE, BEGIN)]}, group_steps=STEPS, group_memory=memory)
        looks = lambda: [entities for entities, period, _ in recorder.reads if period == "hour" and entities == {OWN, COARSE}]
        first = await once()
        self.assertEqual(len(looks()), 1)
        again = await once()
        self.assertEqual(len(looks()), 1, "the same window does not read its earlier hours again")
        self.assertEqual(again.observations, first.observations)
        self.assertEqual(again.room_groups, first.room_groups)
        self.assertEqual(len(memory), 1)

    async def test_when_the_groups_earlier_hours_cannot_be_read_the_room_is_captured_from_its_own_sensor(self):
        sensors = {OWN: Sensor(), FINE: Sensor(offset=0.9, phase=11)}
        recorder = recorded(sensors)
        household = owner(recorder)
        read = recorder.statistics

        async def failing(start, end, entities, period, units, kinds):
            if set(entities) == {OWN, FINE}:
                raise HouseholdReadError("synthetic failure")
            return await read(start, end, entities, period, units, kinds)
        recorder.statistics = failing
        result = await household.capture_heating_history(
            read_energy=household._statistics_changes, bindings=[binding()],
            device_statistics={"heater": "sensor.energy_a"}, room_air_probes=PROBES, outdoor_entity="sensor.outdoors",
            start=WINDOW, end=END, room_groups={"room_a": [Member(FINE, BEGIN)]}, group_steps=STEPS)
        plain = await capture(recorded({OWN: sensors[OWN]}), start=WINDOW, end=END)
        self.assertEqual([row["room_temperature_c"] for row in result.observations], [row["room_temperature_c"] for row in plain.observations])
        self.assertEqual(result.diagnostics["thermometer_group_read_failures"], 1)


class RoomThermometerGroupExchangeTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_source_added_to_a_room_sends_again_only_from_the_time_it_counts(self):
        devices, mappings, rooms = source_fixture()
        probes = {room: value["temperature_entity_id"] for room, value in rooms.items()}
        more = {"value": {}}
        rig = Rig(options={"rooms": rooms, "device_control_mappings": mappings})
        rig.household.ports = replace(rig.household.ports, room_thermometers=lambda: rt.seeded({}, probes),
            room_thermometer_groups=lambda: more["value"])
        rig.household.capture_heating_history = AsyncMock(return_value=SimpleNamespace(observations=[], probe_observations=[], diagnostics={}))
        rig.history.states = AsyncMock(return_value={})
        end = BEGIN + timedelta(days=30)
        reply = {"heating_observations_accepted": 0, "heating_probe_observations_accepted": 0, "heating_observations_accepted_by_source": []}
        lineage = {"revision": "synthetic", "assignments": []}
        _, _, pending = await rig.household._heating_history_upload(rig.options, devices, end, None, lineage=lineage)
        cursor = accepted_heating_cursor(reply, [], pending, probe_observations=[])
        walked = (end - timedelta(days=400)).isoformat()
        cursor["rooms"]["room_a"]["before"] = walked
        self.assertEqual(cursor["rooms"]["room_a"]["further"], {})
        self.assertIsNone(rig.household.capture_heating_history.call_args.kwargs["room_groups"].get("room_a"))

        # Two hours later a smoke alarm in the room is added, counting from a day before.
        added = end + timedelta(hours=2)
        since = added - timedelta(days=1)
        more["value"] = rt.further_added({}, "room_a", COARSE, now=added, since=since.isoformat(), registry_ids={COARSE: "registry-alarm"})
        rig.household.capture_heating_history.reset_mock()
        later = added + timedelta(hours=1)
        _, _, pending = await rig.household._heating_history_upload(rig.options, devices, later, cursor, lineage=lineage)
        room_cursor = pending["rooms"]["room_a"]
        self.assertEqual(room_cursor["before"], walked, "the history already sent is not sent again")
        self.assertEqual(room_cursor["further"], {"room_a": [[since.isoformat(), None, "registry-alarm"]]})
        calls = [call.kwargs for call in rig.household.capture_heating_history.call_args_list]
        self.assertGreaterEqual(min(call["start"] for call in calls), since - timedelta(hours=2))
        self.assertLess(min(call["start"] for call in calls), since)
        self.assertEqual({tuple(call["room_groups"]["room_a"]) for call in calls}, {(Member(COARSE, since, None),)})
        # What the room's neighbours see is repaired from that time, not for 400 days.
        repairs = pending["probe_evidence"].get("repair_windows", [])
        self.assertTrue(all(datetime.fromisoformat(start) >= since.replace(minute=0) for start, _ in repairs), repairs)

        # Taken out again: nothing before now changes, so nothing is sent again.
        cursor = accepted_heating_cursor(reply, [], pending, cursor, probe_observations=[])
        reached = datetime.fromisoformat(cursor["rooms"]["room_a"]["accepted_until"])
        removed = later + timedelta(hours=1)
        more["value"] = rt.further_removed(more["value"], "room_a", 0, now=removed)
        rig.household.capture_heating_history.reset_mock()
        _, _, pending = await rig.household._heating_history_upload(rig.options, devices, removed + timedelta(minutes=30), cursor, lineage=lineage)
        calls = [call.kwargs for call in rig.household.capture_heating_history.call_args_list]
        self.assertEqual(pending["rooms"]["room_a"]["before"], walked)
        self.assertGreaterEqual(min(call["start"] for call in calls), reached - timedelta(hours=2), "sending goes on from where it had got to")

    async def two_heated_rooms(self):
        devices, mappings, rooms = source_fixture()
        devices.append({"key": "heater_b", "statistic_id": "sensor.energy_b", "category": "heating", "planning_role": "controllable",
                        "control_type": "switch_schedule", "mapping_summary": {"room_key": "room_b"}})
        mappings["heater_b"] = {"control_type": "switch_schedule", "temperature_entity_id": "sensor.air_b", "actuator_entity_ids": ["climate.heater_b"]}
        probes = {room: value["temperature_entity_id"] for room, value in rooms.items()}
        state = {"more": {}, "lists": rt.seeded({}, probes)}
        rig = Rig(options={"rooms": rooms, "device_control_mappings": mappings})
        rig.household.ports = replace(rig.household.ports, room_thermometers=lambda: state["lists"], room_thermometer_groups=lambda: state["more"])
        rig.household.capture_heating_history = AsyncMock(return_value=SimpleNamespace(observations=[], probe_observations=[], diagnostics={}))
        rig.history.states = AsyncMock(return_value={})
        reply = {"heating_observations_accepted": 0, "heating_probe_observations_accepted": 0, "heating_observations_accepted_by_source": []}
        lineage = {"revision": "synthetic", "assignments": []}
        end = BEGIN + timedelta(days=30)
        _, _, pending = await rig.household._heating_history_upload(rig.options, devices, end, None, lineage=lineage)
        cursor = accepted_heating_cursor(reply, [], pending, probe_observations=[])
        walked = (end - timedelta(days=400)).isoformat()
        for room in cursor["rooms"].values():
            room["before"] = walked
        self.assertEqual(set(cursor["rooms"]), {"room_a", "room_b"})

        async def upload(at, cursor):
            rig.household.capture_heating_history.reset_mock()
            _, _, pending = await rig.household._heating_history_upload(rig.options, devices, at, cursor, lineage=lineage)
            calls = [call.kwargs for call in rig.household.capture_heating_history.call_args_list]
            starts = {room: min(call["start"] for call in calls if any(binding.room_key == room for binding in call["bindings"]))
                      for room in ("room_a", "room_b")}
            return pending, starts, accepted_heating_cursor(reply, [], pending, cursor, probe_observations=[])
        return rig, state, probes, end, walked, cursor, upload

    async def test_only_the_room_whose_thermometers_changed_sends_its_history_again(self):
        rig, state, probes, end, walked, cursor, upload = await self.two_heated_rooms()
        # A further thermometer is given to one room, counting from twenty days before.
        added = end + timedelta(hours=2)
        since = added - timedelta(days=20)
        state["more"] = rt.further_added({}, "room_a", COARSE, now=added, since=since.isoformat())
        pending, starts, cursor = await upload(added + timedelta(hours=1), cursor)
        self.assertLess(starts["room_a"], since)
        self.assertGreaterEqual(starts["room_a"], since - timedelta(hours=2))
        # The other room goes on from where it was: nothing of its past is read or sent again.
        self.assertGreaterEqual(starts["room_b"], end - timedelta(hours=2))
        self.assertEqual({room: row["before"] for room, row in pending["rooms"].items()}, {"room_a": walked, "room_b": walked})
        self.assertEqual(datetime.fromisoformat(pending["rooms"]["room_b"]["accepted_until"]), added + timedelta(hours=1))
        self.assertLess(datetime.fromisoformat(pending["rooms"]["room_a"]["accepted_until"]), since + timedelta(days=2))
        # Catching up alone, it moves in longer steps than when every room shares the upload.
        self.assertEqual(datetime.fromisoformat(pending["rooms"]["room_a"]["accepted_until"]) - starts["room_a"], timedelta(hours=12))
        # The room sending again carries the home's thermometer readings for that time, so they are not read again for every room.
        self.assertEqual(pending["probe_evidence"].get("repair_windows", []), [])
        # The next step goes on from there, and still only that room.
        pending, starts, cursor = await upload(added + timedelta(hours=1, minutes=1), cursor)
        self.assertLess(starts["room_a"], since + timedelta(days=2))
        self.assertGreaterEqual(starts["room_b"], added - timedelta(hours=2))

    async def test_a_room_formed_under_earlier_rules_sends_its_history_again_from_its_first_further_thermometer(self):
        rig, state, probes, end, walked, cursor, upload = await self.two_heated_rooms()
        added = end + timedelta(hours=2)
        since = added - timedelta(days=20)
        # Captured and caught up while the group's rules were an earlier revision.
        with patch("shs_core.heating_history.ROOM_GROUP_RULES_REVISION", 1), patch("shs_core.household.ROOM_GROUP_RULES_REVISION", 1):
            state["more"] = rt.further_added({}, "room_a", COARSE, now=added, since=since.isoformat())
            pending, starts, cursor = await upload(added + timedelta(hours=1), cursor)
            self.assertEqual(pending["rooms"]["room_a"]["group_rules"], 1)
        later = added + timedelta(days=1)
        for room in cursor["rooms"].values():
            room["accepted_until"] = (later - timedelta(hours=1)).isoformat()
        # The rules change: only the room with a group sends again, from its first further thermometer.
        pending, starts, cursor = await upload(later, cursor)
        self.assertLess(starts["room_a"], since)
        self.assertGreaterEqual(starts["room_a"], since - timedelta(hours=2))
        self.assertGreaterEqual(starts["room_b"], later - timedelta(hours=3))
        self.assertEqual(pending["rooms"]["room_a"]["group_rules"], 2)
        self.assertEqual(pending["probe_evidence"].get("repair_windows", []), [])
        # Once: the next step goes on from there.
        pending, starts, cursor = await upload(later + timedelta(minutes=1), cursor)
        self.assertLess(starts["room_a"], since + timedelta(days=2))
        self.assertGreaterEqual(starts["room_a"], since)

    async def test_an_exchanged_thermometer_sends_only_its_own_rooms_history_again(self):
        rig, state, probes, end, walked, cursor, upload = await self.two_heated_rooms()
        swapped = end + timedelta(hours=2)
        moved = swapped - timedelta(days=5)
        state["lists"] = rt.recorded(state["lists"], {**probes, "room_a": FINE}, now=swapped, since={"room_a": moved.isoformat()},
                                     registry_ids={FINE: "registry-fine"})
        rig.options = {"rooms": {**rig.options["rooms"], "room_a": {"temperature_entity_id": FINE}},
            "device_control_mappings": {**rig.options["device_control_mappings"],
                "heater": {**rig.options["device_control_mappings"]["heater"], "temperature_entity_id": FINE}}}
        pending, starts, cursor = await upload(swapped + timedelta(hours=1), cursor)
        self.assertLess(starts["room_a"], moved)
        self.assertGreaterEqual(starts["room_b"], end - timedelta(hours=2))
        self.assertEqual(pending["rooms"]["room_b"]["before"], walked)
        self.assertEqual(pending["probe_evidence"].get("repair_windows", []), [])

    async def test_a_change_in_a_room_that_sends_no_history_of_its_own_is_read_again_for_the_home(self):
        rig, state, probes, end, walked, cursor, upload = await self.two_heated_rooms()
        # room_c has a thermometer and no heater, so no room sends its readings again by itself.
        added = end + timedelta(hours=2)
        since = added - timedelta(days=3)
        state["more"] = rt.further_added({}, "room_c", COARSE, now=added, since=since.isoformat())
        pending, starts, cursor = await upload(added + timedelta(hours=1), cursor)
        repairs = pending["probe_evidence"].get("repair_windows", [])
        self.assertTrue(repairs)
        self.assertTrue(all(datetime.fromisoformat(start) >= since.replace(minute=0) for start, _ in repairs), repairs)
        # The heated rooms' own sending does not move back.
        self.assertEqual({room: row["before"] for room, row in pending["rooms"].items()}, {"room_a": walked, "room_b": walked})
        self.assertGreaterEqual(datetime.fromisoformat(pending["rooms"]["room_a"]["accepted_until"]), added)

    async def test_what_a_rooms_group_found_is_kept_for_its_settings_and_raises_a_warning(self):
        devices, mappings, rooms = source_fixture()
        now = BEGIN + timedelta(days=30)
        more = rt.further_added({}, "room_a", COARSE, now=now - timedelta(days=3))
        rig = Rig(options={"rooms": rooms, "device_control_mappings": mappings})
        rig.household.ports = replace(rig.household.ports, room_thermometer_groups=lambda: more,
            area_names=lambda: {"room_a": "Bedroom"})
        status = {"at": now.isoformat(), "value": None, "reason": "disagree",
                  "sources": {OWN: {"state": "stuck", "step_c": 0.5}, COARSE: {"state": "ready", "step_c": 1.0}}}
        rig.household.capture_heating_history = AsyncMock(return_value=SimpleNamespace(observations=[], probe_observations=[],
            diagnostics={}, room_groups={"room_a": status}))
        rig.history.states = AsyncMock(return_value={})
        await rig.household._heating_history_upload(rig.options, devices, now, None, lineage={"revision": "synthetic", "assignments": []})
        self.assertEqual(rig.household.room_thermometer_group_status, {"room_a": status})
        titles = [item["title"] for item in rig.household.attention_items]
        self.assertIn("Bedroom: its thermometers disagree", titles)
        self.assertTrue(any(title.endswith("temperature has stopped changing") for title in titles), titles)
        # A room that no longer has further thermometers raises nothing.
        rig.household.ports = replace(rig.household.ports, room_thermometer_groups=dict)
        rig.household.capture_heating_history = AsyncMock(return_value=SimpleNamespace(observations=[], probe_observations=[], diagnostics={}))
        await rig.household._heating_history_upload(rig.options, devices, now + timedelta(hours=1), None, lineage={"revision": "synthetic", "assignments": []})
        self.assertEqual(rig.household.room_thermometer_group_status, {})


class RoomThermometerGroupAppCaptureTests(unittest.IsolatedAsyncioTestCase):
    """The app captures history through a shallow copy of the household with another store."""

    async def test_what_a_copy_of_the_household_finds_is_the_households_own(self):
        devices, mappings, rooms = source_fixture()
        now = BEGIN + timedelta(days=30)
        more = rt.further_added({}, "room_a", COARSE, now=now - timedelta(days=3))
        rig = Rig(options={"rooms": rooms, "device_control_mappings": mappings})
        rig.household.ports = replace(rig.household.ports, room_thermometer_groups=lambda: more, area_names=lambda: {"room_a": "Bedroom"})
        status = {"at": now.isoformat(), "value": 19.0, "reason": None,
                  "sources": {OWN: {"state": "stuck", "step_c": 0.5}, COARSE: {"state": "standing_in", "step_c": 1.0}}}
        rig.history.states = AsyncMock(return_value={})
        lineage = {"revision": "synthetic", "assignments": []}
        capture = copy(rig.household)
        capture.capture_heating_history = AsyncMock(return_value=SimpleNamespace(observations=[], probe_observations=[],
            diagnostics={}, room_groups={"room_a": status}))
        await capture._heating_history_upload(rig.options, devices, now, None, lineage=lineage)
        self.assertEqual(rig.household.room_thermometer_group_status, {"room_a": status})
        self.assertTrue(any(item["title"].endswith("temperature has stopped changing") for item in rig.household.attention_items))

    async def test_a_sources_step_is_measured_in_the_background_once_a_day_and_no_capture_waits_for_it(self):
        devices, mappings, rooms = source_fixture()
        now = BEGIN + timedelta(days=30)
        more = rt.further_added({}, "room_a", COARSE, now=now - timedelta(days=3))
        rig = Rig(options={"rooms": rooms, "device_control_mappings": mappings})
        rig.household.ports = replace(rig.household.ports, room_thermometer_groups=lambda: more)
        rig.household.capture_heating_history = AsyncMock(return_value=SimpleNamespace(observations=[], probe_observations=[], diagnostics={}))
        coarse = [value for value in Sensor(step=1.0, heartbeat=60, resolution=0.0625).held(4 * 1440) if value is not None]
        reports = [(BEGIN + timedelta(minutes=index), str(value), None) for index, value in enumerate(coarse) if not index or value != coarse[index - 1]]
        rig.history.states = AsyncMock(return_value={COARSE: reports, OWN: [(BEGIN, "unavailable", None)]})
        lineage = {"revision": "synthetic", "assignments": []}

        async def upload(at):
            await copy(rig.household)._heating_history_upload(rig.options, devices, at, None, lineage=lineage)
            return rig.household.capture_heating_history.call_args.kwargs["group_steps"]
        # No capture reads a week of raw reports itself: the first has no steps, and asks for them.
        self.assertEqual(await upload(now), {})
        rig.history.states.assert_not_awaited()
        self.assertEqual(rig.spawned.count("shs_room_thermometer_steps"), 1)
        # A minute later the measurement is still under way and is not asked for again.
        self.assertEqual(await upload(now + timedelta(minutes=1)), {})
        self.assertEqual(rig.spawned.count("shs_room_thermometer_steps"), 1)
        await rig.household._measure_room_thermometer_steps([COARSE, OWN], now)
        rig.history.states.assert_awaited_once()
        steps = await upload(now + timedelta(minutes=2))
        self.assertAlmostEqual(steps[COARSE], 1.0, delta=0.07)
        self.assertNotIn(OWN, steps, "a source with too few reports has no step")
        self.assertEqual(rig.spawned.count("shs_room_thermometer_steps"), 1, "measured today, so not again today")
        await upload(now + timedelta(days=1, minutes=5))
        self.assertEqual(rig.spawned.count("shs_room_thermometer_steps"), 2)
        # A failed read keeps the step it had and is tried again in a quarter of an hour, not at every capture.
        rig.history.states = AsyncMock(side_effect=HouseholdReadError("synthetic failure"))
        await rig.household._measure_room_thermometer_steps([COARSE, OWN], now + timedelta(days=1, minutes=5))
        self.assertAlmostEqual((await upload(now + timedelta(days=1, minutes=10)))[COARSE], 1.0, delta=0.07)
        self.assertEqual(rig.spawned.count("shs_room_thermometer_steps"), 2)
        await upload(now + timedelta(days=1, minutes=21))
        self.assertEqual(rig.spawned.count("shs_room_thermometer_steps"), 3)
        # Nothing of this is written to the household's stored record.
        self.assertNotIn("room_thermometer_steps", await rig.household._store.async_load() or {})


class FurtherThermometerListTests(unittest.TestCase):
    NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)

    def test_a_source_counts_from_when_it_is_added_unless_an_earlier_time_is_given(self):
        more = rt.further_added({}, "room_a", COARSE, now=self.NOW, registry_ids={COARSE: "registry-alarm"})
        self.assertEqual(more, {"room_a": [{"entity_id": COARSE, "registry_id": "registry-alarm", "from": self.NOW.isoformat(), "until": None}]})
        earlier = self.NOW - timedelta(days=40)
        self.assertEqual(rt.further_added({}, "room_a", COARSE, now=self.NOW, since=earlier.isoformat())["room_a"][0]["from"], earlier.isoformat())
        # A time still to come is now.
        self.assertEqual(rt.further_added({}, "room_a", COARSE, now=self.NOW, since=(self.NOW + timedelta(days=1)).isoformat())["room_a"][0]["from"], self.NOW.isoformat())
        with self.assertRaises(ValueError):
            rt.further_added(more, "room_a", COARSE, now=self.NOW + timedelta(hours=1))

    def test_a_source_taken_out_keeps_the_time_it_counted_for(self):
        more = rt.further_added({}, "room_a", COARSE, now=self.NOW)
        later = self.NOW + timedelta(days=2)
        ended = rt.further_removed(more, "room_a", 0, now=later)
        self.assertEqual(ended["room_a"][0]["until"], later.isoformat())
        self.assertEqual(rt.further_present(ended, "room_a"), [])
        # Nothing before the removal changes, so nothing has to be sent again.
        self.assertEqual(rt.further_changed_from(rt.further_timeline(more), rt.further_timeline(ended)), later)
        # One added and removed in the same moment leaves no trace.
        self.assertEqual(rt.further_removed(more, "room_a", 0, now=self.NOW), {})
        # Added again, it counts from then; never twice for the same time.
        again = rt.further_added(ended, "room_a", COARSE, now=later + timedelta(days=1), since=self.NOW.isoformat())
        self.assertEqual(again["room_a"][1]["from"], later.isoformat())
        with self.assertRaises(ValueError):
            rt.further_removed(ended, "room_a", 0, now=later)

    def test_another_start_and_a_rename_are_followed(self):
        more = rt.further_added({}, "room_a", COARSE, now=self.NOW, registry_ids={COARSE: "registry-alarm"})
        earlier = self.NOW - timedelta(days=3)
        redated = rt.further_redated(more, "room_a", 0, earlier.isoformat(), now=self.NOW)
        self.assertEqual(redated["room_a"][0]["from"], earlier.isoformat())
        self.assertEqual(rt.further_changed_from(rt.further_timeline(more), rt.further_timeline(redated)), earlier)
        with self.assertRaises(ValueError):
            rt.further_redated(more, "room_a", 0, (self.NOW + timedelta(days=1)).isoformat(), now=self.NOW)
        renamed = rt.further_renamed(more, {"registry-alarm": "sensor.bedroom_alarm_air"})
        self.assertEqual(renamed["room_a"][0]["entity_id"], "sensor.bedroom_alarm_air")
        # A rename is not a change of source.
        self.assertEqual(rt.further_changed_from(rt.further_timeline(more), rt.further_timeline(renamed)),
                         datetime.max.replace(tzinfo=timezone.utc))
        # A record that is not sound is as if the room had none.
        self.assertEqual(rt.further_normalised({"room_a": [{"entity_id": COARSE, "from": None}], "room_b": "nonsense"}), {})


if __name__ == "__main__":
    unittest.main()
