"""Imported record metadata and atomic/cancelled app writes."""
import asyncio
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from shs_app.records import RecordStore
from shs_core.durable_record import DurableRecord


class RecordTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)/'shs_energy.entry'
        self.envelope = dict(version=1, minor_version=3, key=self.path.name, data={'old':True})
        self.path.write_text(json.dumps(self.envelope))
        self.store = RecordStore(self.path)

    async def test_imported_envelope_survives_and_new_bytes_are_private(self):
        self.assertEqual(await self.store.async_load(), {'old':True})
        await self.store.async_save({'new':True})
        self.assertEqual(json.loads(self.path.read_bytes()), dict(self.envelope, data={'new':True}))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    async def test_failure_before_replace_preserves_old_record(self):
        with patch('shs_app.records.os.replace', side_effect=OSError('disk failure')):
            with self.assertRaises(OSError):
                await self.store.async_save({'new':True})
        self.assertEqual(await self.store.async_load(), {'old':True})
        self.assertEqual(len(list(self.path.parent.glob('.shs_energy.entry.*'))), 1)

    async def test_cancelled_write_settles_before_another_write_can_start(self):
        started, finish = threading.Event(), threading.Event()
        write = self.store._write
        def blocked(data):
            write(data)
            started.set()
            finish.wait(5)
        with patch.object(self.store, '_write', side_effect=blocked):
            first = asyncio.create_task(self.store.async_save({'first':True}))
            await asyncio.to_thread(started.wait, 2)
            first.cancel()
            await asyncio.sleep(0)
            self.assertFalse(first.done())
            finish.set()
            with self.assertRaises(asyncio.CancelledError):
                await first
        self.assertEqual(await self.store.async_load(), {'first':True})

    async def test_write_snapshot_is_private_and_never_deepcopies_the_input(self):
        class NoCopy(dict):
            def __deepcopy__(self, memo):
                raise AssertionError('serialized records do not need an object-graph copy')
        data=NoCopy(nested={'values':[1]})
        entered,finish=threading.Event(),threading.Event()
        write=self.store._write
        def blocked(snapshot):
            entered.set()
            finish.wait(5)
            write(snapshot)
        with patch.object(self.store,'_write',side_effect=blocked):
            saving=asyncio.create_task(self.store.async_save(data))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait,2))
                data['nested']['values'].append(2)
            finally:
                finish.set()
            await saving
        self.assertEqual(await self.store.async_load(),{'nested':{'values':[1]}})
        self.assertEqual(json.loads(self.path.read_bytes())['minor_version'],3)

    async def test_cancel_after_replace_reloads_committed_progress_before_the_next_merge(self):
        record=DurableRecord(self.store,json.dumps,json.loads)
        await record.async_read()
        replaced,finish=threading.Event(),threading.Event()
        write=self.store._write
        def blocked(snapshot):
            write(snapshot)
            replaced.set()
            finish.wait(5)
        with patch.object(self.store,'_write',side_effect=blocked):
            saving=asyncio.create_task(record.async_save({'cursor':'committed'}))
            try:
                self.assertTrue(await asyncio.to_thread(replaced.wait,2))
                saving.cancel()
            finally:
                finish.set()
            with self.assertRaises(asyncio.CancelledError):
                await saving
        self.assertEqual(await record.async_read(),{'cursor':'committed'})
        draft=await record.async_load()
        draft['unrelated']='kept'
        await record.async_save(draft)
        self.assertEqual(await self.store.async_load(),{'cursor':'committed','unrelated':'kept'})

    async def test_invalid_envelope_fails_without_overwriting_source(self):
        self.path.write_text('{}')
        with self.assertRaises(ValueError):
            await self.store.async_save({})
        self.assertEqual(self.path.read_text(), '{}')

    async def test_delayed_batch_uses_latest_data_and_flush_cancels_pending_timer(self):
        data = {'sample':1}
        self.store.async_delay_save(lambda:dict(data),.01)
        data['sample'] = 2
        self.store.async_delay_save(lambda:dict(data),.01)
        await asyncio.sleep(.03)
        await self.store.async_close()
        self.assertEqual(await self.store.async_load(),{'sample':2})
        self.store.async_delay_save(lambda:{'old_delayed':True},.01)
        await self.store.async_save({'clean_stop':True})
        await asyncio.sleep(.03)
        self.assertEqual(await self.store.async_load(),{'clean_stop':True})
