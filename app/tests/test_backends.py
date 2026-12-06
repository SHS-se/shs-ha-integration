"""Backend adoption, revision fencing and independent cloud-session supervision."""
import asyncio
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from shs_app.backends import Backends, URLS
from shs_app.records import RecordStore
from shs_app.engine import AppEngine, OPTIMISATION_STARTUP_DELAY_SECONDS, PLAN_EXCHANGE_INTERVAL_MINUTES
from shs_core.gateway_journal import GatewayConflict
from shs_core.household_ports import HouseholdRefreshError


class BackendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root/'stores').mkdir()
        self.identity = {'entry_id':'home'}
        self.backends = Backends(self.root,self.identity)
        await RecordStore(self.root/'stores/shs_energy.home').async_save({'accepted_until':'old'})
        await self.backends.load({'base_url':URLS['test'],'device_token':'test-private','home_id':'home'})

    async def test_adoption_partitions_cloud_state_and_never_reimports_old_progress(self):
        record = RecordStore(self.root/'stores/shs_energy.cloud.test.home')
        self.assertEqual(await record.async_load(),{'accepted_until':'old'})
        await record.async_save({'accepted_until':'new'})
        reopened = Backends(self.root,self.identity)
        await reopened.load({'base_url':URLS['production'],'device_token':'ignored'})
        self.assertEqual(reopened.controlling,'test')
        self.assertEqual(await record.async_load(),{'accepted_until':'new'})
        self.assertEqual(set(reopened.data['credentials']),{'test'})
        (self.root/'backends.json').unlink()
        with self.assertRaisesRegex(GatewayConflict,'missing after adoption'):
            await Backends(self.root,self.identity).load({'base_url':URLS['test'],'device_token':'old'})

    async def test_selection_and_pairing_are_revision_fenced_and_persist_independently(self):
        credentials={'base_url':URLS['production'],'device_token':'prod-private','home_id':'home'}
        await self.backends.change('production',1,'pair',credentials=credentials)
        self.assertEqual(self.backends.controlling,'test')
        await self.backends.change('production',2,'select')
        await self.backends.change('production',2,'select')
        with self.assertRaisesRegex(GatewayConflict,'changed'):
            await self.backends.change('test',2,'stale')
        await self.backends.settled()
        reopened = Backends(self.root,self.identity)
        await reopened.load({})
        self.assertEqual(reopened.controlling,'production')
        self.assertEqual(reopened.credentials('test')['device_token'],'test-private')
        status=reopened.public_status({})
        self.assertNotIn('private',str(status))
        self.assertEqual([row['selected'] for row in status['environments']],[True,False])

    async def test_one_failed_backend_does_not_stop_sibling_delivery(self):
        engine=AppEngine.__new__(AppEngine)
        engine.backends=self.backends
        engine.wake_projection=asyncio.Event()
        from household_fixture import Rig
        engine.households={name:Rig().household for name in ('production','test')}
        failed=asyncio.Event()
        delivered=asyncio.Event()
        async def bad():
            failed.set()
            raise HouseholdRefreshError('inactive account')
        async def good(): delivered.set()
        task=asyncio.create_task(engine.cloud_job('production',bad,stage='cloud_status'))
        try:
            await failed.wait()
            await engine.cloud_job('test',good,stage='cloud_status')
            self.assertTrue(delivered.is_set())
            self.assertFalse(task.done())
            self.assertEqual(engine.households['production'].attention_items[0]['detail'],'inactive account')
        finally:
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)

    async def test_unpaired_and_inactive_selection_preserve_source_and_request_no_restart(self):
        engine=AppEngine.__new__(AppEngine)
        engine.backends=self.backends
        engine.configuration=SimpleNamespace(options=lambda:{})
        engine.households={}
        engine.request_restart=lambda:self.fail('Invalid selection must not restart')
        with self.assertRaisesRegex(ValueError,'Pair this backend'):
            await engine.select_backend({'environment':'production'})
        h=SimpleNamespace(client=SimpleNamespace(status=AsyncMock(return_value={'subscription_active':False})))
        engine.households['production']=h
        with patch('shs_app.engine.validate_server_contract'):
            with self.assertRaisesRegex(ValueError,'Activate a subscription'):
                await engine.select_backend({'environment':'production'})
        self.assertEqual(self.backends.controlling,'test')

    async def test_ready_selection_changes_only_durable_source_and_preserves_both_credentials(self):
        await self.backends.change('production',1,'pair',credentials={
            'base_url':URLS['production'],'device_token':'prod-private','home_id':'home'})
        options={'device_modes':{},'planning_admissions':{}}
        h=SimpleNamespace(client=SimpleNamespace(status=AsyncMock(return_value={'subscription_active':True})),
            async_refresh_device_configuration=AsyncMock(),
            async_cached_planning_configuration=AsyncMock(return_value={'devices':[],'home':{'battery':{'included':False}}}),
            optimisation_plan={'status':'ready'},_plan_configuration_changed=False)
        engine=AppEngine.__new__(AppEngine)
        engine.backends=self.backends
        engine.configuration=SimpleNamespace(options=lambda:options)
        engine.households={'production':h}
        with patch('shs_app.engine.validate_server_contract') as server, patch('shs_app.engine.validate_plan_contract') as plan:
            await engine.select_backend({'environment':'production','backend_revision':2,'request_id':'select'})
            server.assert_called_once()
            plan.assert_called_once()
        self.assertEqual(self.backends.controlling,'production')
        self.assertEqual(self.backends.data['admitted_for'],'test','Selection settles after the executable plan is accepted')
        self.assertEqual(options,{'device_modes':{},'planning_admissions':{}})
        self.assertEqual(set(self.backends.data['credentials']),{'production','test'})

    async def selected_engine(self):
        await self.backends.change('production',1,'pair',credentials={
            'base_url':URLS['production'],'device_token':'prod-private','home_id':'home'})
        await self.backends.change('production',2,'select')
        h=SimpleNamespace(_plan_configuration_changed=True,
            client=SimpleNamespace(request_replan=AsyncMock(return_value='request')),
            async_cached_exchange_status=AsyncMock(return_value={'planning_job':None,'planning_submission':None}),
            async_answer_replan=AsyncMock(return_value=True),async_optimisation_push=AsyncMock())
        engine=AppEngine.__new__(AppEngine)
        engine.backends=self.backends
        engine.environment='production'
        engine.household=h
        engine.history_drains={"production":SimpleNamespace(household=h,plan_exchange=AsyncMock())}
        return engine,h

    async def test_selection_explicitly_requests_executable_plan_before_settling(self):
        engine,h=await self.selected_engine()
        async def accepted(request):
            self.assertEqual(self.backends.data['admitted_for'],'test')
            self.assertEqual(request,'request')
            h._plan_configuration_changed=False
            return True
        h.async_answer_replan.side_effect=accepted
        await engine.complete_backend_selection(h)
        h.client.request_replan.assert_awaited_once()
        self.assertEqual(self.backends.data['admitted_for'],'production')
        reopened=Backends(self.root,self.identity)
        await reopened.load({})
        self.assertEqual(reopened.data['admitted_for'],'production')

    async def test_selection_resumes_pending_job_and_submission_without_replacing_them(self):
        engine,h=await self.selected_engine()
        for key in ('planning_job','planning_submission'):
            with self.subTest(key=key):
                self.backends.data['admitted_for']='test'
                h._plan_configuration_changed=True
                pending={'planning_job':None,'planning_submission':None}
                pending[key]={'id':'existing'}
                h.async_cached_exchange_status.return_value=pending
                async def delivered(_):h._plan_configuration_changed=False
                with patch('shs_app.engine.asyncio.sleep',side_effect=delivered):
                    await engine.complete_backend_selection(h)
                self.assertEqual(pending[key],{'id':'existing'})
                self.assertEqual(self.backends.data['admitted_for'],'production')
        h.client.request_replan.assert_not_awaited()
        h.async_answer_replan.assert_not_awaited()

    async def test_interrupted_selection_stays_pending_and_observer_cannot_settle_it(self):
        engine,h=await self.selected_engine()
        await engine.complete_backend_selection(SimpleNamespace())
        self.assertEqual(self.backends.data['admitted_for'],'test')
        h.client.request_replan.side_effect=asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await engine.complete_backend_selection(h)
        reopened=Backends(self.root,self.identity)
        await reopened.load({})
        self.assertEqual(reopened.controlling,'production')
        self.assertEqual(reopened.data['admitted_for'],'test')

    async def test_explicit_replan_reanswers_unacknowledged_observer_request(self):
        engine,h=await self.selected_engine()
        h.async_answer_replan.return_value=False
        await engine.request_plan(h)
        h.async_optimisation_push.assert_awaited_once_with(force_plan=True,replan_request_id='request')
        self.assertEqual(self.backends.data['admitted_for'],'test')

    async def test_listener_admitted_job_is_preserved_when_explicit_request_is_deduplicated(self):
        engine,h=await self.selected_engine()
        h.async_answer_replan.return_value=False
        h.async_cached_exchange_status.side_effect=[
            {'planning_job':None,'planning_submission':None},
            {'planning_job':{'job_id':'listener-job'},'planning_submission':None}]
        await engine.request_plan(h)
        h.async_optimisation_push.assert_not_awaited()

    async def test_explicit_request_preserves_existing_submission(self):
        engine,h=await self.selected_engine()
        h.async_cached_exchange_status.return_value={'planning_job':None,'planning_submission':{'snapshot_id':'existing'}}
        await engine.request_plan(h)
        h.client.request_replan.assert_not_awaited()
        h.async_optimisation_push.assert_not_awaited()

    async def test_settled_source_startup_preserves_inflight_execution_request(self):
        engine,h=await self.selected_engine()
        await self.backends.settled()
        engine.periodic=AsyncMock()
        h.async_replan_poll=AsyncMock()
        for key in ('planning_job','planning_submission'):
            with self.subTest(key=key):
                h._plan_configuration_changed=True
                exchange={'planning_job':None,'planning_submission':None}
                exchange[key]={'id':'existing'}
                h.async_cached_exchange_status.return_value=exchange
                async def delivered(delay):
                    if delay==5:h._plan_configuration_changed=False
                with patch('shs_app.engine.asyncio.sleep',side_effect=delivered):
                    await engine.planning(h)
                self.assertEqual(exchange[key],{'id':'existing'})
        h.client.request_replan.assert_not_awaited()
        h.async_optimisation_push.assert_not_awaited()

    async def test_settled_source_startup_requests_executable_replacement(self):
        engine,h=await self.selected_engine()
        await self.backends.settled()
        engine.periodic=AsyncMock()
        h.async_replan_poll=AsyncMock()
        async def accepted(request):
            h._plan_configuration_changed=False
            return True
        h.async_answer_replan.side_effect=accepted
        with patch('shs_app.engine.asyncio.sleep',new=AsyncMock()):
            await engine.planning(h)
        h.client.request_replan.assert_awaited_once()
        h.async_optimisation_push.assert_not_awaited()

    async def test_observer_without_a_replacement_plan_uploads_at_quarter_cadence(self):
        engine, _ = await self.selected_engine()
        await self.backends.settled()
        engine.operation_error = lambda *args: None
        elapsed = 0
        captures = []

        async def upload(*, force_plan):
            nonlocal elapsed
            captures.append((elapsed, force_plan))
            elapsed += 6
            # Ingest accepts telemetry but keeps the published plan. The
            # observer's configuration therefore stays flagged as changed.

        async def poll():
            await upload(force_plan=False)

        async def sleep(seconds):
            nonlocal elapsed
            if len(captures) == 3:
                raise asyncio.CancelledError
            elapsed += seconds

        observer = SimpleNamespace(_plan_configuration_changed=True,
            async_optimisation_push=upload, async_replan_poll=poll)
        engine.history_drains['observer'] = SimpleNamespace(household=observer, plan_exchange=poll)
        quarter = PLAN_EXCHANGE_INTERVAL_MINUTES * 60
        offset = OPTIMISATION_STARTUP_DELAY_SECONDS
        with (patch('shs_app.engine.asyncio.sleep', side_effect=sleep),
              patch('shs_app.engine.time.time', side_effect=lambda: elapsed),
              patch('shs_app.engine.random.uniform', return_value=offset),
              self.assertRaises(asyncio.CancelledError)):
            await engine.planning(observer)

        self.assertEqual(captures, [
            (offset, False), (offset + quarter, False), (offset + 2 * quarter, False),
        ])
        self.assertTrue(observer._plan_configuration_changed)

    async def test_configuration_replan_preserves_selected_job_and_updates_observer(self):
        engine,h=await self.selected_engine()
        h.async_cached_exchange_status.return_value={'planning_job':{'job_id':'existing'},'planning_submission':None}
        observer=SimpleNamespace(_plan_configuration_changed=False,async_optimisation_push=AsyncMock())
        engine.households={'production':h,'test':observer}
        tasks=[]
        engine.spawn=lambda work,name:tasks.append(asyncio.create_task(work,name=name))
        await engine.replan_all()
        await asyncio.gather(*tasks)
        h.client.request_replan.assert_not_awaited()
        h.async_optimisation_push.assert_not_awaited()
        observer.async_optimisation_push.assert_awaited_once_with(force_plan=True)

    async def test_the_house_keeps_its_days_at_home_in_one_record_whichever_backends_plan_it(self):
        """The quarters at home Home Assistant forgets during a vacation survive a restart (home_days.py)."""
        from datetime import datetime, timedelta, timezone
        from shs_core.home_days import HomeDays
        import inspect
        left=datetime(2026,11,2,8,tzinfo=timezone.utc)
        on={'revision':1,'enabled':True,'start':None,'end':(left+timedelta(days=21)).isoformat(),
            'since':left.isoformat(),'away':[]}
        totals=[{'start':(left-timedelta(minutes=15*n)).isoformat(),'total_load_kwh':.25} for n in range(1,97)]
        devices=[{'start':row['start'],'device_energy_kwh':{'heater':.1}} for row in totals]
        path=self.root/'stores/shs_energy.home_days.home'
        await HomeDays(RecordStore(path)).evidence(totals,devices,on,left+timedelta(hours=1),10)
        late=left+timedelta(days=20)
        found=await HomeDays(RecordStore(path)).evidence([],[],on,late,10)
        self.assertEqual((len(found.totals),len(found.devices),found.remembered),(96,96,96))
        self.assertEqual(found.devices[0]['device_energy_kwh'],{'heater':.1})
        # Every backend's household is given the same keeper.
        start=inspect.getsource(AppEngine)
        self.assertIn("ports = replace(ports, home_days=HomeDays(record('home_days.')))",start)

    def vacation_engine(self, **households):
        engine=AppEngine.__new__(AppEngine)
        engine.households=households
        engine._vacation_requested=None
        engine.spawned=[]
        engine.spawn=lambda work,name='work':engine.spawned.append((name,work))
        async def cloud_job(environment,operation,*,stage):
            await operation()
        engine.cloud_job=cloud_job
        return engine

    async def test_a_vacation_change_asks_each_backend_for_a_plan_once(self):
        on={'revision':3,'enabled':True,'start':None,'end':'2026-12-28T17:00:00+00:00'}
        key='on|None|2026-12-28T17:00:00+00:00'
        selected=SimpleNamespace(vacation=None,vacation_submitted='off',_plan_configuration_changed=False)
        observer=SimpleNamespace(vacation=None,vacation_submitted='off',_plan_configuration_changed=False)
        engine=self.vacation_engine(test=selected,production=observer)
        asked=[]
        async def request_plan(h):
            asked.append(h)
            h.vacation_submitted=key
            return True
        engine.request_plan=request_plan
        engine.vacation_seen({'revision':0,'enabled':False,'start':None,'end':None})
        self.assertEqual(engine.spawned,[],'A home that never set a vacation asks for nothing')
        engine.vacation_seen(on)
        engine.vacation_seen(on)
        self.assertEqual([name for name,_ in engine.spawned],['vacation_replan_test','vacation_replan_production'])
        self.assertEqual((selected.vacation,observer.vacation),(on,on))
        for _name,work in engine.spawned:await work
        self.assertEqual(asked,[selected,observer])
        self.assertTrue(selected._plan_configuration_changed)
        engine.spawned.clear()
        engine.vacation_seen({**on,'revision':4,'enabled':False})
        self.assertEqual(len(engine.spawned),2,'Switching it off is a change too')
        for _name,work in engine.spawned:work.close()

    async def test_a_vacation_that_runs_to_its_end_asks_for_no_plan(self):
        """The plan made when it was switched on already plans the quarters after its end."""
        from datetime import datetime, timedelta, timezone
        ended=(datetime.now(timezone.utc)-timedelta(minutes=1)).isoformat()
        key=f'on|None|{ended}'
        h=SimpleNamespace(vacation=None,vacation_submitted=key,_plan_configuration_changed=False)
        engine=self.vacation_engine(test=h)
        engine.vacation_seen({'revision':5,'enabled':False,'start':None,'end':ended})
        self.assertEqual(engine.spawned,[])
        # Switched off before its end, the plan still holds the house in vacation: a new one is asked for.
        later=(datetime.now(timezone.utc)+timedelta(hours=5)).isoformat()
        early=SimpleNamespace(vacation=None,vacation_submitted=f'on|None|{later}',_plan_configuration_changed=False)
        engine=self.vacation_engine(test=early)
        engine.vacation_seen({'revision':5,'enabled':False,'start':None,'end':later})
        self.assertEqual(len(engine.spawned),1)
        for _name,work in engine.spawned:work.close()

    async def test_a_change_made_while_the_app_was_stopped_is_planned_when_it_starts(self):
        on={'revision':3,'enabled':True,'start':None,'end':None}
        current=SimpleNamespace(vacation=None,vacation_submitted='on|None|None',_plan_configuration_changed=False)
        engine=self.vacation_engine(test=current)
        engine.vacation_seen(on)
        self.assertEqual(engine.spawned,[],'The newest snapshot already carried it')
        behind=SimpleNamespace(vacation=None,vacation_submitted='off',_plan_configuration_changed=False)
        engine=self.vacation_engine(test=behind)
        engine.vacation_seen(on)
        self.assertEqual(len(engine.spawned),1)
        for _name,work in engine.spawned:work.close()

    async def test_it_asks_again_until_a_snapshot_carries_the_change_and_stops_if_it_is_changed_back(self):
        on={'revision':3,'enabled':True,'start':None,'end':None}
        h=SimpleNamespace(vacation=on,vacation_submitted='off',_plan_configuration_changed=False)
        engine=self.vacation_engine(test=h)
        calls=[]
        async def request_plan(_h):
            calls.append(1)
            if len(calls)==2:h.vacation_submitted='on|None|None'
            return True
        engine.request_plan=request_plan
        with patch('shs_app.engine.asyncio.sleep',new=AsyncMock()) as sleep:
            await engine.vacation_plan(h,'on|None|None')
        self.assertEqual(len(calls),2,'A plan already being made was captured before the change')
        sleep.assert_awaited_once_with(30)
        h.vacation_submitted='off'
        h.vacation={**on,'enabled':False}
        await engine.vacation_plan(h,'on|None|None')
        self.assertEqual(len(calls),2)

