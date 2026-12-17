"""Differential accounting against the original immutable reference, including old views."""
import asyncio
from dataclasses import replace
from pathlib import Path
import random
import sqlite3
from contextlib import closing
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.append(str(Path(__file__).parents[2]/'tests'))
from test_plan_execution import contract,delayed_replacement,meter,QUARTER
from test_execution_storage import META,session
from shs_core import plan_execution as ex
from shs_core.execution_storage import ExecutionStorage
from shs_core.home_runtime import ExecutionSession
from shs_app.sources import ObservationMirror
from shs_app.indexed_storage import IndexedStorage
from shs_app.indexed_evidence import EvidenceRows,DAY,BUCKET_MS,BOUNDARY_EDGES


class IndexedTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'execution.sqlite'
        self.store=IndexedStorage(self.path,asyncio.to_thread,ObservationMirror())
        _,state=await self.store.load();self.account=state.account

    async def save(self,account):
        await self.store.save(META,ExecutionSession(account=account))

    async def test_refined_storage_regimes_survive_checkpoint_and_late_counter_correction(self):
        from test_refined_battery import wire
        reference, indexed = ex.Account(), self.account
        for direction in ('charge', 'discharge'):
            reference = meter(reference, direction, 0, 0)
            indexed = meter(indexed, direction, 0, 0)
        first = ex.read_contract(wire())
        reference = ex.admit_plan(reference, first, 0, ex.StateObservation(0, 5_000_000, 'synthetic-SOC'))
        indexed = ex.admit_plan(indexed, first, 0, ex.StateObservation(0, 5_000_000, 'synthetic-SOC'))
        reference = meter(reference, 'charge', QUARTER, 1_000_000)
        indexed = meter(indexed, 'charge', QUARTER, 1_000_000)
        reference, indexed = ex.request_replan(reference), ex.request_replan(indexed)
        second = wire()
        second.update(id='second-reference', plan_id='second-plan', generation=1,
            source_receipt=reference.requests[-1].source_receipt,
            previous_contract_id=first.id, valid_until_ms=2*QUARTER,
            storage={'charge_efficiency': .8, 'discharge_efficiency': .75})
        second['intervals'][0].update(start_ms=QUARTER, end_ms=2*QUARTER,
            stored_start_mwh=5_900_000, stored_end_mwh=5_900_000)
        contract = ex.read_contract(second)
        observed = ex.StateObservation(QUARTER, 5_900_000, 'synthetic-SOC')
        reference = ex.admit_plan(reference, contract, QUARTER, observed)
        indexed = ex.admit_plan(indexed, contract, QUARTER, observed)
        for direction, total in (('charge', 2_000_000), ('discharge', 0)):
            reference = meter(reference, direction, 2*QUARTER, total)
            indexed = meter(indexed, direction, 2*QUARTER, total)
        self.assertEqual(ex.balance(indexed, 2*QUARTER), ex.balance(reference, 2*QUARTER))
        self.assertEqual(ex.balance(indexed, 2*QUARTER).flow_debt_low_mwh, -800_000)
        await self.save(indexed)
        reopened = IndexedStorage(self.path, asyncio.to_thread, ObservationMirror())
        _, restored = await reopened.load()
        self.assertEqual(ex.balance(restored.account, 2*QUARTER), ex.balance(reference, 2*QUARTER))
        corrected = meter(restored.account, 'charge', QUARTER, 1_100_000)
        reference = meter(reference, 'charge', QUARTER, 1_100_000)
        self.assertEqual(ex.balance(corrected, 2*QUARTER), ex.balance(reference, 2*QUARTER))
        self.assertEqual(ex.balance(corrected, 2*QUARTER).flow_debt_low_mwh, -810_000)
        await reopened.save(META, ExecutionSession(account=corrected))
        self.assertEqual(ex.balance(corrected, 2*QUARTER), ex.balance(reference, 2*QUARTER))

    async def test_deadline_crossing_preserves_objective_history_before_and_after_checkpoint_and_restart(self):
        reference=ex.Account();indexed=self.account
        for direction in ('charge','discharge'):
            reference=meter(reference,direction,0,0);indexed=meter(indexed,direction,0,0)
        reference=ex.admit_plan(reference,contract(),0,ex.StateObservation(0,5000000,'SOC'))
        indexed=ex.admit_plan(indexed,contract(),0,ex.StateObservation(0,5000000,'SOC'))
        for direction,total in (('charge',400000),('discharge',0)):
            reference=meter(reference,direction,QUARTER,total);indexed=meter(indexed,direction,QUARTER,total)
        await self.save(indexed)
        retained=indexed
        reference=ex.request_replan(reference);indexed=ex.request_replan(indexed)
        offered=delayed_replacement(reference)
        at=QUARTER+14000
        reference=ex.admit_plan(reference,offered,at,ex.StateObservation(at,5400000,'SOC'))
        indexed=ex.admit_plan(indexed,offered,at,ex.StateObservation(at,5400000,'SOC'))
        def check(account):
            for time in (QUARTER,at,2*QUARTER):
                self.assertEqual(ex.feedback(account,time),ex.feedback(reference,time))
                self.assertEqual(ex.planner_feedback(account,time),ex.planner_feedback(reference,time))
                self.assertEqual(ex.live_feedback(account,time),ex.live_feedback(reference,time))
            row=ex.objective_history(account,at)[0]
            self.assertEqual((row['objective']['target_mwh'],row['shortfall_mwh']),(5500000,100000))
            self.assertEqual(row['versions'][-1]['objective']['target_mwh'],5300000)
        check(indexed)
        await self.save(indexed)
        check(indexed)
        reopened=IndexedStorage(self.path,asyncio.to_thread,ObservationMirror())
        _,restored=await reopened.load()
        check(restored.account)
        self.assertEqual(ex.objective_history(retained,at)[0]['objective']['target_mwh'],5500000)
        self.assertEqual(len(ex.objective_history(retained,at)[0]['versions']),1)
        for direction,total in (('charge',405000),('discharge',0)):
            reference=meter(reference,direction,QUARTER,total)
            indexed=meter(restored.account,direction,QUARTER,total)
            await reopened.save(META,ExecutionSession(account=indexed))
            restored=reopened._session
        self.assertEqual(ex.planner_feedback(restored.account,at),ex.planner_feedback(reference,at))
        self.assertEqual(ex.objective_history(restored.account,at)[0]['shortfall_mwh'],95000)

    async def test_daily_layout_upgrade_preserves_checkpoint_and_interval_bounds(self):
        indexed=self.account;reference=ex.Account()
        for at,total in ((0,0),(BUCKET_MS-1,50),(BUCKET_MS+1,150),(DAY-1,300),(2*DAY,500)):
            indexed=meter(indexed,'charge',at,total)
            reference=meter(reference,'charge',at,total)
        await self.save(indexed)
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('DROP TABLE meter_block_layout')
            db.execute('UPDATE meter_edges SET bucket=CASE WHEN left_ms / ? = right_ms / ? THEN right_ms / ? ELSE NULL END',(DAY,)*3)
            db.execute('DELETE FROM meter_blocks')
            db.execute('INSERT INTO meter_blocks SELECT stream,bucket,sum(energy),sum(unknown) FROM meter_edges WHERE bucket IS NOT NULL GROUP BY stream,bucket')
            before=db.execute('SELECT revision,metadata,counts FROM head').fetchone()
        reopened=IndexedStorage(self.path,asyncio.to_thread,ObservationMirror())
        _,state=await reopened.load()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT revision,metadata,counts FROM head').fetchone(),before)
            self.assertEqual(db.execute('SELECT milliseconds FROM meter_block_layout').fetchone(),(BUCKET_MS,))
        for start,end in ((1,BUCKET_MS),(BUCKET_MS-1,BUCKET_MS+1),(1,DAY),(DAY,2*DAY)):
            self.assertEqual(state.account.meter_index.measure('charge',start,end),reference.meter_index.measure('charge',start,end))
        corrected=meter(state.account,'charge',BUCKET_MS-1,200)
        reference=meter(reference,'charge',BUCKET_MS-1,200)
        await reopened.save(META,ExecutionSession(account=corrected))
        self.assertEqual(corrected.meter_index.measure('charge',1,DAY),reference.meter_index.measure('charge',1,DAY))
        self.assertEqual(state.account.meter_index.measure('charge',1,DAY),indexed.meter_index.measure('charge',1,DAY))

    async def test_storage_ratios_match_the_reference_after_restore(self):
        # User requirement, 26 October 2026: efficiency is measured from the journal.
        reference=ex.Account();indexed=self.account
        totals={'charge':0,'discharge':0};stored=5000000
        quarters=[(1000000,0,988000)]*7+[(0,1000000,-1033000)]*7
        for i,(charged,discharged,change) in enumerate([(0,0,0),*quarters]):
            totals['charge']+=charged;totals['discharge']+=discharged;stored+=change
            for direction,total in totals.items():
                kwargs=dict(event_id=f'{direction}:{i}',stream=direction,direction=direction,boundary='battery_dc',
                    epoch='m',source_at_ms=i*QUARTER,total_mwh=total)
                reference=ex.record_meter(reference,**kwargs);indexed=ex.record_meter(indexed,**kwargs)
            observation=ex.StateObservation(i*QUARTER,stored,'live_soc')
            reference=ex.observe_state(reference,observation);indexed=ex.observe_state(indexed,observation)
            await self.save(indexed)
        expected=ex.storage_ratios(reference,0,len(quarters)*QUARTER)
        self.assertEqual(expected['charge']['state'],'measured')
        self.assertEqual(ex.storage_ratios(indexed,0,len(quarters)*QUARTER),expected)
        reopened=IndexedStorage(self.path,asyncio.to_thread,ObservationMirror())
        _,state=await reopened.load()
        with patch('shs_app.indexed_evidence.sqlite3.connect', wraps=sqlite3.connect) as connections:
            self.assertEqual(ex.storage_ratios(state.account,0,len(quarters)*QUARTER),expected)
        self.assertEqual(connections.call_count, 1)
        self.assertIsNone(reopened.evidence.reader.get())

    async def test_at_or_before_keeps_arrival_order_with_out_of_order_times(self):
        account=self.account
        for at in (100,300,200):
            account=ex.observe_state(account,ex.StateObservation(at,5000000,'soc'))
        await self.save(account)
        reopened=IndexedStorage(self.path,asyncio.to_thread,ObservationMirror())
        _,state=await reopened.load()
        rows=state.account.observations
        self.assertEqual(rows.at_or_before(400).at_ms,200)
        self.assertEqual(rows.at_or_before(250).at_ms,200)
        self.assertEqual(rows.at_or_before(150).at_ms,100)
        self.assertIsNone(rows.at_or_before(50))

    async def test_quarter_observations_match_arrival_order_across_committed_and_pending_rows(self):
        account = self.account
        for i, (at, measured) in enumerate(((0, True), (3*QUARTER, True), (QUARTER+1, False),
                                            (QUARTER, True), (4*QUARTER, True))):
            account = ex.observe_state(account, ex.StateObservation(at, 5_000_000+i, 'synthetic', measured))
        await self.save(account)
        committed = self.store._session.account.observations
        rows = committed.append_record(ex.StateObservation(QUARTER+1, 5_000_100, 'synthetic', False))
        rows = rows.append_record(ex.StateObservation(6*QUARTER, 5_000_200, 'synthetic', True))
        boundaries = range(0, 6*QUARTER, QUARTER)

        for view in (committed, rows):
            expected = [view.at_or_before(boundary) for boundary in boundaries]
            queries_before = self.store.evidence.metrics['at_or_before_calls']
            self.assertEqual(view.at_or_before_boundaries(boundaries), expected)
            self.assertEqual(self.store.evidence.metrics['at_or_before_calls'] - queries_before, 1)
        self.assertEqual(rows.at_or_before_boundaries(range(0)), [])

    async def test_unordered_corrections_resets_and_boundary_blocks_match_reference(self):
        reference=ex.Account();indexed=self.account
        rng=random.Random(187)
        old=[]
        for number in range(85):
            at=rng.choice([0,DAY,2*DAY,3*DAY,rng.randrange(4*DAY)])
            kwargs=dict(event_id=str(number),stream='charge',direction='charge',boundary='battery_dc',
                epoch=str(number//22),source_at_ms=at,total_mwh=rng.randrange(500000))
            reference=ex.record_meter(reference,**kwargs);indexed=ex.record_meter(indexed,**kwargs)
            for start,end in ((0,4*DAY),(DAY,2*DAY),(DAY+1,3*DAY-1),(0,at)):
                self.assertEqual(indexed.meter_index.measure('charge',start,end),reference.meter_index.measure('charge',start,end),(number,start,end))
            self.assertEqual(indexed.meter_index.neighbours('charge',at),reference.meter_index.neighbours('charge',at))
            if number%20==0:old.append((reference,indexed))
            await self.save(indexed)
            self.assertLessEqual(len(indexed.meters.tail),1)
        for reference,indexed in old:
            self.assertEqual(indexed.meter_index.measure('charge',0,4*DAY),reference.meter_index.measure('charge',0,4*DAY))
        reopened=IndexedStorage(self.path,asyncio.to_thread,ObservationMirror())
        _,state=await reopened.load()
        self.assertIsInstance(state.account.meters,EvidenceRows)
        self.assertEqual(state.account.meters,tuple(self.store._session.account.meters))

    async def test_short_historical_windows_keep_their_own_neighbours_and_streams(self):
        reference, indexed = ex.Account(), self.account
        for at, total, epoch in ((10, 0, 'a'), (20, 40, 'a'), (20, 50, 'a'),
                                 (30, 60, 'a'), (40, 0, 'b'), (50, 20, 'b')):
            reference = meter(reference, 'charge', at, total, epoch)
            indexed = meter(indexed, 'charge', at, total, epoch)
        await self.save(indexed)
        newer = meter(indexed, 'charge', 20, 55, 'a')
        newer = meter(newer, 'charge', 25, 58, 'a')
        await self.save(meter(newer, 'discharge', 10, 0))
        for start, end in ((0, 5), (0, 15), (12, 19), (20, 30), (21, 29),
                           (29, 41), (31, 39), (40, 50), (45, 55), (55, 60)):
            for direction in ('charge', 'discharge'):
                self.assertEqual(indexed.meter_index.measure(direction, start, end),
                                 reference.meter_index.measure(direction, start, end),
                                 (direction, start, end))

    async def test_objective_feedback_late_corrections_observations_and_reconciliation_match(self):
        reference=ex.Account();indexed=self.account
        async def transition(operation):
            nonlocal reference,indexed
            reference=operation(reference);indexed=operation(indexed)
            for at in (0,QUARTER//2,QUARTER):
                self.assertEqual(ex.planner_feedback(indexed,at),ex.planner_feedback(reference,at))
                self.assertEqual(ex.live_feedback(indexed,at),ex.live_feedback(reference,at))
            await self.save(indexed)
        for direction in ('charge','discharge'):
            await transition(lambda account:meter(account,direction,0,0))
        await transition(lambda account:ex.admit_plan(account,contract(),0,ex.StateObservation(0,5000000,'soc')))
        await transition(lambda account:meter(account,'charge',QUARTER,100000))
        await transition(lambda account:meter(account,'discharge',QUARTER,0))
        await transition(lambda account:ex.observe_state(account,ex.StateObservation(QUARTER,5300000,'soc')))
        captured=indexed
        await transition(ex.request_replan)
        next_plan=replace(contract(generation=1,previous='plan-0',dispositions=(ex.Disposition('cheap-window','retained',None,'same goal'),)),
            source_receipt=reference.receipt,capacity_mwh=12000000)
        await transition(lambda account:ex.admit_plan(account,next_plan,QUARTER//2,ex.StateObservation(QUARTER//2,5100000,'soc')))
        await transition(lambda account:meter(account,'charge',QUARTER,800000))
        self.assertEqual(ex.planner_feedback(captured,QUARTER)['objectives'][0]['outcome'],'missed')
        await transition(lambda account:ex.observe_state(account,ex.StateObservation(QUARTER,5600000,'corrected soc')))
        await transition(lambda account:meter(account,'charge',QUARTER,800000))

    async def test_one_way_upgrade_and_warm_restore_do_not_hydrate_history(self):
        original_path=Path(self.temp.name)/'old.sqlite'
        legacy=ExecutionStorage(original_path,asyncio.to_thread);await legacy.load()
        original=session(1200)
        await legacy.save(META,original)
        indexed=IndexedStorage(original_path,asyncio.to_thread,ObservationMirror())
        _,state=await indexed.load()
        self.assertEqual(ex.planner_feedback(state.account,QUARTER),ex.planner_feedback(original.account,QUARTER))
        self.assertTrue(original_path.with_name(original_path.name+'.pre-indexed').exists())
        second=IndexedStorage(original_path,asyncio.to_thread,ObservationMirror())
        with patch('shs_app.indexed_evidence.decode_row',side_effect=AssertionError('History hydrated during startup')):
            _,restored=await second.load()
        self.assertEqual(len(restored.account.meters),1200)
        self.assertEqual(restored.account.meters.tail,())

    async def test_indexed_account_runs_the_actual_battery_host(self):
        from test_battery_runtime import Rig
        from shs_app.runtime import AppBatteryRuntime
        rig=Rig()
        runtime=AppBatteryRuntime(rig.coordinator,rig.controller,self.store,lambda:rig.now)
        rig.coordinator.battery_runtime=runtime;rig.runtime=runtime
        self.addAsyncCleanup(runtime.close,release=False)
        # The runtime owns loading its store; use a fresh instance over the same DB.
        runtime.store=IndexedStorage(self.path,asyncio.to_thread,ObservationMirror())
        rig.store=runtime.store
        rig.fence._identity=runtime.identity
        await rig.start()
        self.assertIsInstance(runtime.host.state.execution.account.meters,EvidenceRows)
        self.assertTrue(runtime.host.state.execution.account.contract, runtime._status)
        self.assertTrue(rig.calls)

    async def test_interrupted_index_verification_resumes_without_changing_source_facts(self):
        path=Path(self.temp.name)/'interrupted.sqlite'
        original=session(32)
        legacy=ExecutionStorage(path,asyncio.to_thread);await legacy.load();await legacy.save(META,original)
        indexed=IndexedStorage(path,asyncio.to_thread,ObservationMirror())
        from shs_app.indexed_evidence import IndexedMeters
        with patch.object(IndexedMeters,'measure',side_effect=RuntimeError('interrupted verification')):
            with self.assertRaisesRegex(RuntimeError,'interrupted verification'):await indexed.load()
        import sqlite3
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute('SELECT verified FROM indexed_evidence_schema').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT count(*) FROM meters').fetchone()[0],32)
        archive=path.with_name(path.name+'.pre-indexed').read_bytes()
        _,restored=await IndexedStorage(path,asyncio.to_thread,ObservationMirror()).load()
        self.assertEqual(tuple(restored.account.meters),original.account.meters)
        self.assertEqual(path.with_name(path.name+'.pre-indexed').read_bytes(),archive)

    async def test_failed_index_delta_rolls_back_account_and_materialized_edges_together(self):
        before=self.store._revision
        account=meter(self.account,'charge',0,0)
        with patch('shs_app.indexed_storage.index_meter',side_effect=OSError('index disk failure')):
            with self.assertRaisesRegex(OSError,'index disk failure'):await self.save(account)
        self.assertEqual(self.store._revision,before)
        fresh=IndexedStorage(self.path,asyncio.to_thread,ObservationMirror())
        _,restored=await fresh.load()
        self.assertEqual(len(restored.account.meters),0)
        self.assertEqual(restored.account.meter_index.measure('charge',0,QUARTER),ex.Account().meter_index.measure('charge',0,QUARTER))
        await self.save(account)
        self.assertEqual(len(self.store._session.account.meters),1)

    async def test_live_objectives_share_one_reader_and_use_boundary_bucket_index(self):
        account=self.account
        for direction in ('charge','discharge'):
            account=meter(account,direction,0,0)
        account=ex.admit_plan(account,contract(),0,ex.StateObservation(0,5000000,'soc'))
        account=meter(account,'charge',QUARTER,100000)
        account=meter(account,'discharge',QUARTER,0)
        await self.save(account)
        with closing(sqlite3.connect(self.path)) as db:
            plan=db.execute('EXPLAIN QUERY PLAN '+BOUNDARY_EDGES,dict(stream='charge',bucket=0,start=0,end=QUARTER)).fetchall()
            self.assertTrue(any('meter_edge_bounds' in row[-1] for row in plan))
        connect=sqlite3.connect
        with patch('shs_app.indexed_evidence.sqlite3.connect', wraps=connect) as connections:
            rows,count=account._evidence.live_objectives(account,QUARTER)
        self.assertEqual(connections.call_count,1)
        self.assertGreater(count,0)

    async def test_live_display_uses_one_reader_for_balance_and_objectives(self):
        from test_battery_runtime import Rig
        from shs_app.runtime import AppBatteryRuntime
        rig = Rig()
        runtime = AppBatteryRuntime(rig.coordinator, rig.controller, self.store, lambda: QUARTER)
        account = self.account
        for direction in ('charge', 'discharge'):
            account = meter(account, direction, 0, 0)
        account = ex.admit_plan(account, contract(), 0, ex.StateObservation(0, 5000000, 'soc'))
        await self.save(account)
        expected = ex.live_feedback(account, QUARTER)
        with patch('shs_app.indexed_evidence.sqlite3.connect', wraps=sqlite3.connect) as connections:
            self.assertEqual(runtime._accounting(account, False), (QUARTER, expected))
            self.assertEqual(runtime._accounting(account, False), (QUARTER, expected))
            self.assertEqual(connections.call_count, 1)
        self.assertIsNone(self.store.evidence.reader.get())

    async def test_boundary_reuse_is_scoped_to_snapshot_and_preserves_late_corrections(self):
        indexed=self.account;reference=ex.Account()
        for at,total in ((0,0),(DAY//2,100),(DAY-1,300),(2*DAY,500)):
            indexed=meter(indexed,'charge',at,total)
            reference=meter(reference,'charge',at,total)
        await self.save(indexed)
        with self.store.evidence.snapshot():
            for end in (DAY+1,2*DAY):
                self.assertEqual(indexed.meter_index.measure('charge',100,end),reference.meter_index.measure('charge',100,end))
        self.assertIsNone(self.store.evidence.boundaries.get())
        before=indexed.meter_index.measure('charge',100,DAY+1)
        indexed=meter(indexed,'charge',DAY//2,200)
        reference=meter(reference,'charge',DAY//2,200)
        await self.save(indexed)
        after=indexed.meter_index.measure('charge',100,DAY+1)
        self.assertEqual(after,reference.meter_index.measure('charge',100,DAY+1))
        self.assertNotEqual(before,after)

    async def test_covering_index_upgrade_preserves_verified_facts_without_history_hydration(self):
        account=meter(meter(self.account,'charge',0,0),'charge',DAY//2,100)
        await self.save(account)
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('DROP INDEX meter_edge_bounds')
            db.execute('CREATE INDEX meter_edge_bucket ON meter_edges(stream,bucket,right_ms)')
            before=db.execute('SELECT revision,metadata,counts FROM head').fetchone()
        reopened=IndexedStorage(self.path,asyncio.to_thread,ObservationMirror())
        with patch('shs_app.indexed_evidence.decode_row',side_effect=AssertionError('History hydrated')):
            _,restored=await reopened.load()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT revision,metadata,counts FROM head').fetchone(),before)
            self.assertEqual(db.execute('SELECT version,verified FROM indexed_evidence_schema').fetchone(),(1,1))
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='meter_edge_bucket'").fetchone())
            plan=db.execute('EXPLAIN QUERY PLAN '+BOUNDARY_EDGES,dict(stream='charge',bucket=0,start=0,end=DAY)).fetchall()
            self.assertTrue(any('COVERING INDEX meter_edge_bounds' in row[-1] for row in plan))
        self.assertEqual(restored.account.meter_index.measure('charge',0,DAY//2),account.meter_index.measure('charge',0,DAY//2))

    async def test_latest_committed_record_is_decoded_once_and_old_view_survives_append(self):
        account=ex.admit_plan(self.account,contract(),0,ex.StateObservation(0,5000000,'soc'))
        await self.save(account)
        reopened=IndexedStorage(self.path,asyncio.to_thread,ObservationMirror())
        _,state=await reopened.load()
        from shs_app.indexed_evidence import decode_row
        view=state.account.admissions
        with patch('shs_app.indexed_evidence.decode_row',wraps=decode_row) as decode:
            for _ in range(20):self.assertEqual(state.account.contract,account.contract)
            self.assertEqual(decode.call_count,1)
            original=view[-1]
            newer=replace(original,at_ms=1)
            extended=view.append_record(newer)
            self.assertEqual(extended[-1],newer)
            self.assertIs(view[-1],original)
            self.assertEqual(decode.call_count,1)
