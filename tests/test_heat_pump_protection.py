"""No fault may start a heat pump again and again (docs/heat-pump-protection.md).

Synthetic devices and readings. User requirement, 16 December 2026.
"""
from datetime import datetime, timedelta, timezone
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import Mock

import test_device_gateway as gateway
import test_heat_pump_modes as modes
from test_control_continuity import later
from shs_core import heat_pump_protection as protection
from shs_core.device_ownership import DeviceOwnership
from shs_core.device_port import device_intent
from shs_core.heating_overrides import active_heating, heating_binding, heating_room
from shs_core.operational_attention import execution_issue

OWNER = modes.OWNER
NOW = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)


def minutes(value):
    return NOW + timedelta(minutes=value)


class BreakerTests(TestCase):
    def setUp(self):
        self.record = {}

    def start(self, at):
        """One start and stop; False when the breaker withheld it."""
        try:
            protection.check_start(self.record, minutes(at))
        except protection.HeatPumpProtected as held:
            self.held = held
            return False
        protection.note_start(self.record, minutes(at))
        protection.note_stop(self.record)
        return True

    def test_the_fourth_start_within_an_hour_is_withheld(self):
        self.assertEqual([self.start(at) for at in (0, 10, 20, 30)], [True, True, True, False])
        self.assertTrue(self.held.tripped_now)
        self.assertFalse(self.start(31))
        self.assertFalse(self.held.tripped_now, 'One trip is one event')

    def test_starts_spread_over_more_than_an_hour_are_normal(self):
        self.assertTrue(all(self.start(at) for at in range(0, 24 * 60, 21)))

    def test_it_tests_one_start_after_an_hour_and_trips_again_at_once_if_the_fault_remains(self):
        for at in (0, .2, .4, .6):
            self.start(at)
        self.assertFalse(self.start(59))
        self.assertTrue(self.start(61))
        self.assertFalse(self.start(61.2))
        self.assertTrue(self.held.tripped_now)
        self.assertIn('started it once', protection.explain(self.held.row))

    def test_a_persistent_fault_is_limited_to_one_start_an_hour(self):
        started = sum(self.start(at / 6) for at in range(0, 24 * 60 * 6))  # Every ten seconds for a day.
        self.assertLessEqual(started, 3 + 24)

    def test_it_returns_to_normal_after_an_hour_without_another_trip(self):
        for at in (0, .2, .4, .6):
            self.start(at)
        self.assertTrue(self.start(61))
        self.assertTrue(self.start(122))
        self.assertNotIn('retry_at', self.record[protection.ROW])
        self.assertTrue(self.start(130))
        self.assertTrue(self.start(140))
        self.assertFalse(self.start(150))

    def test_repeating_a_start_that_is_still_landing_is_the_same_start(self):
        for seconds in (0, 10, 20, 40, 80):
            at = NOW + timedelta(seconds=seconds)
            protection.check_start(self.record, at)
            protection.note_start(self.record, at)
        self.assertEqual(len(self.record[protection.ROW]['starts']), 1)

    def test_every_heat_pump_is_covered_and_nothing_else(self):
        covered = protection.is_heat_pump
        self.assertTrue(covered('device:aircon', {'category':'heating', 'load_type':'inverter'}))
        self.assertTrue(covered('device:water', {'category':'hot_water', 'load_type':'inverter'}))
        self.assertTrue(covered('pool', {'load_type':'variable_full_load'}))
        self.assertTrue(covered('pool', None))
        for load_type in ('duty_cycle', 'fixed_full_load', 'variable_full_load', None):
            self.assertFalse(covered('device:heater', {'category':'heating', 'load_type':load_type}))
        self.assertFalse(covered('ev', {'category':'ev_charging', 'load_type':'inverter'}))
        self.assertFalse(covered('device:unknown', None))


class RoomHeatPumpTests(IsolatedAsyncioTestCase):
    asyncSetUp = modes.HeatPumpModeTests.asyncSetUp
    intent = modes.HeatPumpModeTests.intent
    configure = modes.HeatPumpModeTests.configure
    apply = modes.HeatPumpModeTests.apply
    heat = modes.HeatPumpModeTests.heat

    async def flap(self, count):
        """Turn the run off and on as a faulty decision would."""
        results = []
        for _ in range(count):
            self.heat(True)
            results.append(await self.apply())
            self.heat(False)
            self.assertIsNone((await self.apply())['error'])
        return results

    async def trip(self):
        self.native = self.configure(mode='off', heating=True, room_c=21)
        self.physical.heat_pump_protection_tripped = Mock()
        await self.flap(3)
        self.calls.clear()
        self.heat(True)
        return await self.apply()

    async def test_flapping_is_stopped_whatever_decided_it(self):
        held = await self.trip()
        self.assertIsNone(held['error'], held)
        self.assertEqual((self.calls, self.native.state), ([], 'off'))
        self.assertEqual(held['result']['state'], 'fault')
        self.assertTrue(held['result']['needs_attention'])
        self.assertFalse(held['reservation_required'], 'A withheld start claims no power')
        self.assertIn('heat_pump_protection', [row['name'] for row in held['deadlines']])
        self.physical.heat_pump_protection_tripped.assert_called_once()
        for _ in range(5):
            await self.apply()
        self.assertFalse(self.calls)
        self.physical.heat_pump_protection_tripped.assert_called_once()

    async def test_the_status_says_what_happened(self):
        held = (await self.trip())['result']
        self.assertIn('started it 3 times within an hour', held['reason'])
        issue = execution_issue(OWNER, held, title='heat pump protection is on')
        self.assertIn('Verification and back to Controlling', issue['next_step'])

    async def test_a_restart_does_not_clear_the_trip(self):
        await self.trip()
        reloaded = DeviceOwnership(self.store)
        await reloaded.load()
        self.assertIsNotNone(protection.withheld_until(reloaded.records[OWNER], datetime.now(timezone.utc)))
        self.physical.ownership = reloaded
        await self.apply()
        self.assertFalse(self.calls)

    async def test_verification_and_back_clears_it(self):
        await self.trip()
        self.options['device_modes']['heater'] = 'control_verification'
        await self.physical.abandon_verification(self.options)
        self.assertNotIn(OWNER, self.physical.ownership.records)
        self.options['device_modes']['heater'] = 'controlling'
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual(self.native.state, 'heat')

    async def test_one_start_is_tried_after_an_hour(self):
        await self.trip()
        later(self, 61)
        self.assertIsNone((await self.apply())['error'])
        self.assertEqual((self.calls, self.native.state), (['set_hvac_mode'], 'heat'))

    async def test_a_tripped_heat_pump_can_always_be_stopped(self):
        await self.trip()
        self.native.state = 'heat'  # Switched on by hand, within the settling time.
        self.heat(False)
        await self.apply()
        self.assertEqual(self.native.state, 'off')

    async def test_a_room_override_cannot_go_around_it(self):
        await self.trip()
        room = heating_room(self.options, OWNER)
        await self.book.change(dict(owner=room, field='target', value=24), self.options,
                               ({OWNER:heating_binding(self.options, OWNER)}, 5, 35), {OWNER})
        row = active_heating(self.book.value, self.options, OWNER, self.clock)
        request = device_intent(OWNER, 'heat', self.plan, self.slot, configuration_revision=1, policy_revision=1, heating=row)
        result = await self.physical.perform({**request, 'headroom_reserved': True})
        self.assertFalse(self.calls, result)
        self.assertEqual(self.native.state, 'off')
        self.assertEqual(result['result']['state'], 'fault', result)

    async def test_an_explicit_handover_is_neither_blocked_nor_counted(self):
        self.native = self.configure(mode='heat', heating=True, room_c=21)
        self.physical.heat_pump_protection_tripped = Mock()
        await self.flap(4)
        self.assertEqual(self.native.state, 'off')
        starts = len(self.physical.ownership.records[OWNER][protection.ROW]['starts'])
        self.assertEqual(starts, 3)
        await self.physical.perform(self.intent('release'))
        self.assertEqual(self.native.state, 'heat', 'Captured in Heat, so handed back in Heat')

    async def test_resistive_thermostats_are_not_limited(self):
        self.configure(mode='heat', heating=True, load_type='duty_cycle')
        await self.flap(6)
        self.assertNotIn(protection.ROW, self.physical.ownership.records.get(OWNER, {}))


class PoolHeatPumpTests(IsolatedAsyncioTestCase):
    asyncSetUp = gateway.PhysicalGatewayTests.asyncSetUp

    async def test_the_pool_heater_is_protected(self):
        tripped = self.gateway.heat_pump_protection_tripped = Mock()
        pool = self.states['switch.pool']
        async def run(on):
            self.sequence = getattr(self, 'sequence', 0) + 1
            value = gateway.PhysicalGatewayTests.request(self, pool_permitted=on, heating_w=2000 if on else 0)
            return await self.gateway.perform({**value, 'request_id':f'pool-{self.sequence}'})
        for _ in range(3):
            self.assertEqual((await run(True))['result']['state'], 'scheduled')
            self.assertEqual(pool.state, 'on')
            await run(False)
            self.assertEqual(pool.state, 'off')
        held = await run(True)
        self.assertIsNone(held['error'], held)
        self.assertEqual((pool.state, held['result']['state'], held['result']['requested_switch_state']), ('off', 'fault', 'off'))
        tripped.assert_called_once()
