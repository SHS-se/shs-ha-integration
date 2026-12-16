"""The household is reminded to plug in the car in good time, and not at night (docs/notifications.md)."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, TestCase
from zoneinfo import ZoneInfo

from test_controller import Store
from shs_core.car_plug_reminder import CarPlugReminder, next_charge, remind_at

HOME = ZoneInfo('Europe/Stockholm')


def at(text):
    return datetime.fromisoformat('2026-01-' + text).replace(tzinfo=HOME)


def plan(*charging, first='05T00:00', quarters=192):
    start = at(first).astimezone(timezone.utc)
    slots = [dict(start=(start + timedelta(minutes=15 * index)).isoformat(), ev_target_current_a=0) for index in range(quarters)]
    for begin, end in charging:
        for slot in slots:
            if at(begin) <= datetime.fromisoformat(slot['start']) < at(end):
                slot['ev_target_current_a'] = 10
    return {'plans': {'priority': {'slots': slots}}}


class TimingTests(TestCase):
    def test_the_reminder_is_an_hour_ahead_or_the_evening_before(self):
        for charge, expected in (('05T14:00', '05T13:00'), ('05T08:00', '05T07:00'), ('05T23:15', '05T22:15'),
                                 ('05T23:45', '05T22:30'), ('06T00:30', '05T22:30'), ('06T02:00', '05T22:30'),
                                 ('06T07:45', '05T22:30')):
            with self.subTest(charge=charge):
                self.assertEqual(remind_at(at(charge).astimezone(timezone.utc), HOME), at(expected))

    def test_the_next_charging_period_is_read_from_the_plan(self):
        planned = plan(('05T02:00', '05T03:30'), ('05T05:00', '05T06:00'))
        period = lambda begin, end:dict(start=at(begin).astimezone(timezone.utc).isoformat(), end=at(end).astimezone(timezone.utc).isoformat())
        self.assertEqual(next_charge(planned, at('05T00:00')), period('05T02:00', '05T03:30'))
        self.assertEqual(next_charge(planned, at('05T03:30')), period('05T05:00', '05T06:00'))
        self.assertIsNone(next_charge(planned, at('05T06:00')))
        self.assertIsNone(next_charge(plan(), at('05T00:00')))

    def test_a_real_plan_has_the_fields_it_reads(self):
        real = json.loads((Path(__file__).parent / 'fixtures/schema-9-mixed-mode-plan.json').read_text())['plan']
        slots = real['plans']['priority']['slots']
        self.assertTrue(all('ev_target_current_a' in slot for slot in slots))
        charging = [slot['start'] for slot in slots if slot['ev_target_current_a'] > 0]
        found = next_charge(real, datetime.fromisoformat(slots[0]['start']))
        self.assertEqual(found and datetime.fromisoformat(found['start']), datetime.fromisoformat(charging[0]) if charging else None)


class ReminderTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.states = {'binary_sensor.cable':'off', 'device_tracker.car':'home'}
        self.options = {'ev_connected_entity':'binary_sensor.cable', 'ev_location_entity':'device_tracker.car',
                        'device_modes':{'$ev':'controlling'}}
        self.plan, self.vacation, self.wanted = plan(('06T02:00', '06T05:00')), False, True
        self.clock, self.store, self.sent = at('05T12:00'), Store(), []
        self.reminder = self.build()

    def build(self):
        async def post(kind, identity, key, title, message, *, until, shown):
            self.sent.append((self.clock, message, until))
            self.assertEqual((kind, shown), ('car_plug', False))
        return CarPlugReminder(self.store, read=self.states.get, options=lambda:self.options,
            charge=lambda:next_charge(self.plan, self.clock), zone=lambda:HOME, on_vacation=lambda now:self.vacation,
            wanted=lambda:self.wanted, post=post, now=lambda:self.clock.astimezone(timezone.utc))

    async def until(self, text):
        """Check once a minute, as the background task does."""
        while self.clock < at(text):
            await self.reminder.evaluate()
            self.clock += timedelta(minutes=1)

    def times(self):
        return [moment for moment, _, _ in self.sent]

    async def test_a_night_charge_is_announced_once_in_the_evening(self):
        await self.until('06T12:00')
        (moment, message, until), = self.sent
        self.assertEqual(moment, at('05T22:30'))
        self.assertIn('start charging it at 02:00', message)
        self.assertEqual(until, at('05T23:00'), 'A late delivery must not wake anyone')

    async def test_a_day_charge_is_announced_an_hour_before(self):
        self.plan = plan(('05T15:00', '05T16:00'), ('05T18:00', '05T19:00'))
        await self.until('05T22:00')
        self.assertEqual(self.times(), [at('05T14:00')], 'One reminder covers the periods of one day')

    async def test_nothing_is_sent_when_it_would_not_help(self):
        for change in (lambda:self.states.update({'binary_sensor.cable':'on'}),
                       lambda:self.states.update({'device_tracker.car':'not_home'}),
                       lambda:self.states.update({'binary_sensor.cable':'unavailable'}),
                       lambda:self.states.pop('device_tracker.car'),
                       lambda:self.options.pop('ev_location_entity'),
                       lambda:self.options.update(ev_enabled=False),
                       lambda:self.options.update(excluded_device_readings=['$ev']),
                       lambda:self.options.update(device_modes={'$ev':'control_verification'}),
                       lambda:setattr(self, 'vacation', True),
                       lambda:setattr(self, 'wanted', False),
                       lambda:setattr(self, 'plan', plan())):
            await self.asyncSetUp()
            change()
            await self.until('06T09:00')
            self.assertEqual(self.sent, [])

    async def test_a_car_that_comes_home_late_is_announced_before_the_night_only(self):
        self.states['device_tracker.car'] = 'not_home'
        await self.until('05T22:40')
        self.states['device_tracker.car'] = 'home'
        await self.until('06T02:00')
        self.assertEqual(self.times(), [at('05T22:50')], 'Ten minutes to plug in first')

        await self.asyncSetUp()
        self.states['device_tracker.car'] = 'not_home'
        await self.until('05T22:55')
        self.states['device_tracker.car'] = 'home'
        await self.until('06T09:00')
        self.assertEqual(self.sent, [], 'Too late in the evening, and charging is over by the morning')

    async def test_charging_that_already_began_is_announced_in_the_morning(self):
        self.plan = plan(('06T05:00', '06T09:00'))
        self.states['device_tracker.car'] = 'not_home'
        await self.until('05T23:30')
        self.states['device_tracker.car'] = 'home'
        await self.until('06T09:00')
        (moment, message, _), = self.sent
        self.assertEqual(moment, at('06T07:00'))
        self.assertIn('plans to charge it now', message)

    async def test_an_unavailable_reading_neither_restarts_the_wait_nor_repeats_the_reminder(self):
        await self.until('05T22:28')
        self.states['device_tracker.car'] = 'unavailable'
        await self.until('05T22:32')
        self.states['device_tracker.car'] = 'home'
        await self.until('06T06:00')
        self.assertEqual(self.times(), [at('05T22:32')])

    async def test_a_restart_does_not_repeat_it_but_a_new_occasion_does(self):
        self.plan = plan(('05T15:00', '05T21:00'))
        await self.until('05T14:05')
        self.reminder = self.build()
        await self.reminder.load()
        await self.until('05T15:00')
        self.assertEqual(self.times(), [at('05T14:00')])
        self.states['device_tracker.car'] = 'not_home'
        await self.until('05T16:00')
        self.states['device_tracker.car'] = 'home'
        await self.until('05T21:00')
        self.assertEqual(self.times(), [at('05T14:00'), at('05T16:10')])
