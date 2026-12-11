"""A car charging change made outside SHS starts the car's device override.

User requirement, 20 November 2026: a car cannot be unplugged while it is
charging, so SHS must not switch an outside stop straight back on. Since
11 December 2026 any change made outside SHS starts the device override (60
minutes) in place of the one-minute pause; what counts as an outside stop is
unchanged. See docs/control-continuity.md.
"""
from datetime import datetime, timedelta, timezone
import unittest

import test_controller as fixtures
from test_controller import State
from test_control_continuity import Continuity, later


def car_reports(value):
    """A poll from the car, later than any call SHS made (tests move SHS's clock on)."""
    state = State(value)
    state.last_reported = state.last_updated = datetime.now(timezone.utc) + timedelta(hours=3)
    return state


class OutsideStopTests(Continuity):
    """Car reports are fresh State objects; an in-call state change is an echo."""

    def setUp(self):
        super().setUp()
        self.options['device_modes']['$ev'] = 'controlling'

    async def charging(self):
        await self.controller.async_start()
        self.assertEqual(self.calls, [('number.current', 10), ('switch.charge', 'on')])
        # The car reports charging after SHS's call returned (not just an echo).
        self.states['switch.charge'] = car_reports('on')
        await self.controller.async_tick()
        self.calls.clear()

    def status(self, controller=None):
        return (controller or self.controller).status['ev']

    async def test_an_outside_stop_starts_the_cars_override(self):
        await self.charging()
        self.states['switch.charge'] = State('off')
        await self.controller.async_tick()
        self.assertEqual(self.calls, [], 'the stop is not switched back')
        self.assertEqual(self.status()['state'], 'manual', self.status())
        self.assertEqual(self.status()['decision']['reason'], 'changed outside SHS')
        self.assertEqual(self.status()['manual_override']['changed'], {'switch.charge': 'off'})
        self.assertNotIn('ev', self.controller.ownership.overrides)
        self.assertIn('ev', self.controller.ownership.records, 'an override is not a release')

        later(self, 30)
        await self.controller.async_tick()
        self.assertEqual(self.calls, [])

        later(self, 61)
        await self.controller.async_tick()
        self.assertEqual(self.calls, [('switch.charge', 'on')], 'still connected, so the plan resumes')
        self.assertEqual(self.status()['state'], 'commanded', self.status())
        self.assertNotIn('manual_override', self.controller.ownership.records['ev'])

    async def test_each_further_outside_stop_starts_the_override_again(self):
        await self.charging()
        self.states['switch.charge'] = State('off')
        await self.controller.async_tick()
        later(self, 61)
        await self.controller.async_tick()
        self.assertEqual(self.calls, [('switch.charge', 'on')])
        self.states['switch.charge'] = car_reports('on')
        await self.controller.async_tick()
        self.calls.clear()

        self.states['switch.charge'] = State('off')
        await self.controller.async_tick()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.status()['decision']['reason'], 'changed outside SHS')

    async def test_unplugging_during_the_override_stops_without_resuming(self):
        await self.charging()
        self.states['switch.charge'] = State('off')
        await self.controller.async_tick()
        self.states['binary_sensor.connected'] = State('off')
        later(self, 61)
        await self.controller.async_tick()
        self.assertNotIn(('switch.charge', 'on'), self.calls)
        self.assertEqual(self.status()['state'], 'stopped')
        self.assertNotIn('manual_override', self.controller.ownership.records['ev'])

    async def test_charging_switched_on_outside_shs_starts_the_override(self):
        await self.charging()
        self.slot['ev_target_current_a'] = 0
        await self.controller.async_tick()
        self.assertEqual(self.calls, [('switch.charge', 'off')])
        self.calls.clear()
        later(self, 2)
        self.states['switch.charge'] = car_reports('on')  # Started in the car's app.
        await self.controller.async_tick()
        self.assertEqual(self.calls, [], 'the start is not switched back')
        self.assertEqual(self.status()['manual_override']['changed'], {'switch.charge': 'on'})
        later(self, 63)
        await self.controller.async_tick()
        self.assertEqual(self.calls, [('switch.charge', 'off')], 'the off slot resumes after the override')

    async def test_an_echo_of_shs_switching_on_is_not_the_car_charging(self):
        await self.controller.async_start()
        # Tessie echoed "on" during the call, then polled the car still stopped.
        self.states['switch.charge'] = State('off')
        await self.controller.async_tick()
        self.assertNotIn('manual_override', self.controller.ownership.records['ev'])
        self.assertNotEqual(self.status()['decision'].get('reason'), 'changed outside SHS')

    async def test_a_switch_still_reporting_off_after_shs_switched_it_on_is_not_an_outside_stop(self):
        await self.controller.async_start()
        self.assertEqual(self.calls, [('number.current', 10), ('switch.charge', 'on')])
        # Tessie has not reported the command yet.
        self.states['switch.charge'] = State('off')
        await self.controller.async_tick()
        self.assertNotEqual(self.status()['decision'].get('reason'), 'changed outside SHS', self.status())
        self.assertNotIn('manual_override', self.controller.ownership.records['ev'])

    async def test_a_stop_long_after_shs_switched_on_is_outside_even_without_a_fresh_report(self):
        # 20 November 2026: Tessie wrote the switch only when it changed, so
        # "on" was never re-reported and SHS switched an outside stop back on.
        await self.controller.async_start()
        self.assertIn(('switch.charge', 'on'), self.calls)
        self.calls.clear()
        later(self, 1)
        stopped = car_reports('off')
        self.states['switch.charge'] = stopped
        await self.controller.async_tick()
        self.assertEqual(self.calls, [], 'the stop is not switched back')
        self.assertEqual(self.status()['decision']['reason'], 'changed outside SHS')

    async def test_the_override_survives_a_restart(self):
        await self.charging()
        self.states['switch.charge'] = State('off')
        await self.controller.async_tick()
        await self.controller.async_stop()
        controller = self.restarted()
        await controller.async_start()
        self.assertEqual(self.calls, [], 'a restart during the override does not restart charging')
        later(self, 61)
        await controller.async_tick()
        self.assertEqual(self.calls, [('switch.charge', 'on')])

    async def test_an_off_slot_written_by_shs_is_not_an_outside_stop(self):
        await self.charging()
        self.slot['ev_target_current_a'] = 0
        await self.controller.async_tick()
        self.assertEqual(self.calls, [('switch.charge', 'off')])
        self.slot['ev_target_current_a'] = 10
        await self.controller.async_tick()
        self.assertEqual(self.calls[-1], ('switch.charge', 'on'))


if __name__ == '__main__':
    unittest.main()
