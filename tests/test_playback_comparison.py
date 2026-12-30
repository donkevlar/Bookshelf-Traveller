"""Calibrate the message-component comparison against Discord's wire semantics."""
import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from compare_playback_controls import normalize_message_components, component_differences


class TestMessageComponentComparison(unittest.TestCase):
    def test_modal_only_required_field_does_not_change_a_message_select(self):
        original = [{'type': 1, 'components': [{'type': 3, 'custom_id': 'select',
                     'min_values': 1, 'max_values': 1,
                     'options': [{'label': 'Book', 'value': 'book'}]}]}]
        emitted = copy.deepcopy(original)
        emitted[0]['components'][0]['required'] = True
        self.assertEqual(normalize_message_components(original), normalize_message_components(emitted))

    def test_actionable_control_changes_remain_visible(self):
        original = [{'type': 1, 'components': [{'type': 3, 'custom_id': 'select',
                     'min_values': 1, 'max_values': 1, 'disabled': False,
                     'options': [{'label': 'Book', 'value': 'book', 'default': False}]}]}]
        for field, changed in [('custom_id', 'other'), ('min_values', 0), ('max_values', 2), ('disabled', True)]:
            with self.subTest(field=field):
                candidate = copy.deepcopy(original)
                candidate[0]['components'][0][field] = changed
                self.assertNotEqual(normalize_message_components(original), normalize_message_components(candidate))
        for field, changed in [('label', 'Other'), ('value', 'other'), ('default', True)]:
            with self.subTest(option_field=field):
                candidate = copy.deepcopy(original)
                candidate[0]['components'][0]['options'][0][field] = changed
                self.assertNotEqual(normalize_message_components(original), normalize_message_components(candidate))


    def test_diagnostics_identify_the_changed_field(self):
        expected = [{'type': 1, 'components': [{'type': 2, 'custom_id': 'play', 'disabled': False}]}]
        actual = copy.deepcopy(expected)
        actual[0]['components'][0]['disabled'] = True
        self.assertEqual(list(component_differences(expected, actual)), [{
            'path': '/0/components/0/disabled', 'expected': False, 'actual': True}])


if __name__ == '__main__':
    unittest.main()
