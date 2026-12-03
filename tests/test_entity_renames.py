from pathlib import Path
import sys
import unittest

sys.path.append(str(Path(__file__).parents[1] / 'custom_components/shs_energy'))
from shs_core.entity_renames import device_keys, lost, remembered, renamed, renames


class EntityRenameTests(unittest.TestCase):
    """Synthetic entities."""

    def test_every_occurrence_of_a_renamed_entity_follows_keys_included(self):
        options = {'outdoor_temperature_entity': 'sensor.old', 'rooms': {'hall': {'humidity_entity_id': 'sensor.old'}},
                   'meters': ['sensor.old', 'sensor.other'], 'by_entity': {'sensor.old': 1},
                   'label': 'sensor.old is the outdoor sensor', 'number': 3}
        self.assertEqual(renamed(options, {'sensor.old': 'sensor.new'}), {
            'outdoor_temperature_entity': 'sensor.new', 'rooms': {'hall': {'humidity_entity_id': 'sensor.new'}},
            'meters': ['sensor.new', 'sensor.other'], 'by_entity': {'sensor.new': 1},
            # Only a whole name is an entity.
            'label': 'sensor.old is the outdoor sensor', 'number': 3})
        self.assertEqual(options['outdoor_temperature_entity'], 'sensor.old')

    def test_a_key_whose_new_name_is_already_taken_keeps_both_entries(self):
        self.assertEqual(renamed({'sensor.old': 1, 'sensor.new': 2}, {'sensor.old': 'sensor.new'}),
                         {'sensor.old': 1, 'sensor.new': 2})

    def test_ids_are_kept_while_an_entity_is_missing_and_forgotten_once_the_settings_drop_it(self):
        known = remembered({}, {'sensor.a': 'id-a', 'sensor.b': 'id-b', 'sensor.unused': 'id-u'}, {'sensor.a', 'sensor.b'})
        self.assertEqual(known, {'sensor.a': 'id-a', 'sensor.b': 'id-b'})
        known = remembered(known, {'sensor.b': 'id-b'}, {'sensor.a', 'sensor.b'})
        self.assertEqual(known, {'sensor.a': 'id-a', 'sensor.b': 'id-b'})
        self.assertEqual(lost(known, {'sensor.a', 'sensor.b'}, ['sensor.b']), {'sensor.a': 'id-a'})
        self.assertEqual(remembered(known, {}, {'sensor.b'}), {'sensor.b': 'id-b'})

    def test_a_deleted_entity_and_a_devices_meter_are_not_renamed(self):
        options = {'device_control_mappings': {'sensor.heater_energy': {}}, 'device_modes': {'pool': 'controlling'}}
        keys = device_keys(options)
        self.assertEqual(keys, {'sensor.heater_energy'})
        self.assertEqual(renames({'sensor.gone': 'id-g', 'sensor.heater_energy': 'id-h', 'sensor.a': 'id-a'},
                                 {'id-h': 'sensor.office_energy', 'id-a': 'sensor.b'}, keep=keys), {'sensor.a': 'sensor.b'})


if __name__ == '__main__':
    unittest.main()
