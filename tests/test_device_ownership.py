"""Captured originals must survive writes, interruptions and reloads."""
import asyncio
from copy import deepcopy
from pathlib import Path
import sys
import unittest
sys.path.append(str(Path(__file__).parents[1]/'custom_components/shs_energy'))
from shs_core.device_ownership import DeviceOwnership, decode_ownership


class Store:
    def __init__(self):
        self.value = None
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
    async def async_save(self, value):
        self.started.set()
        await self.release.wait()
        self.value = deepcopy(value)
    async def async_load(self):
        return deepcopy(self.value)


class OwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def test_capture_is_durable_and_does_not_replace_old_mapping(self):
        store = Store()
        owner = DeviceOwnership(store)
        await owner.load()
        first = await owner.capture('pool', {'binding': 'switch.old'}, {'switch.old': 'off'})
        await owner.capture('pool', {'binding': 'switch.new'}, {'switch.new': 'on'})
        restored = DeviceOwnership(store)
        await restored.load()
        self.assertEqual(restored.records['pool'], first)
        first['originals']['switch.old'] = 'changed in memory'
        self.assertEqual(restored.records['pool']['originals']['switch.old'], 'off')

    async def test_a_rename_keeps_the_captured_baseline_under_the_new_name_and_the_device_key_as_it_is(self):
        """Synthetic entities. A renamed control keeps its captured setting; nothing is released."""
        store = Store()
        owner = DeviceOwnership(store)
        await owner.load()
        mapping = {'control_type': 'switch', 'actuator_entity_ids': ['switch.old_heater'], 'power': 'sensor.heater_power'}
        await owner.capture('device:sensor.heater_energy', {'device_control_mappings': {'sensor.heater_energy': mapping}},
                            {'switch.old_heater': {'state': 'off'}})
        names = {'switch.old_heater': 'switch.office_heater', 'sensor.heater_energy': 'sensor.office_energy'}
        self.assertTrue(await owner.follow_renames(names))
        restored = DeviceOwnership(store)
        await restored.load()
        record = restored.records['device:sensor.heater_energy']
        self.assertEqual(record['originals'], {'switch.office_heater': {'state': 'off'}})
        self.assertEqual(record['options']['device_control_mappings'],
                         {'sensor.heater_energy': {**mapping, 'actuator_entity_ids': ['switch.office_heater']}})
        self.assertFalse(await owner.follow_renames(names))

    async def test_old_heat_only_numeric_ownership_is_upgraded_once_at_load(self):
        store = Store()
        store.value = {'records': {'device:unit': {
            'options': {'device_control_mappings': {'unit': {'control_type': 'setpoint'}}},
            'originals': {'climate.unit': 21}}}}
        owner = DeviceOwnership(store)
        await owner.load()
        self.assertEqual(store.value['records']['device:unit']['original_hvac_modes'], {'climate.unit': 'heat'})
        store.started.clear()
        await owner.load()
        self.assertFalse(store.started.is_set())
        await owner.capture('device:unit', {}, {'climate.unit': 18}, original_hvac_modes={'climate.unit': 'off'})
        self.assertEqual(owner.records['device:unit']['original_hvac_modes'], {'climate.unit': 'heat'})
        self.assertEqual(owner.records['device:unit']['originals'], {'climate.unit': 21})

    async def test_save_captures_a_private_value_before_awaiting(self):
        store = Store()
        owner = DeviceOwnership(store)
        owner.overrides['pool'] = 'before'
        store.release.clear()
        writing = asyncio.create_task(owner.save())
        await store.started.wait()
        owner.overrides['pool'] = 'after'
        store.release.set()
        await writing
        self.assertEqual(store.value['overrides']['pool'], 'before')
        await owner.save()
        self.assertEqual(store.value['overrides']['pool'], 'after')

    async def test_dormant_decoder_discards_retired_run_clocks_without_changing_originals(self):
        source = {'records': {'battery': {'options': {}, 'originals': {},
                    'last_commands': {'number.limit': 0}}},
                  'runs': {'heater': {'since': '2026-09-27T12:00:00+00:00',
                            'minimum_seconds': 3600, 'active': True, 'pending_start': True}}}
        before = deepcopy(source)
        records, _, _ = decode_ownership(source)
        self.assertEqual(source, before)
        records['battery']['options']['new'] = True
        self.assertEqual(source, before)
        for value in (None, [], {'records': []}, {'records': {'pool': {}}}, {'unknown': {}}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                decode_ownership(value)
