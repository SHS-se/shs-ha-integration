import json
from pathlib import Path
import sys
import unittest
from urllib.parse import parse_qs, urlparse

sys.path.append(str(Path(__file__).resolve().parents[1] / "custom_components/shs_energy"))
from shs_core.app_projection import schedule, attention_links


class AppProjectionTests(unittest.TestCase):
    def test_forecast_scopes_remain_distinct_and_do_not_mutate_plan(self):
        plan = json.loads((Path(__file__).parent / "fixtures/schema-9-mixed-mode-plan.json").read_text())["plan"]
        before = json.dumps(plan)
        result = schedule(plan, {"state": "ready"})
        self.assertEqual(result["household"][0]["load_w"], plan["plans"]["priority"]["slots"][0]["load_w"])
        self.assertEqual(result["execution"][0]["load_w"], plan["execution_plan"]["plans"]["priority"]["slots"][0]["load_w"])
        result["household"][0]["device_commands"].clear()
        self.assertEqual(json.dumps(plan), before)
        self.assertIsNone(schedule(plan, {"state": "expired"}))
        self.assertIsNone(schedule(plan, {"state": "invalid"}))

    def test_missing_values_are_gaps_and_unbounded_predictions_preserved(self):
        plan = {"plans": {"priority": {"slots": [{"start": "time", "load_w": 9999999}]}}}
        result = schedule(plan, {"state": "ready"})
        self.assertIsNone(result["household"][0]["battery_soc"])
        self.assertEqual(result["household"][0]["load_w"], 9999999)

    def test_estimated_driving_reaches_the_app_only_where_the_planner_estimated_it(self):
        plan = {"plans": {"priority": {"slots": [{"ev_soc": 0.7, "ev_soc_from_charging": 0.75}, {"ev_soc": 0.7}]}}}
        result = schedule(plan, {"state": "ready"})
        self.assertEqual([slot["ev_soc_from_charging"] for slot in result["household"]], [0.75, None])

    def test_published_temperatures_keep_scope_gaps_and_owner_target(self):
        plan = {"pool": {"water_temperature_c": 25, "stop_temperature_c": 32},
                "resolved_value_stores": [{"key": "pool", "derivation": {"source": "comfort"}}],
                "plans": {"priority": {"slots": [{"pool_temperature_c": 29.4}, {},
                                                  {"pool_temperature_c": 31.2}]}},
                "execution_plan": {"plans": {"priority": {"slots": [{"pool_temperature_c": 28.1}]}}}}
        before = json.dumps(plan)
        result = schedule(plan, {"state": "ready"})
        self.assertEqual(result["temperatures"], [{"key": "pool", "name": "Pool", "target_c": 30}])
        self.assertEqual([slot["temperatures_c"]["pool"] for slot in result["household"]], [29.4, None, 31.2])
        self.assertEqual(result["execution"][0]["temperatures_c"], {"pool": 28.1})
        self.assertEqual(json.dumps(plan), before)
        plan["resolved_value_stores"] = []
        self.assertIsNone(schedule(plan, {"state": "ready"})["temperatures"][0]["target_c"])

    def test_no_temperature_reconstruction_from_initial_state_or_heating(self):
        plan = {"pool": {"water_temperature_c": 25, "stop_temperature_c": 32},
                "plans": {"priority": {"slots": [{"pool_w": 3000}, {}]}}}
        result = schedule(plan, {"state": "ready"})
        self.assertEqual([slot["temperatures_c"]["pool"] for slot in result["household"]], [None, None])
        del plan["pool"]
        self.assertEqual(schedule(plan, {"state": "ready"})["temperatures"], [])

    def test_driven_room_forecasts_reach_the_chart_and_gaps_stay_gaps(self):
        # Synthetic rooms: one driven, one only monitored, one whose owner is driven.
        starts = ["2026-08-20T09:00:00.000Z", "2026-08-20T09:15:00.000Z", "2026-08-20T09:30:00.000Z"]
        zone = lambda key, device, planned: {"key": key, "name": key.title(), "device_keys": [device],
                                             "planned_temperature_c": planned, "comfort_min_c": [19, 19, 19]}
        plan = {"operating_scope": {"modes": {"heater": "controlling", "fan": "monitoring", "$pump": "control_verification"},
                                    "device_owners": {"heater": "heater", "fan": "fan", "split": "$pump"}},
                "thermal_projection": {"initial_at": starts[0], "starts": starts, "zones": [
                    zone("study", "heater", [20.5, 20.25]), zone("attic", "fan", [15, 15, 15]),
                    zone("lounge", "split", [21, float("nan"), 21.5]), "unreadable"]},
                # The plan's intervals name the same instants without milliseconds.
                "plans": {"priority": {"slots": [{"start": "2026-08-20T09:00:00Z"}, {"start": "2026-08-20T09:15:00+00:00"},
                                                 {"start": "2026-08-20T09:30:00Z"}, {"start": "2026-08-20T09:45:00Z"}]}},
                "execution_plan": {"plans": {"priority": {"slots": [{"start": "2026-08-20T09:00:00Z"}]}}}}
        before = json.dumps(plan)
        result = schedule(plan, {"state": "ready"})
        self.assertEqual(result["rooms"], [{"key": "study", "name": "Study", "device_keys": ["heater"]},
                                           {"key": "lounge", "name": "Lounge", "device_keys": ["split"]}])
        self.assertEqual([slot["room_temperatures_c"] for slot in result["household"]], [
            {"study": 20.5, "lounge": 21}, {"study": 20.25, "lounge": None}, {"study": None, "lounge": 21.5},
            {"study": None, "lounge": None}])
        self.assertEqual(result["household"][0]["room_comfort_min_c"], {"study": 19, "lounge": 19})
        # The execution plan published no projection of its own, and none is borrowed.
        self.assertEqual(result["execution"][0]["room_temperatures_c"], {})
        self.assertEqual(json.dumps(plan), before)

    def test_an_unreadable_projection_never_withholds_the_schedule(self):
        slots = {"plans": {"priority": {"slots": [{"start": "2026-08-20T09:00:00Z", "load_w": 400}]}}}
        for projection in ("broken", {"starts": "x", "zones": 5}, {"starts": [None], "zones": [{"key": "a"}]}):
            result = schedule({**slots, "thermal_projection": projection, "operating_scope": "broken"}, {"state": "ready"})
            self.assertEqual(result["rooms"], [])
            self.assertEqual(result["household"][0]["load_w"], 400)

    def test_all_cross_section_targets_keep_exact_editor_identity(self):
        fields = [{"key": key, "scope": "configuration", "message": "Required"} for key in
                  ("battery_power_measurement_entity", "house_consumption_power_entity", "solar_production_power_entity", "grid_power_entity")]
        source = [{"fix": {"fields": fields}}]
        result = attention_links(source, "entry with spaces", "https://test.smarthomesolutions.se")
        self.assertEqual(len(result[0]["fix"]["fields"]), 4)
        for field in result[0]["fix"]["fields"]:
            query = parse_qs(field["url"].split("?",1)[1])
            self.assertEqual(query["field"], [field["key"]])
            self.assertEqual(query["config_entry"], ["entry with spaces"])
        self.assertNotIn("url", source[0]["fix"]["fields"][0])
