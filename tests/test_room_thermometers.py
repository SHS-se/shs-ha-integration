"""Synthetic rooms and sensors: a room's thermometers over time."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from test_heating_history import START, source_fixture
from household_fixture import Rig
from shs_core.heating_history import heating_history_sources, accepted_heating_cursor
from shs_core.heating_lineage import heating_source_segments, with_room_thermometers
from shs_core import room_thermometers as rt


def key(value):
    return sha256(value.encode()).hexdigest()


NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
A, B = "sensor.air_a", "sensor.replacement_air"


class RoomThermometerListTests(unittest.TestCase):
    def test_a_first_list_keeps_the_key_the_rooms_readings_always_had(self):
        lists = rt.seeded({}, {"room_a": A, "garage": None}, {A: "registry-a"})
        self.assertEqual(lists, {"room_a": [{"id": A, "entity_id": A, "registry_id": "registry-a", "from": None}]})
        self.assertEqual(rt.present_key(lists, "room_a", A), key(A))
        self.assertEqual(rt.seeded(lists, {"room_a": B}), lists, "a room that has a list is not seeded again")

    def test_a_changed_setting_ends_one_entry_and_starts_the_next_and_nothing_earlier_moves(self):
        lists = rt.seeded({}, {"room_a": A})
        self.assertEqual(rt.recorded(lists, {"room_a": A}, now=NOW), lists)
        changed = rt.recorded(lists, {"room_a": B}, now=NOW, registry_ids={B: "registry-b"})
        self.assertEqual(changed["room_a"], [{"id": A, "entity_id": A, "registry_id": None, "from": None},
            {"id": "registry-b", "entity_id": B, "registry_id": "registry-b", "from": NOW.isoformat()}])
        self.assertEqual(rt.present_key(changed, "room_a", B), key("registry-b"))
        # The time of the move, when given, and never one at or before the entry it follows.
        moved = NOW - timedelta(days=3)
        self.assertEqual(rt.recorded(lists, {"room_a": B}, now=NOW, since={"room_a": moved.isoformat()})["room_a"][1]["from"], moved.isoformat())
        again = rt.recorded(changed, {"room_a": A}, now=NOW + timedelta(hours=1), since={"room_a": (NOW - timedelta(days=9)).isoformat()})
        self.assertEqual(again["room_a"][2]["from"], (NOW + timedelta(hours=1)).isoformat())
        # The same instrument back in the room keeps the key its readings had.
        self.assertEqual(again["room_a"][2]["id"], A)
        # A cleared setting ends the entry; a room's first thermometer counts from the beginning.
        cleared = rt.recorded(changed, {}, now=NOW + timedelta(hours=2))
        self.assertEqual(cleared["room_a"][-1], {"id": None, "from": (NOW + timedelta(hours=2)).isoformat()})
        self.assertEqual(rt.recorded({}, {"room_b": B}, now=NOW)["room_b"][0]["from"], None)
        self.assertEqual(rt.recorded({}, {"room_b": B}, now=NOW, since={"room_b": moved.isoformat()})["room_b"][0]["from"], moved.isoformat())

    def test_a_rename_is_followed_and_is_not_a_change_of_thermometer(self):
        lists = rt.recorded(rt.seeded({}, {"room_a": A}, {A: "registry-a"}), {"room_a": B}, now=NOW, registry_ids={B: "registry-b"})
        followed, names = rt.renamed(lists, {"registry-b": "sensor.bedroom_air", "registry-a": A})
        self.assertEqual(names, {B: "sensor.bedroom_air"})
        self.assertEqual(len(followed["room_a"]), 2)
        self.assertEqual(rt.present_key(followed, "room_a", "sensor.bedroom_air"), key("registry-b"))
        # The setting now names the new entity: the same instrument, so no entry is added.
        self.assertEqual(rt.recorded(followed, {"room_a": "sensor.bedroom_air"}, now=NOW + timedelta(days=1),
            registry_ids={"sensor.bedroom_air": "registry-b"}), followed)
        # Entries made before registry IDs were known gain theirs.
        self.assertEqual(rt.identified(rt.seeded({}, {"room_a": A}), {A: "registry-a"})["room_a"][0]["registry_id"], "registry-a")

    def test_an_entry_is_given_another_date_or_removed_and_the_one_before_runs_on(self):
        t1, t2 = NOW - timedelta(days=20), NOW - timedelta(days=10)
        lists = {"room_a": [{"id": "x", "entity_id": "sensor.x", "registry_id": None, "from": None},
            {"id": A, "entity_id": A, "registry_id": None, "from": t1.isoformat()},
            {"id": "registry-b", "entity_id": B, "registry_id": "registry-b", "from": t2.isoformat()}]}
        self.assertEqual(rt.redated(lists, "room_a", 2, (t2 + timedelta(days=1)).isoformat())["room_a"][2]["from"], (t2 + timedelta(days=1)).isoformat())
        for index, since in ((2, t1.isoformat()), (1, t2.isoformat()), (1, None), (5, t1.isoformat())):
            with self.assertRaises(ValueError):
                rt.redated(lists, "room_a", index, since)
        self.assertEqual([entry["id"] for entry in rt.removed(lists, "room_a", 1)["room_a"]], ["x", "registry-b"])
        first = rt.removed(lists, "room_a", 0)["room_a"]
        self.assertEqual([(entry["id"], entry["from"]) for entry in first], [(A, None), ("registry-b", t2.isoformat())])
        with self.assertRaises(ValueError):
            rt.removed(lists, "room_a", 2)
        # Taking out the entry between two stretches of one instrument leaves one stretch.
        back = {"room_a": [lists["room_a"][1] | {"from": None}, lists["room_a"][2], {**lists["room_a"][1], "from": NOW.isoformat()}]}
        self.assertEqual(rt.removed(back, "room_a", 1)["room_a"], [{"id": A, "entity_id": A, "registry_id": None, "from": None}])

    def test_the_catalogue_carries_the_list_only_when_it_ends_in_the_setting(self):
        lists = rt.recorded(rt.seeded({}, {"room_a": A}), {"room_a": B}, now=NOW)
        self.assertEqual(rt.wire(lists, "room_a", B), [{"id": A, "from": None}, {"id": B, "from": NOW.isoformat()}])
        self.assertIsNone(rt.wire(lists, "room_a", A))
        self.assertIsNone(rt.wire(lists, "room_b", B))
        self.assertIsNone(rt.wire({"room_a": [{"id": A, "from": None}]}, "room_a", A), "an unsound list is as if there were none")

    def test_earlier_stretches_become_dated_assignments_and_timelines_say_from_when_they_differ(self):
        t1 = NOW - timedelta(days=10)
        lists = {"room_a": [{"id": A, "entity_id": "sensor.air_a_renamed", "registry_id": None, "from": t1.isoformat()},
            {"id": None, "from": (t1 + timedelta(days=2)).isoformat()},
            {"id": "registry-b", "entity_id": B, "registry_id": "registry-b", "from": NOW.isoformat()}]}
        rows = rt.assignments(lists, {"room_a": (B, key("registry-b"), {"heater": "sensor.energy_a"})})
        self.assertEqual([(row["observed_source_key"], row["observed_temperature_entity_id"], row["valid_from"], row["valid_to"]) for row in rows], [
            (key("none"), rt.NO_THERMOMETER, rt.BEGINNING.isoformat(), t1.isoformat()),
            (key(A), "sensor.air_a_renamed", t1.isoformat(), (t1 + timedelta(days=2)).isoformat()),
            (key("none"), rt.NO_THERMOMETER, (t1 + timedelta(days=2)).isoformat(), NOW.isoformat())])
        self.assertTrue(all(row["thermometer_only"] and row["target_source_key"] == key("registry-b") for row in rows))
        self.assertEqual(rt.assignments(lists, {"room_a": (A, key(A), {})}), [], "a list that does not end in the setting assigns nothing")
        before = rt.timeline(rt.seeded({}, {"room_a": A}), {"room_a": key(A)})
        swapped = rt.recorded(rt.seeded({}, {"room_a": A}), {"room_a": B}, now=NOW)
        after = rt.timeline(swapped, {"room_a": key(B)})
        self.assertEqual(rt.changed_from(before, after), NOW)
        self.assertEqual(rt.changed_from(after, after), datetime.max.replace(tzinfo=timezone.utc))
        self.assertIsNone(rt.changed_from(before, rt.timeline({}, {"room_a": key(B)})), "another thermometer for all time differs from the beginning")
        self.assertIsNone(rt.changed_from(before, {**after, "room_b": [[None, key(B)]]}), "a room that came or went cannot be compared")
        redated = rt.timeline(rt.redated(swapped, "room_a", 1, (NOW - timedelta(days=1)).isoformat()), {"room_a": key(B)})
        self.assertEqual(rt.changed_from(after, redated), NOW - timedelta(days=1))


class RoomThermometerHistoryTests(unittest.IsolatedAsyncioTestCase):
    def sources(self, rooms, lists):
        devices, mappings, _ = source_fixture()
        mappings = {"heater": {**mappings["heater"], "temperature_entity_id": rooms["room_a"]["temperature_entity_id"]}}
        return heating_history_sources(devices, mappings, rooms,
            lambda _: SimpleNamespace(attributes={"hvac_modes": ["heat", "off"]}), thermometers=lists)

    def test_lists_made_from_the_present_settings_leave_every_identity_as_it_was(self):
        _, _, rooms = source_fixture()
        plain = self.sources(rooms, None)
        listed = self.sources(rooms, rt.seeded({}, {room: value["temperature_entity_id"] for room, value in rooms.items()}))
        self.assertEqual(listed, plain)
        self.assertEqual(listed.signature, plain.signature)

    def test_an_exchange_is_replayed_from_each_thermometer_for_its_own_time_and_leaves_the_meter_alone(self):
        _, _, rooms = source_fixture()
        lists = rt.recorded(rt.seeded({}, {room: value["temperature_entity_id"] for room, value in rooms.items()}),
            {**{room: value["temperature_entity_id"] for room, value in rooms.items()}, "room_a": B},
            now=START + timedelta(hours=5), registry_ids={B: "registry-b"})
        now = self.sources({**rooms, "room_a": {"temperature_entity_id": B}}, lists)
        self.assertEqual(now.bindings[0].source_key, key("registry-b"))
        self.assertEqual(now.probe_keys, {"room_a": key("registry-b")})
        lineage = with_room_thermometers({"revision": "synthetic", "assignments": []}, now, lists)
        earlier, later = heating_source_segments(now, lineage, START, START + timedelta(hours=10))
        self.assertEqual((earlier.end, later.start), (START + timedelta(hours=5),) * 2)
        self.assertEqual((earlier.sources.bindings[0].temperature_entity_id, earlier.sources.bindings[0].source_key), (A, key(A)))
        self.assertEqual(earlier.sources.room_air_probes["room_a"], A)
        self.assertEqual(earlier.sources.probe_keys, {}, "the earlier thermometer's key is the digest of its name")
        self.assertEqual((later.sources.bindings[0].temperature_entity_id, later.sources.probe_keys), (B, {"room_a": key("registry-b")}))
        for segment in (earlier, later):
            self.assertEqual(segment.sources.device_statistics, now.device_statistics)
            self.assertEqual(segment.sources.counter_epochs, {})
        # Only the thermometers differ from the sources before the exchange.
        before = self.sources(rooms, rt.seeded({}, {room: value["temperature_entity_id"] for room, value in rooms.items()}))
        self.assertNotEqual(before.signature, now.signature)
        self.assertEqual(before.steady_signature, now.steady_signature)

    async def test_after_an_exchange_sending_resumes_from_its_time_and_the_history_already_sent_stands(self):
        devices, mappings, rooms = source_fixture()
        probes = {room: value["temperature_entity_id"] for room, value in rooms.items()}
        lists = {"value": rt.seeded({}, probes)}
        rig = Rig(options={"rooms": rooms, "device_control_mappings": mappings})
        rig.household.ports = replace(rig.household.ports, room_thermometers=lambda: lists["value"])
        rig.household.capture_heating_history = AsyncMock(return_value=SimpleNamespace(observations=[], probe_observations=[], diagnostics={}))
        end = START + timedelta(days=30)
        reply = {"heating_observations_accepted": 0, "heating_probe_observations_accepted": 0, "heating_observations_accepted_by_source": []}
        lineage = {"revision": "synthetic", "assignments": []}
        _, _, pending = await rig.household._heating_history_upload(rig.options, devices, end, None, lineage=lineage)
        cursor = accepted_heating_cursor(reply, [], pending, probe_observations=[])
        # The whole retained history has been sent.
        walked = (end - timedelta(days=400)).isoformat()
        cursor["rooms"]["room_a"]["before"] = walked
        self.assertEqual(cursor["rooms"]["room_a"]["thermometers"]["room_a"], [[None, key(A)]])

        # Two hours later the room's thermometer is exchanged.
        swapped_at = end + timedelta(hours=2)
        lists["value"] = rt.recorded(lists["value"], {**probes, "room_a": B}, now=swapped_at, registry_ids={B: "registry-b"})
        options = {"rooms": {**rooms, "room_a": {"temperature_entity_id": B}},
            "device_control_mappings": {"heater": {**mappings["heater"], "temperature_entity_id": B}}}
        rig.options = options
        rig.household.capture_heating_history.reset_mock()
        later = swapped_at + timedelta(hours=3)
        _, _, pending = await rig.household._heating_history_upload(options, devices, later, cursor, lineage=lineage)
        room = pending["rooms"]["room_a"]
        self.assertEqual(room["before"], walked, "the history already sent is not sent again")
        self.assertEqual(room["source_key"], key("registry-b"))
        calls = [call.kwargs for call in rig.household.capture_heating_history.call_args_list]
        # Sending resumes where it had got to, with the usual two hours' overlap, not 400 days back.
        self.assertGreaterEqual(min(call["start"] for call in calls), end - timedelta(hours=2))
        self.assertEqual({call["bindings"][0].temperature_entity_id for call in calls if call["end"] <= swapped_at}, {A})
        self.assertEqual({call["bindings"][0].temperature_entity_id for call in calls if call["start"] >= swapped_at}, {B})
        self.assertEqual({call["probe_keys"].get("room_a") for call in calls if call["start"] >= swapped_at}, {key("registry-b")})
        # The sensor evidence is repaired from the exchange, not for 400 days.
        repairs = pending["probe_evidence"].get("repair_windows", [])
        self.assertTrue(all(datetime.fromisoformat(start) >= swapped_at.replace(minute=0) for start, _ in repairs), repairs)

        # A changed meter still sends the retained history again.
        devices[0]["statistic_id"] = "sensor.energy_replaced"
        cursor = accepted_heating_cursor(reply, [], pending, cursor, probe_observations=[])
        _, _, pending = await rig.household._heating_history_upload(options, devices, later, cursor, lineage=lineage)
        self.assertNotEqual(pending["rooms"]["room_a"]["before"], walked)

    async def test_the_room_catalogue_carries_each_rooms_dated_thermometers(self):
        lists = rt.recorded(rt.seeded({}, {"hall": A}), {"hall": B}, now=NOW, registry_ids={B: "registry-b"})
        rig = Rig(options={"rooms": {"hall": {"temperature_entity_id": B}}})
        household = rig.household
        support = []
        household.ports = replace(household.ports, area_names=lambda: {"hall": "Hall", "garage": "Garage"}, room_thermometers=lambda: lists,
            room_thermometer_support=support.append)
        household.data = {"room_observations": True, "subscription_active": True}
        rig.states[B] = SimpleNamespace(attributes={"unit_of_measurement": "°C"})
        rig.client.upload_room_observations = AsyncMock(return_value={"connections": [], "readings_ignored": 0})
        rig.history.statistics.return_value = {}
        await household.async_room_observations()
        rooms, _ = rig.client.upload_room_observations.await_args.args
        self.assertEqual(rooms["hall"], {"name": "Hall", "source_key": key("registry-b"),
            "thermometers": [{"id": A, "from": None}, {"id": "registry-b", "from": NOW.isoformat()}]})
        self.assertEqual(rooms["garage"], {"name": "Garage", "source_key": None})
        # A website that does not say how many lists it left out does not read them; one that does, does.
        self.assertEqual(support, [False])
        rig.client.upload_room_observations = AsyncMock(return_value={"connections": [], "readings_ignored": 0, "thermometer_lists_ignored": 0})
        household._room_observation_basis = None
        await household.async_room_observations()
        self.assertEqual(support, [False, True])
        # Lists that cannot be read leave the catalogue as it was before lists.
        def broken():
            raise RuntimeError("synthetic failure")
        household.ports = replace(household.ports, room_thermometers=broken)
        household._room_observation_basis = None
        await household.async_room_observations()
        rooms, _ = rig.client.upload_room_observations.await_args.args
        self.assertEqual(rooms["hall"], {"name": "Hall", "source_key": key(B)})


if __name__ == "__main__":
    unittest.main()
