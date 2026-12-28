"""Safety alerts reach every chosen phone once, however long that takes (docs/notifications.md)."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest import IsolatedAsyncioTestCase

from types import SimpleNamespace

import test_gateway_metadata as metadata
from test_controller import Store
from shs_core.configuration_schema import OPTION_FIELDS, normalise_field_value
from shs_core.native_configuration import native_options
from shs_core.notifications import Notifications, phones

PHONES = ['notify.one', 'notify.two']


class NotificationTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clock = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
        self.store, self.phones, self.unreachable = Store(), list(PHONES), set()
        self.shown, self.pushed = [], []
        self.alerts = self.build()

    def build(self):
        async def show(key, title, message):
            self.shown.append((key, title, message))

        async def push(entity, title, message):
            if entity in self.unreachable:
                raise RuntimeError('push service unavailable')
            self.pushed.append((entity, title, message))
        return Notifications(self.store, targets=lambda kind:self.phones, show=show, push=push, now=lambda:self.clock)

    async def post(self, identity='trip-1'):
        return await self.alerts.post('heat_pump_protection', identity, 'heat_pump_x', 'Title', 'Message')

    async def test_an_alert_is_shown_and_pushed_to_every_phone_once(self):
        self.assertTrue(await self.post())
        self.assertIsNone(await self.alerts.deliver())
        self.assertFalse(await self.post(), 'The same event is not announced twice')
        await self.alerts.deliver()
        self.assertEqual(self.shown, [('heat_pump_x', 'Title', 'Message')])
        self.assertEqual([row[0] for row in self.pushed], PHONES)
        self.assertTrue(await self.post('trip-2'), 'A later trip is a new event')

    async def test_without_a_phone_it_is_still_shown(self):
        self.phones = []
        await self.post()
        await self.alerts.deliver()
        self.assertEqual((len(self.shown), self.pushed), (1, []))

    async def test_only_the_phone_that_failed_is_retried_and_a_restart_keeps_it(self):
        self.unreachable = {'notify.two'}
        await self.post()
        waits = []
        for _ in range(4):
            waits.append(await self.alerts.deliver())
            self.clock += timedelta(seconds=waits[-1])
        self.assertEqual(waits, [60, 300, 900, 900])
        self.alerts = self.build()
        await self.alerts.load()
        self.unreachable = set()
        self.assertIsNone(await self.alerts.deliver())
        self.assertEqual([row[0] for row in self.pushed], PHONES)
        self.assertEqual(len(self.shown), 1)

    async def test_it_gives_up_after_a_day(self):
        self.unreachable = set(PHONES)
        await self.post()
        await self.alerts.deliver()
        self.clock += timedelta(hours=24)
        with self.assertLogs('shs_core.notifications', 'ERROR'):
            self.assertIsNone(await self.alerts.deliver())

    async def test_the_background_task_sends_at_once_and_stops(self):
        task = asyncio.create_task(self.alerts.run())
        await asyncio.sleep(0)
        await self.post()
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertEqual(len(self.pushed), 2)
        self.alerts.close()
        await asyncio.wait_for(task, 1)

    async def test_a_notice_that_is_no_longer_useful_is_dropped(self):
        self.unreachable = {'notify.one'}
        await self.alerts.post('car_plug', 'car-1', 'car_plug', 'Title', 'Message',
                               until=self.clock + timedelta(minutes=3), shown=False)
        self.assertEqual(await self.alerts.deliver(), 60)
        self.assertEqual((self.shown, [row[0] for row in self.pushed]), ([], ['notify.two']))
        self.unreachable, self.clock = set(), self.clock + timedelta(minutes=3)
        with self.assertLogs('shs_core.notifications', 'WARNING'):
            self.assertIsNone(await self.alerts.deliver())
        self.assertEqual(len(self.pushed), 1)

    async def test_each_notification_has_its_own_phones(self):
        kinds = [key for key in OPTION_FIELDS if key.startswith('notify_')]
        self.assertEqual(kinds, ['notify_phones_heat_pump_protection', 'notify_phones_car_plug',
                                 'notify_phones_planning_failed'])
        read = lambda entity:{'state':'unknown', 'attributes':{}} if entity in (*PHONES, 'light.lamp') else None
        for key in kinds:
            field = OPTION_FIELDS[key]
            self.assertEqual(normalise_field_value(read, field, PHONES, context='Settings'), PHONES)
            self.assertIsNone(normalise_field_value(read, field, [], context='Settings'))
            with self.assertRaises(ValueError):
                normalise_field_value(read, field, ['light.lamp'], context='Settings')
        options = {'notify_phones_heat_pump_protection':['notify.one'], 'notify_phones_car_plug':None}
        self.assertEqual(native_options({**options, 'other':1}), options)
        self.assertEqual(phones(options, 'heat_pump_protection'), ['notify.one'])
        self.assertEqual(phones(options, 'car_plug'), [])
        self.assertEqual(phones({}, 'car_plug'), [], 'No phone gets anything until it is chosen')


class HeatPumpAlertTests(IsolatedAsyncioTestCase):
    asyncSetUp = metadata.MetadataTests.asyncSetUp

    async def test_a_trip_becomes_one_alert_in_the_households_words_and_time(self):
        shown, asked = [], []
        async def show(*alert):
            shown.append(alert)
        alerts = self.service.notifications = Notifications(Store(), targets=lambda kind:asked.append(kind) or [], show=show, push=None)
        self.hass.config.time_zone = 'Europe/Stockholm'
        self.source.entry.runtime_data = SimpleNamespace(catalogue={'devices':[
            {'name':'Study aircon', 'permission':{'controller_id':'device:aircon'}}]})
        row = {'tripped_at':'2026-01-05T12:00:00+00:00', 'retry_at':'2026-01-05T13:00:00+00:00', 'tripped_starts':3}
        for _ in range(2):
            self.source.heat_pump_protection_tripped('device:aircon', row)
            await self.tasks[-1]
        await alerts.deliver()
        (_, title, message), = shown
        self.assertEqual(asked, ['heat_pump_protection'])
        self.assertEqual(title, 'Study aircon: heat pump protection')
        self.assertIn('3 times within an hour', message)
        self.assertIn('14:00 (Europe/Stockholm)', message)
        self.assertEqual(self.source.device_name('pool'), 'Pool heater')
