"""Every repair must reach the panel, and name somewhere to go.

Home Assistant's repair list and this integration's configuration panel were
two independent renderings of the same installation, so the panel could show
four green "Ready" badges while a warning sat in the repairs list about the
very thing a card described. Worse, a warning could name a problem without
naming a setting: "set the EV charging meter to variable-power control on the
website" described no field a customer had ever been shown.

These are source-level guards because the panel is a Home Assistant module and
its frontend is a browser custom element; neither can be imported here. They
protect the wiring rather than the rendering, which is the part that regresses
silently.
"""

from __future__ import annotations

import json
from pathlib import Path
import unittest

PACKAGE = Path(__file__).parents[1] / "custom_components" / "shs_energy"
CONFIG_PANEL = (PACKAGE.parents[1] / "app/shs_app/configuration_view.py").read_text(encoding="utf-8")
COORDINATOR = (PACKAGE / "shs_core/household.py").read_text(encoding="utf-8")
FRONTEND = (
    PACKAGE.parents[1] / "web/src/configuration-editor.js"
).read_text(encoding="utf-8")
CONST = (PACKAGE / "shs_core/const.py").read_text(encoding="utf-8")


class AttentionSurfaceTests(unittest.TestCase):
    def test_the_panel_payload_carries_the_attention_list(self) -> None:
        self.assertIn('"attention": [', CONFIG_PANEL)
        self.assertIn("coordinator.attention_items", CONFIG_PANEL)

    def test_a_website_fix_is_resolved_to_a_link(self) -> None:
        """A path a customer has to assemble themselves is not a fix."""
        self.assertIn("shs_const.website_url(", CONFIG_PANEL)
        self.assertIn('WEBSITE_ORIGIN_BY_ENVIRONMENT', CONST)

    def test_every_attention_item_states_where_its_fix_lives(self) -> None:
        for call in COORDINATOR.split("self._set_attention(")[1:]:
            if call.startswith('ISSUE_BATTERY_CONTROL, **value)'):
                from shs_core.device_controls import battery_setup_attention
                value = battery_setup_attention({'battery_control_enabled':True},included=True)
                self.assertEqual(value['fix']['kind'],'fields')
                self.assertTrue(value['fix']['fields'])
                continue
            body = call[: call.index("\n        )")]
            with self.subTest(item=body.split(",", 1)[0].strip()):
                # Either a literal, or one resolved from a table that this
                # file separately proves covers every case it can be asked for.
                self.assertRegex(body, r"fix=(\{|dict\(fix\))")


    def test_a_banner_exists_for_every_kind_of_gap(self) -> None:
        """A remedy with no banner would fall back to the wrong instruction."""
        table = COORDINATOR[COORDINATOR.index("PLANNING_BANNER_BY_REMEDY") :]
        table = table[: table.index("\n}")]
        for remedy in ("REMEDY_SETTING", "REMEDY_WAITING", "REMEDY_DEFECT"):
            with self.subTest(remedy=remedy):
                self.assertIn(f"{remedy}: (", table)

    def test_only_an_actionable_gap_sends_the_reader_to_a_tab(self) -> None:
        """The reported bug: "Go to Energy inputs" for a shortfall of history.

        A button that names a page promises a field on it. Where no setting can
        answer the gap, the banner has to carry no destination at all.
        """
        table = COORDINATOR[COORDINATOR.index("PLANNING_BANNER_BY_REMEDY") :]
        table = table[: table.index("\n}")]
        setting, rest = table.split("REMEDY_WAITING", 1)
        self.assertIn('"kind": "diagnostics"', setting)
        self.assertNotIn('"kind": "panel"', setting)
        self.assertNotIn('"kind": "panel"', rest)
        self.assertEqual(rest.count('{"kind": "none"}'), 2)


    def test_learning_stays_diagnostic_but_comparison_failure_needs_attention(self):
        from shs_core.planning_warnings import planning_warning, warning_attention, merge_warnings
        warning=planning_warning('profile_estimated','base','Sparse history','Planning uses an estimate')
        self.assertEqual(warning_attention([warning]), [])
        self.assertEqual(merge_warnings([warning]), [warning])
        pool=planning_warning('pool_model_quality','pool','limited_idle_observations, limited_response_observations','Learning continues')
        self.assertEqual(warning_attention([pool]), [])
        failure=planning_warning('baseline_unavailable','comparison','Comparison failed','Savings unavailable')
        item=warning_attention([warning, failure])[0]
        self.assertEqual(item['fix']['kind'],'diagnostics')
        self.assertIn('Comparison failed', item['detail'])
        self.assertNotIn('execution_blocked',item)

    def test_a_vacation_the_household_set_is_said_by_the_plan_and_never_raised(self):
        from shs_core.planning_warnings import planning_warning, warning_attention, merge_warnings
        notes=[planning_warning('vacation_mode','home','Vacation mode until 28 Dec, 18:00: Hall is held in Off mode.','Each room is warmed again in time.'),
               planning_warning('vacation_hot_water','boiler','Boiler: off for the vacation.','The daily allowance is suspended.')]
        self.assertEqual(warning_attention(notes), [])
        self.assertEqual(merge_warnings(notes), sorted(notes, key=lambda note: note['scope']))
        # A vacation that could not be read is still something to act on.
        unreadable=planning_warning('vacation_unreadable','home','Vacation mode could not be read.','Planned as if none were set.')
        self.assertEqual([item['key'] for item in warning_attention([*notes, unreadable])], ['planning-warning:home:vacation_unreadable'])

    def test_an_attention_item_is_built_from_persisted_state(self) -> None:
        """State that only a device exchange fills is empty on every restart.

        The unplanned-service warning names the meter a customer has to change,
        which it read from an instance attribute set during the device
        exchange. The optimisation push can run first, so the first warning of
        a session announced that no meter was classified for the service at all
        — about a home that has one. The persisted configuration is already an
        argument to the snapshot builder; nothing needed caching.
        """
        call = COORDINATOR[
            COORDINATOR.index("self.optimisation_unplanned_services = unplanned_services(") :
        ]
        call = call[: call.index("\n        )")]
        self.assertIn('stored.get("optimisation_device_configuration"', call)
        self.assertNotIn(
            "self.device_configuration",
            COORDINATOR,
            "read the persisted exchange rather than caching it on the coordinator",
        )


if __name__ == "__main__":
    unittest.main()
