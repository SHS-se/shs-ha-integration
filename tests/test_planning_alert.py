"""The household is told once when planning stops (docs/notifications.md)."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, TestCase
from zoneinfo import ZoneInfo

from test_controller import Store
from shs_core.notifications import Notifications
from shs_core.operational_attention import pipeline_issue
from shs_core.planning_alert import PlanningAlert, planning_status

ISSUED = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)


class StatusTests(TestCase):
    def test_only_the_servers_planning_failure_counts(self):
        real = json.loads((Path(__file__).parent / 'fixtures/schema-9-mixed-mode-plan.json').read_text())['plan']
        status = planning_status(real, [pipeline_issue('prices', 'offline')])
        self.assertIsNone(status['failure'])
        self.assertLess(*(datetime.fromisoformat(status[key]) for key in ('issued_at', 'valid_until')))
        self.assertEqual(status['plan_id'], real['plan_id'])
        self.assertEqual(planning_status(real, [pipeline_issue('planning', 'no_candidate')])['failure'], 'no_candidate')
        self.assertEqual(planning_status(None, []), dict(failure=None, plan_id=None, issued_at=None, valid_until=None))


class AlertTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clock, self.phones, self.pushed, self.store = ISSUED + timedelta(hours=1), ['notify.one'], [], Store()
        self.status = self.plan('plan-1')
        self.build()

    def plan(self, identity, failure=None, issued=ISSUED):
        return dict(failure=failure, plan_id=identity, issued_at=issued.isoformat(), valid_until=(issued + timedelta(hours=72)).isoformat())

    def build(self):
        async def push(entity, title, message):
            self.pushed.append(message)
        self.notices = Notifications(self.store, targets=lambda kind:self.phones, show=None, push=push, now=lambda:self.clock)
        self.alert = PlanningAlert(status=lambda:self.status, zone=lambda:ZoneInfo('Europe/Stockholm'),
                                   wanted=lambda:bool(self.phones), post=self.notices.post, now=lambda:self.clock)

    async def check(self):
        await self.alert.evaluate()
        await self.notices.deliver()
        return len(self.pushed)

    async def test_a_failure_is_sent_at_once_and_once_until_a_new_plan(self):
        self.assertEqual(await self.check(), 0)
        self.status['failure'] = 'no_candidate'
        self.assertEqual(await self.check(), 1)
        self.assertIn('could not create a plan: no_candidate.', self.pushed[0])
        self.assertIn('until Thu 8 Jan 13:00 (Europe/Stockholm)', self.pushed[0])
        self.build()
        await self.notices.load()
        self.clock += timedelta(hours=30)
        self.assertEqual(await self.check(), 1, 'Later attempts, a restart and an overdue plan are the same event')
        self.status = self.plan('plan-2', issued=self.clock)
        self.assertEqual(await self.check(), 1)
        self.status = self.plan('plan-2', 'timeout', issued=self.clock)
        self.assertEqual(await self.check(), 2)

    async def test_a_silent_server_is_noticed_when_the_daily_plan_is_missing(self):
        self.clock = ISSUED + timedelta(hours=25, minutes=59)
        self.assertEqual(await self.check(), 0)
        self.clock = ISSUED + timedelta(hours=26)
        self.assertEqual(await self.check(), 1)
        self.assertIn('made Mon 5 Jan 13:00, and no new one', self.pushed[0])

    async def test_without_a_current_plan_it_says_what_devices_do(self):
        self.status = dict(failure='no_candidate', plan_id=None, issued_at=None, valid_until=None)
        self.assertEqual(await self.check(), 1)
        self.assertIn('hold the last settings', self.pushed[0])

    async def test_planning_turned_off_or_no_phone_sends_nothing(self):
        self.status, self.clock = None, ISSUED + timedelta(days=9)
        self.assertEqual(await self.check(), 0)
        self.status, self.phones = self.plan('plan-1', 'no_candidate'), []
        self.assertEqual(await self.check(), 0)
        self.phones = ['notify.one']
        self.assertEqual(await self.check(), 1, 'A phone chosen during a failure still hears of it')
