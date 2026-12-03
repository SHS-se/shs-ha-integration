"""Hourly room humidity sent with the heating history. Synthetic rooms and readings only."""
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).parents[1] / "custom_components" / "shs_energy"))

from shs_core.household_ports import HouseholdReadError
from shs_core.room_humidity import (HISTORY_DAYS, NEW_HOURS, OLDER_DAYS, accepted_humidity_cursor, capture_room_humidity,
                                    hourly_humidity, humidity_hours, humidity_run, humidity_sensors, humidity_windows)

END = datetime(2026, 12, 3, 10, 30, tzinfo=timezone.utc)
WHOLE = END.replace(minute=0)
HOUR = timedelta(hours=1)


def rows(start, values, highest=2.0):
    return [{"start": (start + index * HOUR).timestamp(), "end": (start + (index + 1) * HOUR).timestamp(),
             "mean": value, "max": value + highest} for index, value in enumerate(values) if value is not None]


class History:
    """Recorder statistics for the entities and hours it was given, and a record of what was asked."""
    def __init__(self, series):
        self.series, self.calls = series, []

    async def statistics(self, start, end, entities, period, units, kinds):
        self.calls.append((start, end, sorted(entities), period, units, sorted(kinds)))
        return {entity: [row for row in self.series.get(entity, []) if start.timestamp() <= row["start"] < end.timestamp()]
                for entity in entities}


class SensorTests(unittest.TestCase):
    def test_only_rooms_that_name_a_humidity_sensor_are_read(self):
        rooms = {"study": {"temperature_entity_id": "sensor.study_temperature", "humidity_entity_id": "sensor.study_humidity"},
                 "hall": {"temperature_entity_id": "sensor.hall_temperature"}, "bath": {"humidity_entity_id": ""}, "odd": None}
        self.assertEqual(humidity_sensors(rooms), {"study": "sensor.study_humidity"})
        self.assertEqual(humidity_sensors(None), {})


class WindowTests(unittest.TestCase):
    def test_a_new_room_reads_its_newest_hours_and_one_piece_of_older_history(self):
        windows = humidity_windows(None, {"study": "sensor.study_humidity"}, END)
        newest_from = WHOLE - NEW_HOURS * HOUR
        self.assertEqual(windows, {"study": {"newest": (newest_from, WHOLE),
                                             "older": (newest_from - timedelta(days=OLDER_DAYS), newest_from)}})

    def test_a_known_room_reads_from_its_last_confirmed_hour_and_its_next_older_piece(self):
        cursor = {"rooms": {"study": {"entity": "sensor.study_humidity", "sent_until": (WHOLE - 2 * HOUR).isoformat(),
                                      "older_before": (WHOLE - timedelta(days=100)).isoformat()}}}
        windows = humidity_windows(cursor, {"study": "sensor.study_humidity"}, END)
        self.assertEqual(windows["study"]["newest"], (WHOLE - 2 * HOUR, WHOLE))
        self.assertEqual(windows["study"]["older"], (WHOLE - timedelta(days=100 + OLDER_DAYS), WHOLE - timedelta(days=100)))

    def test_hours_recorded_while_shs_was_not_running_are_still_read(self):
        cursor = {"rooms": {"study": {"entity": "sensor.study_humidity", "sent_until": (WHOLE - timedelta(days=5)).isoformat(),
                                      "older_before": (WHOLE - timedelta(days=HISTORY_DAYS)).isoformat()}}}
        self.assertEqual(humidity_windows(cursor, {"study": "sensor.study_humidity"}, END),
                         {"study": {"newest": (WHOLE - timedelta(days=5), WHOLE)}})

    def test_a_sensor_silent_for_months_costs_one_bounded_read(self):
        cursor = {"rooms": {"study": {"entity": "sensor.study_humidity", "sent_until": (WHOLE - timedelta(days=200)).isoformat(),
                                      "older_before": (WHOLE - timedelta(days=HISTORY_DAYS)).isoformat()}}}
        self.assertEqual(humidity_windows(cursor, {"study": "sensor.study_humidity"}, END)["study"]["newest"],
                         (WHOLE - timedelta(days=OLDER_DAYS), WHOLE))

    def test_older_history_stops_at_the_reach_of_the_heating_history(self):
        oldest = WHOLE - timedelta(days=HISTORY_DAYS)
        cursor = {"rooms": {"study": {"entity": "sensor.study_humidity", "sent_until": WHOLE.isoformat(),
                                      "older_before": (oldest + timedelta(days=3)).isoformat()}}}
        self.assertEqual(humidity_windows(cursor, {"study": "sensor.study_humidity"}, END),
                         {"study": {"older": (oldest, oldest + timedelta(days=3))}})
        cursor["rooms"]["study"]["older_before"] = oldest.isoformat()
        self.assertEqual(humidity_windows(cursor, {"study": "sensor.study_humidity"}, END), {})

    def test_a_changed_sensor_starts_that_room_again_and_no_other(self):
        done = {"sent_until": WHOLE.isoformat(), "older_before": (WHOLE - timedelta(days=HISTORY_DAYS)).isoformat()}
        cursor = {"rooms": {"study": {"entity": "sensor.old_humidity", **done}, "bath": {"entity": "sensor.bath_humidity", **done}}}
        windows = humidity_windows(cursor, {"study": "sensor.study_humidity", "bath": "sensor.bath_humidity"}, END)
        self.assertEqual(sorted(windows), ["study"])
        self.assertEqual(sorted(windows["study"]), ["newest", "older"])


class ReadingTests(unittest.TestCase):
    def test_an_hour_without_a_statistic_is_unknown_and_never_an_error(self):
        start = WHOLE - 5 * HOUR
        values = hourly_humidity(rows(start, [41.0, None, 43.5, None, None]), start, WHOLE)
        self.assertEqual(humidity_run("study", values, start, WHOLE), {"room_key": "study", "start": start.isoformat(),
            "mean_pct": [41.0, None, 43.5], "max_pct": [43.0, None, 45.5]})
        self.assertIsNone(humidity_run("study", {}, start, WHOLE))

    def test_readings_that_are_not_a_relative_humidity_are_left_out(self):
        start = WHOLE - 6 * HOUR
        odd = [{"start": start.timestamp(), "mean": 120.0, "max": 130.0}, {"start": (start + HOUR).timestamp(), "mean": float("nan")},
               {"start": (start + 2 * HOUR).timestamp(), "mean": "50"}, {"start": (start + 3 * HOUR).timestamp() + 60, "mean": 50.0},
               {"start": (start + 4 * HOUR).timestamp(), "mean": 50.0, "max": 140.0}, {"start": (start + 5 * HOUR).timestamp(), "mean": 51.0, "max": 40.0},
               None, {"start": (WHOLE + HOUR).timestamp(), "mean": 50.0}]
        self.assertEqual(hourly_humidity(odd, start, WHOLE), {start + 4 * HOUR: (50.0, None), start + 5 * HOUR: (51.0, None)})


class CaptureTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_first_capture_sends_the_newest_hours_and_a_piece_of_older_history(self):
        newest_from = WHOLE - NEW_HOURS * HOUR
        history = History({"sensor.study_humidity": rows(newest_from - 3 * HOUR, [40.0] * (NEW_HOURS + 3))})
        runs, pending = await capture_room_humidity(history, None, {"study": "sensor.study_humidity"}, END)
        self.assertEqual([(run["start"], len(run["mean_pct"])) for run in runs],
                         [(newest_from.isoformat(), NEW_HOURS), ((newest_from - 3 * HOUR).isoformat(), 3)])
        self.assertEqual(pending, {"rooms": {"study": {"entity": "sensor.study_humidity", "sent_until": WHOLE.isoformat(),
            "older_before": (newest_from - timedelta(days=OLDER_DAYS)).isoformat()}}})
        self.assertEqual(humidity_hours(runs), NEW_HOURS + 3)
        self.assertTrue(all(call[3:] == ("hour", None, ["max", "mean"]) for call in history.calls))

    async def test_a_late_newest_hour_is_read_again_and_an_old_gap_is_not(self):
        newest_from = WHOLE - NEW_HOURS * HOUR
        # The last two hours have no statistic yet, and the older piece has none at all.
        history = History({"sensor.study_humidity": rows(newest_from, [40.0] * (NEW_HOURS - 2))})
        runs, pending = await capture_room_humidity(history, None, {"study": "sensor.study_humidity"}, END)
        marks = pending["rooms"]["study"]
        self.assertEqual(marks["sent_until"], (WHOLE - 2 * HOUR).isoformat())
        self.assertEqual(marks["older_before"], (newest_from - timedelta(days=OLDER_DAYS)).isoformat())
        accepted = accepted_humidity_cursor({"room_humidity_accepted": NEW_HOURS - 2}, runs, pending)
        history.series["sensor.study_humidity"] = rows(newest_from, [40.0] * NEW_HOURS)
        runs, pending = await capture_room_humidity(history, accepted, {"study": "sensor.study_humidity"}, END)
        self.assertEqual([(run["start"], run["mean_pct"]) for run in runs], [((WHOLE - 2 * HOUR).isoformat(), [40.0, 40.0])])

    async def test_a_sensor_with_no_readings_sends_nothing_and_still_moves_on(self):
        history = History({})
        runs, pending = await capture_room_humidity(history, None, {"study": "sensor.study_humidity"}, END)
        self.assertEqual(runs, [])
        # Nothing was sent, so nothing waits for the website.
        self.assertEqual(accepted_humidity_cursor({}, runs, pending), pending)
        self.assertEqual(pending["rooms"]["study"]["sent_until"], (WHOLE - NEW_HOURS * HOUR).isoformat())

    async def test_a_room_that_no_longer_names_a_sensor_is_forgotten_and_others_keep_their_marks(self):
        done = {"sent_until": WHOLE.isoformat(), "older_before": (WHOLE - timedelta(days=HISTORY_DAYS)).isoformat()}
        cursor = {"rooms": {"study": {"entity": "sensor.study_humidity", **done}, "bath": {"entity": "sensor.bath_humidity", **done}}}
        history = History({})
        runs, pending = await capture_room_humidity(history, cursor, {"bath": "sensor.bath_humidity"}, END)
        self.assertEqual((runs, pending, history.calls), ([], {"rooms": {"bath": cursor["rooms"]["bath"]}}, []))

    async def test_the_marks_move_only_when_the_website_confirms_every_hour_sent(self):
        history = History({"sensor.study_humidity": rows(WHOLE - 3 * HOUR, [40.0, 41.0, 42.0])})
        runs, pending = await capture_room_humidity(history, None, {"study": "sensor.study_humidity"}, END)
        self.assertIsNone(accepted_humidity_cursor({}, runs, pending))
        self.assertIsNone(accepted_humidity_cursor({"room_humidity_accepted": None}, runs, pending))
        self.assertIsNone(accepted_humidity_cursor({"room_humidity_accepted": 2}, runs, pending))
        self.assertEqual(accepted_humidity_cursor({"room_humidity_accepted": 3}, runs, pending), pending)
        self.assertIsNone(accepted_humidity_cursor({"room_humidity_accepted": 3}, runs, None))


class ExchangeTests(unittest.IsolatedAsyncioTestCase):
    """Humidity rides on the planning exchange and can never hold it up."""
    def setUp(self):
        import test_planning_jobs as jobs
        jobs.PlanningJobTests.setUp(self)
        self.h._heating_history_upload = AsyncMock(return_value=(None, None, None))
        # No job is left pending, so every push in a test is a new exchange.
        self.h.client.submit_optimisation.return_value = {}
        self.h.resolved_options = lambda: {**self.rig.options, "rooms": {"study": {"humidity_entity_id": "sensor.study_humidity"}}}
        whole = self.rig.now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        self.history = History({"sensor.study_humidity": rows(whole - 3 * HOUR, [40.0, 41.0, 42.0])})
        self.h.ports = replace(self.h.ports, history=self.history)

    def sent(self):
        return self.h.client.submit_optimisation.call_args.args[0].get("room_humidity")

    async def test_nothing_is_read_until_the_website_says_it_stores_humidity(self):
        await self.h.async_optimisation_push(force_plan=True)
        self.assertEqual((self.history.calls, self.sent()), ([], None))
        self.assertNotIn("room_humidity_supported", self.rig.records.saved)
        self.h.client.submit_optimisation.return_value = {"room_humidity_supported": True}
        await self.h.async_optimisation_push(force_plan=True)
        self.assertIs(self.rig.records.saved["room_humidity_supported"], True)
        self.assertEqual((self.history.calls, self.sent()), ([], None))

    async def test_humidity_is_sent_and_its_marks_kept_once_confirmed(self):
        self.rig.records.saved["room_humidity_supported"] = True
        self.h.client.submit_optimisation.return_value = {"room_humidity_supported": True, "room_humidity_accepted": 3}
        await self.h.async_optimisation_push(force_plan=True)
        self.assertEqual([run["mean_pct"] for run in self.sent()], [[40.0, 41.0, 42.0]])
        self.assertEqual(self.rig.records.saved["room_humidity_cursor"]["rooms"]["study"]["entity"], "sensor.study_humidity")

    async def test_unconfirmed_humidity_keeps_its_marks_and_is_read_again(self):
        self.rig.records.saved["room_humidity_supported"] = True
        self.h.client.submit_optimisation.return_value = {"room_humidity_accepted": None}
        await self.h.async_optimisation_push(force_plan=True)
        self.assertNotIn("room_humidity_cursor", self.rig.records.saved)
        await self.h.async_optimisation_push(force_plan=True)
        self.assertEqual([run["mean_pct"] for run in self.sent()], [[40.0, 41.0, 42.0]])

    async def test_humidity_that_cannot_be_read_never_stops_or_marks_the_exchange(self):
        self.rig.records.saved["room_humidity_supported"] = True
        for failure in (HouseholdReadError("recorder busy"), TimeoutError(), TypeError("unexpected rows")):
            self.history.statistics = AsyncMock(side_effect=failure)
            self.h.client.submit_optimisation.reset_mock()
            await self.h.async_optimisation_push(force_plan=True)
            self.h.client.submit_optimisation.assert_awaited_once()
            self.assertIsNone(self.sent())
            self.assertNotIn("room_humidity_cursor", self.rig.records.saved)

    async def test_an_exchange_that_answers_a_replan_request_reads_no_humidity(self):
        self.rig.records.saved["room_humidity_supported"] = True
        await self.h.async_optimisation_push(force_plan=True, replan_request_id="request")
        self.assertEqual((self.history.calls, self.sent()), ([], None))


if __name__ == "__main__":
    unittest.main()
