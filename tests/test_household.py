"""Execute the household domain through source, storage and projection ports."""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from household_fixture import Rig, cloud_status
from shs_core.api import ShsApiError
from shs_core.household_ports import ConfigurationChanged, HouseholdReadError, HouseholdRefreshError
from shs_core.device_controls import BatteryMeasurementConfigurationError


class HouseholdTests(unittest.IsolatedAsyncioTestCase):
    async def test_pool_snapshot_capture_keeps_metered_energy_through_restart_switch_gap(self):
        rig=Rig(); start=rig.now.replace(minute=0,second=0,microsecond=0)
        captured=start+timedelta(minutes=2)
        model={"key":"heater","statistic_id":"sensor.energy","planning_service":"pool",
               "category":"pool_heating","control_type":"variable_power","planning_role":"controllable"}
        mapping={"heater":{"control_type":"variable_power","actuator_entity_ids":["switch.pool"]}}
        attrs={"unit_of_measurement":"kWh","state_class":"total_increasing"}
        async def history(begin,end,entities,*,with_attributes):
            self.assertEqual(end,captured)
            if with_attributes:
                self.assertEqual(begin,start); self.assertEqual(entities,["sensor.energy"])
                return {"sensor.energy":[(start,"655.535",attrs),(start+timedelta(seconds=30),"655.535",attrs)]}
            return {"switch.pool":[(start,"off",None),(start+timedelta(seconds=20),"unavailable",None),
                                   (start+timedelta(seconds=67),"off",None)]}
        rig.history.states.side_effect=history
        result=await rig.household._pool_capture_history([model],mapping,
            {"heating_running":False,"source_entity_ids":{"water_temperature":"sensor.water"}},captured)
        self.assertFalse(result["heating_history"]["complete"])
        self.assertEqual(result["electrical_history"],{"start":start.isoformat(),"end":captured.isoformat(),
            "counters":[{"device_key":"heater","start_kwh":655.535,"end_kwh":655.535}]})

    async def test_midquarter_replan_subtracts_live_counter_delivery_after_completed_quarters(self):
        from shs_core.planning import build_services
        rig = Rig()
        captured = datetime(2026, 8, 15, 12, 10, tzinfo=timezone.utc)
        start = captured.replace(minute=0)
        rig.states["sensor.boiler_energy"] = SimpleNamespace(state="100.5", attributes={"unit_of_measurement": "kWh"})
        rig.history.statistics.return_value = {"sensor.boiler_energy": [{"start": start - timedelta(minutes=5), "state": 100}]}
        model = {"key": "boiler", "statistic_id": "sensor.boiler_energy", "category": "hot_water",
            "control_type": "permit_inhibit", "planning_role": "controllable", "profile_sample_count": 96,
            "active_power_w": 3000, "forecast_w_by_slot": [0] * 4,
            "inference": {"daily_energy_kwh_by_weekday": {day: 5 for day in range(7)}}}
        partial = await rig.household._boiler_delivered_current_quarter([model], captured)
        self.assertEqual(partial[0]["device_energy_kwh"], {"boiler": .5})
        actuals = [{"start": start.replace(hour=1).isoformat(), "device_energy_kwh": {"boiler": 3}}, *partial]
        services, _, _ = build_services({"device_control_mappings": {"boiler": {
            "control_type": "permit_inhibit", "actuator_entity_ids": ["switch.boiler"]}}},
            [start + timedelta(minutes=15 * i) for i in range(4)], [model],
            read_entity=lambda _: None, local_tz=timezone.utc, device_actuals=actuals)
        self.assertEqual(services[0]["required_kwh"], 1.5)

    async def test_boiler_delivery_today_counts_its_meter_when_quarters_are_late(self):
        from shs_core.planning import build_services
        rig = Rig()
        captured = datetime(2026, 8, 15, 12, 0, 6, tzinfo=timezone.utc)
        midnight = datetime(2026, 8, 15, tzinfo=timezone.utc)
        rig.states["sensor.boiler_energy"] = SimpleNamespace(state="104", attributes={"unit_of_measurement": "kWh"})
        rig.history.statistics.return_value = {"sensor.boiler_energy": [{"start": midnight - timedelta(minutes=5), "state": 100}]}
        model = {"key": "boiler", "statistic_id": "sensor.boiler_energy", "category": "hot_water",
            "control_type": "permit_inhibit", "planning_role": "controllable", "profile_sample_count": 96,
            "active_power_w": 3000, "forecast_w_by_slot": [0] * 4,
            "inference": {"daily_energy_kwh_by_weekday": {day: 5 for day in range(7)}}}
        today = await rig.household._boiler_delivered_today([model], captured, timezone.utc)
        self.assertEqual(today, {midnight.date(): {"boiler": 4}})
        # The 11:45 quarter and the elapsed seconds since 12:00 have not arrived
        # as quarters; the counter already includes them.
        quarters = [{"start": midnight.replace(hour=1).isoformat(), "device_energy_kwh": {"boiler": 3}}]
        horizon = [captured.replace(second=0) + timedelta(minutes=15 * i) for i in range(4)]
        plan = lambda counter: build_services({"device_control_mappings": {"boiler": {
            "control_type": "permit_inhibit", "actuator_entity_ids": ["switch.boiler"]}}},
            horizon, [model], read_entity=lambda _: None, local_tz=timezone.utc,
            device_actuals=quarters, counter_delivered=counter)[0][0]["required_kwh"]
        self.assertEqual(plan(None), 2)
        self.assertEqual(plan(today), 1)
        # A meter that reset since midnight is left out; the quarter sum stands.
        rig.states["sensor.boiler_energy"] = SimpleNamespace(state="0.5", attributes={"unit_of_measurement": "kWh"})
        self.assertEqual(await rig.household._boiler_delivered_today([model], captured, timezone.utc), {})

    async def test_boiler_rating_uses_median_recorder_peaks_in_watts(self):
        rig = Rig()
        rig.history.statistics.return_value = {"sensor.boiler_power": [
            {"max": value} for value in [0, 200, 3040, 3060, 3080, 4500, None]]}
        device = {"key": "boiler", "category": "hot_water", "control_type": "permit_inhibit"}
        result = await rig.household._boiler_running_power_w([device],
            {"boiler": {"power": "sensor.boiler_power"}}, rig.now - timedelta(days=10), rig.now)
        self.assertEqual(result, {"boiler": 3070})
        self.assertEqual(rig.history.statistics.call_args.args[3:], ("hour", {"power": "W"}, {"max"}))

    async def test_cold_start_keeps_unrepresented_running_device_demand_in_residual(self):
        rig = Rig(options={"house_consumption_power_entity": "sensor.house"})
        rig.states["sensor.house"] = SimpleNamespace(state="3500", attributes={"unit_of_measurement": "W"})
        rig.household._mapped_power_w = lambda _: 3000
        model = {"key": "boiler", "active_power_w": 3000, "profile_sample_count": 0,
                 "forecast_w_by_slot": [0] * 96}
        mapping = {"boiler": {"power": "sensor.boiler_power"}}
        self.assertEqual(rig.household._current_base_load_w([model], mapping), 3500)
        model["forecast_w_by_slot"] = [500] * 96
        self.assertEqual(rig.household._current_base_load_w([model], mapping), 3000)


    async def test_missing_boiler_power_attention_targets_its_sensor_editor(self):
        rig = Rig()
        h = rig.household
        h.optimisation_degraded_devices = [{"key": "boiler", "statistic_id": "sensor.boiler_energy",
            "name": "Water boiler", "reason": "needs a measured heating cycle",
            "status": "quiet"}]
        h._sync_degraded_group("boiler_power", "quiet", "Power", "Check boiler power sensor")
        field = h.attention_items[0]["fix"]["fields"][0]
        self.assertEqual(field["key"], "power")
        self.assertEqual(field["device_key"], "sensor.boiler_energy")

    async def test_dormant_construction_restore_and_first_status_failure_have_no_jobs(self):
        rig = Rig(stored={'optimisation_plan': {'plan_id': 'retained'}})
        h = rig.household
        self.assertFalse(hasattr(h, 'hass'))
        self.assertFalse(hasattr(h, 'entry'))
        rig.client.status.assert_not_awaited()
        await h.async_restore_plan()
        self.assertEqual(h.optimisation_plan, {'plan_id': 'retained'})
        self.assertEqual(rig.spawned, [])
        self.assertEqual(rig.published, [])
        rig.client.status.side_effect = ShsApiError('offline')
        with self.assertRaisesRegex(HouseholdRefreshError, 'offline'):
            await h.async_request_refresh()
        self.assertEqual(h.optimisation_plan, {'plan_id': 'retained'})
        self.assertEqual(rig.records.saved, {'optimisation_plan': {'plan_id': 'retained'}})

    async def test_status_and_repairs_publish_once_and_cached_status_survives_outage(self):
        rig = Rig()
        h = rig.household
        controls, battery = [], []
        h.async_add_control_listener(lambda: controls.append(True))
        h.async_add_battery_listener(lambda: battery.append(True))
        await h.async_request_refresh()
        self.assertEqual(len(rig.published), 1)
        self.assertEqual(controls, [True])
        self.assertEqual(battery, [])
        self.assertTrue(any(item['key'] == 'subscription_inactive' for item in h.attention_items))
        previous = h.data
        rig.client.status.side_effect = ShsApiError('offline')
        await h.async_request_refresh()
        self.assertIs(h.data, previous)
        self.assertEqual(h.last_connection_error, 'offline')
        h._sync_subscription_issue(True)
        self.assertEqual([item['key'] for item in h.attention_items], ['pipeline:cloud_status'])
        self.assertEqual(rig.repairs[-1], ('subscription_inactive', None, {}))
        rig.client.status.side_effect = None
        await h.async_request_refresh()
        self.assertFalse(any(item['key']=='pipeline:cloud_status' for item in h.attention_items))

    async def test_energy_statistics_stay_utc_half_open_and_use_existing_change_rules(self):
        rig = Rig()
        start = rig.now
        end = start + timedelta(hours=1)
        rig.history.statistics.return_value = {'sensor.energy': [
            {'start': start.timestamp(), 'change': 1.2},
            {'start': start + timedelta(minutes=15), 'change': -4},
            {'start': end, 'change': 99},
            {'start': start + timedelta(minutes=30), 'change': None},
        ]}
        self.assertEqual(await rig.household._statistics_changes(['sensor.energy'], start, end, 'hour'),
                         {'sensor.energy': [(start, 1.2)]})
        # One period before the window and each period's last reading: a change
        # Recorder synthesised from a counter that went backwards is not energy.
        rig.history.statistics.assert_awaited_once_with(
            start - timedelta(hours=1), end, {'sensor.energy'}, 'hour', {'energy': 'kWh'}, {'change', 'state'})
        self.assertEqual(await rig.household._statistics_changes([], start, end, 'hour'), {})
        self.assertEqual(rig.history.statistics.await_count, 1)

    async def test_local_midnight_tracks_dst_and_daily_groups_use_home_timezone(self):
        for day, expected_hours in ((datetime(2026, 3, 29, 10, tzinfo=timezone.utc), 23),
                                    (datetime(2026, 10, 25, 10, tzinfo=timezone.utc), 25)):
            rig = Rig(now=day)
            start = rig.household.local_midnight()
            end = start + timedelta(days=1)
            self.assertEqual((end.astimezone(timezone.utc)-start.astimezone(timezone.utc)).total_seconds()/3600, expected_hours)
            rig.history.statistics.return_value = {'sensor.energy': [{'start': start.timestamp(), 'change': 2}]}
            values = await rig.household._daily_changes(['sensor.energy'], start, end)
            self.assertEqual(values, {day.date().isoformat(): {'sensor.energy': 2}})

    async def test_weather_is_read_via_forecast_port_and_resampled_without_effects(self):
        rig = Rig()
        horizon = [rig.now, rig.now+timedelta(minutes=15)]
        rig.history.hourly_forecast.return_value = [
            {'datetime': rig.now.isoformat(), 'temperature': 10},
            {'datetime': (rig.now+timedelta(hours=1)).isoformat(), 'temperature': 14},
        ]
        values, source = await rig.household._outdoor_forecast({'weather_forecast_entity': 'weather.home'}, horizon)
        self.assertEqual(source, 'weather.home')
        self.assertEqual(values, dict(zip(horizon, [10, 11])))
        rig.history.hourly_forecast.side_effect = HouseholdReadError('source unavailable')
        self.assertEqual(await rig.household._outdoor_forecast({'weather_forecast_entity': 'weather.home'}, horizon), ({}, None))
        self.assertFalse(rig.published)

    async def test_missing_battery_measurements_enumerate_corrections_before_history_io(self):
        rig = Rig()
        with self.assertRaises(BatteryMeasurementConfigurationError) as error:
            await rig.household.async_battery_loss_statistics({})
        self.assertEqual(len(error.exception.fix['fields']), 4)
        rig.history.statistics.assert_not_awaited()

    async def test_the_app_does_not_depend_on_the_website_naming_a_devices_meter(self):
        """Synthetic device. User requirement, 15 December 2026: the website does not need the meter's entity ID."""
        rig = Rig()
        h = rig.household
        key = 'sensor.synthetic_heater_energy'
        device = {'key': key, 'statistic_id': key, 'name': 'Office heater', 'category': 'heating',
                  'active_power_w': None, 'profile_sample_count': 0, 'inference': {}}
        choice = {'key': key, 'name': 'Office heater', 'category': 'heating', 'load_type': 'duty_cycle',
                  'planning_role': 'base_load', 'planning_choice_at': None, 'control_type': None}
        home = {'battery': {'included': False}}
        for echoed in (choice, {**choice, 'statistic_id': 'sensor.synthetic_some_other_label'}):
            stored = {}
            await h._record_device_exchange(stored, [device], {'device_configuration': [echoed], 'home_configuration': home})
            self.assertEqual(stored['optimisation_device_configuration'][key]['statistic_id'], key)
            self.assertEqual(stored['optimisation_device_configuration'][key]['name'], 'Office heater')
        await h._store.async_save(stored)
        self.assertEqual(await h.async_known_device_keys(), {key})

    async def test_admission_is_awaited_before_configuration_becomes_acknowledged(self):
        rig = Rig(options={'device_modes': {'$battery': 'controlling'},
                           'mode_admissions': {'$battery': 'obsolete'}})
        h = rig.household
        # Excluding a previously admitted battery revokes that admission.
        response = {'device_configuration': [], 'home_configuration': {'battery': {'included': False}}}
        entered, release = asyncio.Event(), asyncio.Event()
        original_admit = h.ports.admit
        async def paused_admit(expected, updated):
            entered.set()
            await release.wait()
            await original_admit(expected, updated)
        h.ports = replace(h.ports, admit=paused_admit)
        stored = {}
        task = asyncio.create_task(h._record_device_exchange(stored, [], response))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            self.assertNotIn('optimisation_device_configuration', stored)
            rig.options['rooms'] = {'new': {}}
            release.set()
            with self.assertRaises(ConfigurationChanged):
                await task
            self.assertNotIn('optimisation_device_configuration', stored)
            self.assertEqual(rig.options['rooms'], {'new': {}})
        finally:
            release.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_real_household_reopens_persisted_battery_runtime_through_observation_port(self):
        from copy import deepcopy
        from test_battery_runtime import Rig as BatteryRig
        source = BatteryRig('control_verification')
        await source.start()
        await source.advance()
        await source.runtime.close()
        restored = BatteryRig('control_verification')
        restored.now = source.now
        restored.rows = deepcopy(source.rows)
        restored.runtime.store = source.store
        household = Rig(options=restored.options).household
        household.ports = replace(household.ports, battery_report=lambda entity: deepcopy(restored.rows.get(entity)))
        household.battery_writer = restored.fence
        household.async_battery_native_readback = restored.coordinator.async_battery_native_readback
        restored.runtime.coordinator = household
        try:
            await restored.fence.open()
            await restored.runtime.open()
            self.assertIsNotNone(restored.runtime.host)
            await asyncio.wait_for(restored.runtime.host.idle(), 2)
            self.assertEqual(restored.runtime.host.state.execution.account.contract.id,
                             source.store.session.account.contract.id)
            self.assertEqual(restored.calls, [])
        finally:
            await restored.runtime.close()


class IncompleteSetupTests(unittest.IsolatedAsyncioTestCase):
    """8 Nov: one pool member's incomplete setup stopped the plan for the whole home."""

    def test_an_incomplete_planned_device_is_a_warning_not_a_failure(self):
        from shs_core.household import incomplete_setup_warnings
        devices = [
            {"key": "pump", "name": "Pool pump", "mapping_status": "invalid", "mapping_error": "number control entity is required"},
            {"key": "heater", "name": "Pool heater", "mapping_status": "ready"},
            {"key": "lamp", "name": "Lamp", "mapping_status": "not_configured"},
        ]
        requested = {"pump": {"planning_role": "controllable"}, "heater": {"planning_role": "controllable"},
                     "lamp": {"planning_role": "base_load"}}
        warnings = incomplete_setup_warnings(devices, requested)
        self.assertEqual([(w["code"], w["scope"]) for w in warnings], [("device_setup_incomplete", "pump")])
        self.assertIn("number control entity is required", warnings[0]["message"])
        self.assertIn("rest of the home is planned", warnings[0]["consequence"])

    async def test_the_snapshot_continues_past_an_incomplete_device(self):
        from unittest.mock import patch
        rig = Rig()
        devices = [{"key": "pump", "name": "Pool pump", "category": "pool_heating", "mapping_status": "invalid"}]
        stored = {"optimisation_device_configuration": {"pump": {"planning_role": "controllable"}}}

        class Reached(Exception):
            pass

        def reached(*_args, **_kwargs):
            raise Reached()
        with patch("shs_core.operating_modes.planning_devices", reached):
            with self.assertRaises(Reached):
                await rig.household._build_optimisation_snapshot({"planning_mode": "live"}, {}, [], stored, devices)
