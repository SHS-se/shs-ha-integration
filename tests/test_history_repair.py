"""A history repair sends only the hours that differ, and says what is outstanding (history_repair.py).

Every reading here is synthetic.
"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

from test_heating_history import START, source_fixture
from household_fixture import Rig
from shs_core import history_repair as hr
from shs_core import room_thermometers as rt
from shs_core.heating_history import accepted_heating_cursor

HOUR = timedelta(hours=1)
END = START + timedelta(days=30)


def iso(at):
    return at.isoformat()


class Store:
    def __init__(self, value=None, fails=False):
        self.value, self.fails, self.saves = value, fails, 0

    async def async_load(self):
        if self.fails:
            raise OSError("synthetic disk")
        return self.value

    async def async_save(self, value):
        if self.fails:
            raise OSError("synthetic disk")
        self.value, self.saves = value, self.saves + 1


def room_row(room, at, value):
    return {"room_key": room, "source_key": room, "start": iso(at), "duration_s": 3600, "room_temperature_c": value}


def probe_row(at, value):
    return {"start": iso(at), "duration_s": 3600, "probes": [{"source_key": "probe", "mean": value, "unchanged": False}]}


class PureTests(unittest.TestCase):
    def test_only_whole_old_hours_read_by_nothing_else_are_compared(self):
        window = [iso(END - timedelta(days=4, hours=2)), iso(END - timedelta(days=2))]
        other = [[iso(END - timedelta(days=4)), iso(END - timedelta(days=4) + 2 * HOUR)]]
        hours = hr.checked_hours(window, other, END)
        self.assertEqual(hours[0], END - timedelta(days=4, hours=2))
        # Newer than three days, or read by another window, is always sent whole.
        self.assertEqual(hours[-1], END - timedelta(days=3) - HOUR)
        self.assertNotIn(END - timedelta(days=4), hours)
        self.assertNotIn(END - timedelta(days=4) + HOUR, hours)
        self.assertEqual(len(hours), 24)
        self.assertEqual(hr.checked_hours(["never", iso(END)], [], END), [])

    def test_a_fingerprint_changes_with_any_reading_of_its_hour_and_nothing_else(self):
        at = END - timedelta(days=10)
        rows = [room_row("room_a", at, 20.0), room_row("room_b", at + HOUR, 19.0)]
        probes = [probe_row(at, 20.0)]
        prints = hr.hour_fingerprints(rows, probes, [at, at + HOUR, at + 2 * HOUR])
        self.assertEqual(prints, hr.hour_fingerprints(list(reversed(rows)), probes, [at, at + HOUR, at + 2 * HOUR]))
        changed = hr.hour_fingerprints(rows, [probe_row(at, 20.1)], [at, at + HOUR, at + 2 * HOUR])
        self.assertNotEqual(prints[iso(at)], changed[iso(at)])
        self.assertEqual(prints[iso(at + HOUR)], changed[iso(at + HOUR)])
        # An hour with nothing in it has a fingerprint of its own.
        self.assertEqual(len(prints[iso(at + 2 * HOUR)]), hr.FINGERPRINT_CHARS)
        self.assertEqual(hr.without_hours(rows, {iso(at)}), rows[1:])

    def test_a_repair_queued_from_nothing_outstanding_counts_afresh_and_one_added_to_it_does_not(self):
        evidence = {"repair_progress": {"since": "earlier", "checked_hours": 9}}
        hr.queue(evidence, hr.REPAIR, iso(END - timedelta(days=9)), iso(END - timedelta(days=5)), END)
        self.assertEqual(evidence["repair_progress"], {"since": iso(END), "checked_hours": 0, "unchanged_hours": 0, "sent_hours": 0})
        evidence["repair_progress"]["checked_hours"] = 5
        hr.queue(evidence, hr.REPAIR, iso(END - timedelta(days=6)), iso(END - timedelta(days=4)), END + HOUR)
        self.assertEqual(evidence["repair_progress"]["checked_hours"], 5)
        self.assertEqual(evidence[hr.REPAIR], [[iso(END - timedelta(days=9)), iso(END - timedelta(days=4))]])
        hr.settle(evidence, hr.REPAIR, iso(END - timedelta(days=9)), iso(END - timedelta(days=8)))
        view = hr.status(evidence, ledger_hours=48)
        self.assertEqual((view["outstanding_days"], view["outstanding_from"], view["ledger_days"]),
                         (4.0, iso(END - timedelta(days=8)), 2.0))
        counted = hr.progress(evidence, {"baseline": False, "checked": 24, "unchanged": 20, "sent": 4}, END)
        self.assertEqual({k: counted["repair_progress"][k] for k in ("checked_hours", "unchanged_hours", "sent_hours")},
                         {"checked_hours": 29, "unchanged_hours": 20, "sent_hours": 4})
        self.assertEqual(hr.status(None)["outstanding_days"], 0)

    def test_a_check_is_settled_only_by_a_receipt_for_every_probe_and_no_failed_read(self):
        window = [iso(END - timedelta(days=9)), iso(END - timedelta(days=8))]
        pending = {"probe_capture": {"repair_window": window, "read_failed_windows": []}}
        self.assertTrue(hr.acknowledged({"heating_probe_observations_accepted": 2}, [1, 2], pending))
        self.assertFalse(hr.acknowledged({"heating_probe_observations_accepted": 1}, [1, 2], pending))
        self.assertFalse(hr.acknowledged({}, [1, 2], pending))
        pending["probe_capture"]["read_failed_windows"] = [window]
        self.assertFalse(hr.acknowledged({"heating_probe_observations_accepted": 2}, [1, 2], pending))

    def test_a_backend_holds_its_history_only_once_every_room_has_sent_it(self):
        settled = {"before": iso(END - timedelta(days=400)), "accepted_until": iso(END)}
        self.assertTrue(hr.rooms_settled({"rooms": {"a": settled}}, END))
        self.assertFalse(hr.rooms_settled({"rooms": {"a": settled, "b": dict(settled, before=iso(END - timedelta(days=30)))}}, END))
        self.assertFalse(hr.rooms_settled({"rooms": {"a": dict(settled, accepted_until=iso(END - timedelta(days=1)))}}, END))
        self.assertFalse(hr.rooms_settled({}, END))

    def test_the_baseline_is_never_uploaded_so_a_failure_leaves_it_to_be_read_again(self):
        window = [iso(END - timedelta(days=9)), iso(END - timedelta(days=8))]
        evidence = {hr.BASELINE: [window]}
        pending = {"rooms": {}, "probe_evidence": evidence,
                   "probe_capture": {"windows": [window], "read_failed_windows": [], "repair_window": None, "baseline_window": window}}
        reply = {"heating_observations_accepted": 0, "heating_observations_accepted_by_source": [],
                 "heating_probe_observations_accepted": 0}
        settled = accepted_heating_cursor(reply, [], pending, probe_observations=[])
        self.assertEqual(settled["probe_evidence"][hr.BASELINE], [])
        lost = accepted_heating_cursor({**reply, "heating_probe_observations_accepted": 3}, [], pending, probe_observations=[])
        self.assertEqual(lost["probe_evidence"][hr.BASELINE], [window])
        self.assertEqual(lost["probe_evidence"].get("repair_windows", []), [])


class LedgerTests(unittest.IsolatedAsyncioTestCase):
    async def test_it_remembers_each_hour_prunes_the_oldest_and_survives_a_restart(self):
        store = Store()
        ledger = hr.HistoryLedger(store)
        old, at = END - timedelta(days=420), END - timedelta(days=9)
        await ledger.commit({iso(old): "a" * 12, iso(at): "b" * 12, iso(at + HOUR): "c" * 12}, END)
        again = hr.HistoryLedger(store)
        await again.load()
        self.assertEqual((len(again), again.known(at), again.known(old)), (2, "b" * 12, None))
        self.assertTrue(again.covers(at, at + 2 * HOUR))
        self.assertFalse(again.covers(at, at + 3 * HOUR))
        self.assertFalse(again.covers(at + timedelta(minutes=15), at + HOUR))

    async def test_a_ledger_that_cannot_be_read_or_written_only_means_more_is_sent(self):
        ledger = hr.HistoryLedger(Store(fails=True))
        with self.assertLogs("shs_core.history_repair", "WARNING"):
            await ledger.load()
            await ledger.commit({iso(END - timedelta(days=9)): "d" * 12}, END)
        self.assertEqual(len(ledger), 1)
        for written in ({"version": 2, "hours": {}}, {"version": 1, "hours": {"x": "y", "5": 7}}, "corrupt"):
            unreadable = hr.HistoryLedger(Store(written))
            await unreadable.load()
            self.assertEqual(len(unreadable), 0)


class HouseholdRepairTests(unittest.IsolatedAsyncioTestCase):
    """The real upload, with the Recorder's readings stood in for."""

    async def asyncSetUp(self):
        devices, mappings, rooms = source_fixture()
        self.devices = devices
        lists = rt.seeded({}, {room: value["temperature_entity_id"] for room, value in rooms.items()})
        self.rig = Rig(options={"rooms": rooms, "device_control_mappings": mappings}, now=END)
        self.h = self.rig.household
        self.h.ports = replace(self.h.ports, room_thermometers=lambda: lists)
        self.store = Store()
        self.h._history_ledger = hr.HistoryLedger(self.store)
        self.readings = {}
        self.calls = []

        async def capture(*, bindings, start, end, **_):
            self.calls.append((start, end))
            rows, probes, at = [], [], start
            while at < end:
                value = self.readings.get(at, 20.0)
                rows += [room_row(binding.room_key, at, value) for binding in bindings]
                probes.append(probe_row(at, value))
                at += HOUR
            return SimpleNamespace(observations=rows, probe_observations=probes, diagnostics={})

        self.h.capture_heating_history = capture
        self.lineage = {"revision": "synthetic", "assignments": []}
        _, _, pending = await self.h._heating_history_upload(self.rig.options, devices, END, None, lineage=self.lineage)
        self.cursor = accepted_heating_cursor(self.reply([], []), [], pending, probe_observations=[])
        for room in self.cursor["rooms"].values():
            room["before"] = iso(END - timedelta(days=400))
        self.window = [iso(END - timedelta(days=10)), iso(END - timedelta(days=10) + 8 * HOUR)]

    @staticmethod
    def reply(rows, probes):
        sources = {}
        for row in rows:
            sources[(row["room_key"], row["source_key"])] = sources.get((row["room_key"], row["source_key"]), 0) + 1
        return {"heating_observations_accepted": len(rows), "heating_probe_observations_accepted": len(probes),
                "heating_observations_accepted_by_source": [{"room_key": r, "source_key": s, "accepted": n}
                                                            for (r, s), n in sources.items()]}

    def in_window(self, rows, window):
        start, end = datetime.fromisoformat(window[0]), datetime.fromisoformat(window[1])
        return [row for row in rows if start <= datetime.fromisoformat(row["start"]) < end]

    async def upload(self, **kwargs):
        rows, probes, pending = await self.h._heating_history_upload(
            self.rig.options, self.devices, END, self.cursor, lineage=self.lineage, **kwargs)
        reply = self.reply(rows, probes)
        accepted = accepted_heating_cursor(reply, rows, pending, self.cursor, probe_observations=probes)
        self.cursor = await self.h.settle_history_check(accepted, reply, probes, pending, END)
        return rows, probes, pending

    async def test_a_repair_sends_every_hour_once_then_only_the_hours_that_differ(self):
        hr.queue(self.cursor["probe_evidence"], hr.REPAIR, *self.window, END)
        rows, probes, pending = await self.upload()
        self.assertEqual(pending["repair_check"]["window"], self.window)
        self.assertEqual({k: pending["repair_check"][k] for k in ("checked", "unchanged", "sent")},
                         {"checked": 8, "unchanged": 0, "sent": 8})
        self.assertEqual(len(self.in_window(probes, self.window)), 8)
        self.assertEqual(len(self.store.value["hours"]), 8)
        self.assertEqual(self.cursor["probe_evidence"][hr.REPAIR], [])

        # Something about a thermometer changes and the same hours are read again: one reads differently.
        changed = datetime.fromisoformat(self.window[0]) + 3 * HOUR
        self.readings[changed] = 20.4
        hr.queue(self.cursor["probe_evidence"], hr.REPAIR, *self.window, END)
        rows, probes, pending = await self.upload()
        self.assertEqual({k: pending["repair_check"][k] for k in ("checked", "unchanged", "sent")},
                         {"checked": 8, "unchanged": 7, "sent": 1})
        self.assertEqual([row["start"] for row in self.in_window(probes, self.window)], [iso(changed)])
        self.assertEqual({row["start"] for row in self.in_window(rows, self.window)}, {iso(changed)})
        # The routine hours of the upload are sent as always.
        self.assertTrue([row for row in rows if datetime.fromisoformat(row["start"]) >= END - 3 * HOUR])
        self.assertEqual(self.cursor["probe_evidence"][hr.REPAIR], [])
        progress = self.cursor["probe_evidence"]["repair_progress"]
        self.assertEqual((progress["checked_hours"], progress["unchanged_hours"], progress["sent_hours"]), (8, 7, 1))
        self.assertEqual(self.h.history_repair["outstanding_days"], 0)

        # Nothing differs: nothing of the repair is sent, and it is still settled.
        hr.queue(self.cursor["probe_evidence"], hr.REPAIR, *self.window, END)
        rows, probes, pending = await self.upload()
        self.assertEqual(self.in_window(rows + probes, self.window), [])
        self.assertEqual(pending["repair_check"]["sent"], 0)
        self.assertEqual(self.cursor["probe_evidence"][hr.REPAIR], [])

    async def test_an_upload_that_is_not_confirmed_remembers_nothing_and_leaves_the_repair_outstanding(self):
        hr.queue(self.cursor["probe_evidence"], hr.REPAIR, *self.window, END)
        rows, probes, pending = await self.h._heating_history_upload(
            self.rig.options, self.devices, END, self.cursor, lineage=self.lineage)
        reply = {**self.reply(rows, probes), "heating_probe_observations_accepted": 0}
        accepted = accepted_heating_cursor(reply, rows, pending, self.cursor, probe_observations=probes)
        accepted = await self.h.settle_history_check(accepted, reply, probes, pending, END)
        self.assertIsNone(self.store.value)
        self.assertTrue(accepted["probe_evidence"][hr.REPAIR])

    async def test_a_stretch_the_ledger_knows_is_checked_in_longer_steps_by_the_drain(self):
        start = datetime.fromisoformat(self.window[0])
        long_window = [self.window[0], iso(start + 40 * HOUR)]
        hr.queue(self.cursor["probe_evidence"], hr.REPAIR, *long_window, END)
        # Not yet known: the usual length, 24 hours for this one-room home.
        _, _, unknown = await self.h._heating_history_upload(self.rig.options, self.devices, END, self.cursor,
                                                             lineage=self.lineage, check_hours=30)
        self.assertEqual(unknown["repair_check"]["window"], [long_window[0], iso(start + 24 * HOUR)])
        await self.h._history_ledger.commit({iso(start + i * HOUR): "e" * 12 for i in range(30)}, END)
        _, _, known = await self.h._heating_history_upload(self.rig.options, self.devices, END, self.cursor,
                                                           lineage=self.lineage, check_hours=30)
        self.assertEqual(known["repair_check"]["window"], [long_window[0], iso(start + 30 * HOUR)])
        self.assertEqual(known["repair_check"]["sent"], 30, "every hour differs from the synthetic ledger")
        # The routine exchange keeps the usual length.
        _, _, routine = await self.h._heating_history_upload(self.rig.options, self.devices, END, self.cursor, lineage=self.lineage)
        self.assertEqual(routine["repair_check"]["window"], [long_window[0], iso(start + 24 * HOUR)])

    async def test_the_drain_reads_a_baseline_once_and_the_routine_exchange_never_does(self):
        self.cursor["rooms"] = {room: dict(value, accepted_until=iso(END)) for room, value in self.cursor["rooms"].items()}
        _, _, routine = await self.h._heating_history_upload(self.rig.options, self.devices, END, self.cursor, lineage=self.lineage)
        self.assertNotIn("repair_check", routine)
        rows, probes, pending = await self.h._heating_history_upload(
            self.rig.options, self.devices, END, self.cursor, lineage=self.lineage, check_hours=hr.CHECK_HOURS)
        check = pending["repair_check"]
        self.assertTrue(check["baseline"])
        self.assertEqual(check["window"][0], iso(END - timedelta(days=400)))
        # One room: the usual 24 hours, longer than the drain's twelve.
        self.assertEqual((check["checked"], check["sent"]), (24, 0))
        # Nothing of the baseline is uploaded.
        self.assertEqual(self.in_window(rows + probes, check["window"]), [])
        self.assertEqual(pending["probe_evidence"]["ledger_baseline"], iso(END))
        reply = self.reply(rows, probes)
        accepted = accepted_heating_cursor(reply, rows, pending, self.cursor, probe_observations=probes)
        accepted = await self.h.settle_history_check(accepted, reply, probes, pending, END)
        self.assertEqual(len(self.store.value["hours"]), 24)
        self.assertEqual(accepted["probe_evidence"][hr.BASELINE][0][0], iso(END - timedelta(days=400) + 24 * HOUR))
        self.assertEqual(accepted["probe_evidence"]["repair_progress"]["baseline_hours"], 24)
        view = self.h.history_repair
        self.assertEqual((view["outstanding_days"], view["baseline_checked_days"]), (0, 1.0))
        self.assertGreater(view["baseline_outstanding_days"], 390)
        # It is started only once, even when its ledger is later lost.
        self.h._history_ledger = hr.HistoryLedger(Store())
        accepted["probe_evidence"][hr.BASELINE] = []
        self.cursor = accepted
        _, _, again = await self.h._heating_history_upload(self.rig.options, self.devices, END, self.cursor,
                                                           lineage=self.lineage, check_hours=hr.CHECK_HOURS)
        self.assertNotIn("repair_check", again)

    async def test_no_baseline_while_a_room_has_not_sent_its_history(self):
        self.cursor["rooms"] = {room: dict(value, accepted_until=iso(END), before=iso(END - timedelta(days=20)))
                                for room, value in self.cursor["rooms"].items()}
        _, _, pending = await self.h._heating_history_upload(self.rig.options, self.devices, END, self.cursor,
                                                             lineage=self.lineage, check_hours=hr.CHECK_HOURS)
        self.assertFalse(pending["probe_evidence"].get(hr.BASELINE))
        self.assertNotIn("ledger_baseline", pending["probe_evidence"])


if __name__ == "__main__":
    unittest.main()
