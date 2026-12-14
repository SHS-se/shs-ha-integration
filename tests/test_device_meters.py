"""A device's permanent key, apart from the name of its energy meter. Synthetic entities.

User requirement, 15 December 2026 (docs/entity-renames.md).
"""
from pathlib import Path
import sys
import unittest

sys.path.append(str(Path(__file__).parents[1] / 'custom_components/shs_energy'))
from shs_core import device_meters
from shs_core.controller_inputs import configured_entity_ids
from shs_core.entity_renames import device_keys

OLD, NEW = "sensor.synthetic_heater_energy", "sensor.synthetic_office_heater_energy"


def assigned(ids, **given):
    values = dict(meters={}, record={}, adopted=True, registry_ids={}, current={})
    values.update(given)
    return device_meters.assigned(ids, **values)


class DeviceMeterTests(unittest.TestCase):
    def test_devices_known_before_keep_the_key_they_had(self):
        rows, meters, record, listed = assigned([OLD, "sensor.synthetic_pump_energy"], adopted=False,
            registry_ids={OLD: "registry-heater"}, present={"sensor.synthetic_pump_energy"})
        self.assertEqual(rows, [(OLD, OLD, OLD), ("sensor.synthetic_pump_energy",) * 3])
        self.assertEqual(meters, {})
        self.assertEqual(record, {OLD: "registry-heater", "sensor.synthetic_pump_energy": None})
        self.assertEqual(listed, {OLD: OLD, "sensor.synthetic_pump_energy": "sensor.synthetic_pump_energy"})
        # Also one the settings or the website name that this record has not met yet.
        self.assertEqual(assigned([OLD], registry_ids={OLD: "registry-heater"}, settings_keys={OLD})[0], [(OLD, OLD, OLD)])

    def test_a_device_first_seen_now_gets_a_key_made_from_its_meters_permanent_id(self):
        rows, meters, record, _ = assigned([NEW], registry_ids={NEW: "01JABC-Def"})
        key = "sensor.shs_meter_01jabc_def"
        self.assertEqual((rows, meters, record), ([(NEW, key, NEW)], {key: NEW}, {key: "01JABC-Def"}))
        # The key is entity shaped, so the settings carry it as they carry every other device key.
        self.assertEqual(device_keys({"device_meters": meters}), {key})
        self.assertIn(NEW, configured_entity_ids({"device_meters": meters}))
        # A meter Home Assistant keeps no ID for cannot be renamed there, and stays its own key.
        self.assertEqual(assigned(["sensor.synthetic_yaml_energy"], present={"sensor.synthetic_yaml_energy"})[0],
                         [("sensor.synthetic_yaml_energy",) * 3])

    def test_a_renamed_meter_is_the_same_device_whatever_the_dashboard_lists(self):
        record = {OLD: "registry-heater"}
        # The dashboard still lists the old name.
        rows, meters, after, listed = assigned([OLD], record=record, current={"registry-heater": NEW}, listed={OLD: OLD})
        self.assertEqual((rows, meters, after), ([(OLD, OLD, NEW)], {OLD: NEW}, record))
        # The dashboard was edited to the new name, before or after SHS saw the rename.
        for known in ({}, {OLD: NEW}):
            rows, meters, after, _ = assigned([NEW], record=record, meters=known, registry_ids={NEW: "registry-heater"})
            self.assertEqual((rows, meters, after), ([(NEW, OLD, NEW)], {OLD: NEW}, record))
        # It lists both: one device.
        rows, meters, _, _ = assigned([OLD, NEW], record=record, meters={OLD: NEW}, registry_ids={NEW: "registry-heater"},
                                      current={"registry-heater": NEW})
        self.assertEqual((rows, meters), ([(OLD, OLD, NEW)], {OLD: NEW}))
        # Renamed again while the dashboard lists the name in between.
        third = "sensor.synthetic_study_heater_energy"
        rows, meters, _, _ = assigned([NEW], record=record, meters={OLD: NEW}, listed={NEW: OLD},
                                      current={"registry-heater": third})
        self.assertEqual((rows, meters), ([(NEW, OLD, third)], {OLD: third}))
        rows, meters, _, _ = assigned([NEW], record=record, meters={OLD: third}, listed={NEW: OLD},
                                      current={"registry-heater": third})
        self.assertEqual((rows, meters), ([(NEW, OLD, third)], {OLD: third}))
        # Renamed back to the name its key has.
        rows, meters, _, _ = assigned([OLD], record=record, meters={OLD: NEW}, registry_ids={OLD: "registry-heater"})
        self.assertEqual((rows, meters), ([(OLD, OLD, OLD)], {}))

    def test_a_meter_renamed_before_its_id_was_recorded_is_found_by_the_id_the_settings_last_saw(self):
        rows, meters, record, _ = assigned([NEW], adopted=False, registry_ids={NEW: "registry-heater"},
            last_seen={OLD: "registry-heater"}, settings_keys={OLD})
        self.assertEqual((rows, meters, record), ([(NEW, OLD, NEW)], {OLD: NEW}, {OLD: "registry-heater"}))

    def test_a_deleted_meter_keeps_its_device_listed(self):
        rows, meters, record, _ = assigned([OLD], record={OLD: "registry-heater"}, listed={OLD: OLD})
        self.assertEqual((rows, meters, record), ([(OLD, OLD, None)], {}, {OLD: "registry-heater"}))
        rows, meters, _, _ = assigned([NEW], record={OLD: "registry-heater"}, meters={OLD: NEW}, listed={NEW: OLD})
        self.assertEqual((rows, meters), ([(NEW, OLD, None)], {OLD: NEW}))

    def test_another_entity_that_takes_a_devices_old_name_is_another_device(self):
        rows, meters, record, _ = assigned([NEW, OLD], record={OLD: "registry-heater"}, meters={OLD: NEW},
            registry_ids={NEW: "registry-heater", OLD: "registry-other"})
        other = "sensor.shs_meter_registry_other"
        self.assertEqual(rows, [(NEW, OLD, NEW), (OLD, other, OLD)])
        self.assertEqual(meters, {OLD: NEW, other: OLD})
        self.assertEqual(record, {OLD: "registry-heater", other: "registry-other"})

    def test_lost_meters_are_followed_by_id_and_a_deleted_one_is_named(self):
        present = {NEW, "sensor.synthetic_pump_energy"}
        keys = {OLD, "sensor.synthetic_pump_energy", "sensor.synthetic_gone_energy", "sensor.synthetic_unknown_energy"}
        lost = device_meters.lost(keys, {}, {OLD: "registry-heater"}, {"sensor.synthetic_gone_energy": "registry-gone"}, present)
        self.assertEqual(lost, {OLD: "registry-heater", "sensor.synthetic_gone_energy": "registry-gone"})
        meters, deleted = device_meters.followed({}, lost, {"registry-heater": NEW})
        self.assertEqual((meters, deleted), ({OLD: NEW}, {"sensor.synthetic_gone_energy"}))
        # An entity that exists under the name SHS has, but has no state yet, is neither renamed nor deleted.
        self.assertEqual(device_meters.followed({OLD: NEW}, {OLD: "registry-heater"}, {"registry-heater": NEW}), ({OLD: NEW}, set()))
        self.assertEqual(device_meters.followed({OLD: NEW}, {OLD: "registry-heater"}, {"registry-heater": OLD}), ({}, set()))

    def test_the_setting_is_absent_while_no_meter_differs_from_its_key(self):
        options = {"device_modes": {OLD: "monitoring"}}
        self.assertEqual(device_meters.with_aliases(options, {OLD: OLD}), options)
        self.assertEqual(device_meters.with_aliases({**options, "device_meters": {OLD: NEW}}, {}), options)
        self.assertEqual(device_meters.aliases(device_meters.with_aliases(options, {OLD: NEW})), {OLD: NEW})
        self.assertEqual(device_meters.aliases({"device_meters": {OLD: OLD, "x": None}}), {})


if __name__ == "__main__":
    unittest.main()
