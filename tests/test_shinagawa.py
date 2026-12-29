import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import ANY, Mock, call, patch
import monitor_shinagawa as monitor


class IsolatedCooldownTestCase(unittest.TestCase):
    """リポジトリにコミットされた実際の待機状態にテストが左右されないようにする。"""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        patcher = patch.object(monitor, "RATE_LIMIT_FILE",
                               str(Path(directory.name) / "cooldown.json"))
        patcher.start()
        self.addCleanup(patcher.stop)


class ShinagawaFailureTests(IsolatedCooldownTestCase):
    def scan_all(self):
        return monitor.scan_availability(monitor.planned_slots(monitor.datetime.now(monitor.JST)))


    @patch.object(monitor, "save_state")
    @patch.object(monitor, "notify_slack")
    @patch.object(monitor, "scan_availability")
    def test_cooldown_skips_successfully_then_resumes(self, scan, notify, save):
        with patch.object(monitor.time, "time", return_value=1000):
            until = monitor.record_rate_limit(None)
        with patch.object(monitor.time, "time", return_value=until - 1):
            monitor.main()   # SystemExit にならない
        scan.assert_not_called()
        notify.assert_not_called()
        save.assert_not_called()

        scan.return_value = set()
        with patch.object(monitor.time, "time", return_value=until), \
                patch.object(monitor, "load_previous", return_value=set()):
            monitor.main()
        scan.assert_called_once()

    @patch.object(monitor, "save_state")
    @patch.object(monitor, "notify_slack")
    @patch.object(monitor, "scan_availability", side_effect=RuntimeError("empty"))
    def test_scan_failure_fails_without_notification_or_state(self, scan, notify, save):
        with self.assertRaises(SystemExit) as result:
            monitor.main()
        self.assertEqual(result.exception.code, 1)
        notify.assert_not_called()
        save.assert_not_called()

    @patch.dict(os.environ, {}, clear=True)
    @patch.object(monitor, "save_state")
    @patch.object(monitor, "load_previous", return_value=set())
    @patch.object(monitor, "scan_availability", return_value={"2026-11-12 19:00"})
    def test_missing_slack_token_does_not_advance_state(self, scan, load, save):
        with self.assertRaises(RuntimeError):
            monitor.main()
        save.assert_not_called()


    @patch.object(monitor.time, "sleep")
    @patch.object(monitor.requests, "Session")
    def test_category_and_exact_time_are_required(self, session, sleep):
        from datetime import date
        response = session.return_value.post.return_value
        response.json.return_value = {"availability_grid": {"code": "success", "data": [
            {"t": "2026-11-12T10:00:00Z", "a": True, "sc": monitor.COURT_CATEGORY_ID},
            {"t": "2026-11-12T11:00:00Z", "a": True, "sc": "other"},
            {"t": "2026-11-12T11:30:00Z", "a": True, "sc": monitor.COURT_CATEGORY_ID},
        ]}}
        with patch.object(monitor, "datetime") as fake_datetime, patch.object(monitor, "WINDOW_DAYS", 0):
            fake_datetime.side_effect = __import__("datetime").datetime
            fake_datetime.now.return_value = __import__("datetime").datetime(2026, 11, 12, 0, tzinfo=monitor.JST)
            self.assertEqual(self.scan_all(), {"2026-11-12 19:00"})
        body = session.return_value.post.call_args.kwargs["json"]
        self.assertEqual(body["service_category_ids"], [monitor.COURT_CATEGORY_ID])
        self.assertEqual(body["orders"], [])

    @patch.object(monitor.time, "sleep")
    @patch.object(monitor.requests, "Session")
    def test_retries_same_grid_request_after_timeout(self, session, sleep):
        from datetime import datetime

        post = session.return_value.post
        response = post.return_value
        response.status_code = 200
        response.json.return_value = {"availability_grid": {"code": "success", "data": [
            {"t": "2026-11-12T10:00:00Z", "a": True, "sc": monitor.COURT_CATEGORY_ID},
        ]}}
        events = Mock()
        events.attach_mock(post, "post")
        events.attach_mock(sleep, "sleep")
        post.side_effect = [monitor.requests.exceptions.ReadTimeout, response]
        with patch.object(monitor, "datetime", wraps=datetime) as clock, \
                patch.object(monitor, "WINDOW_DAYS", 0), \
                patch.object(monitor, "target_hours", return_value=[19]), \
                patch.object(monitor, "cooldown_until", return_value=0):
            clock.now.return_value = datetime(2026, 11, 12, 0, tzinfo=monitor.JST)
            self.assertEqual(self.scan_all(), {"2026-11-12 19:00"})
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0], post.call_args_list[1])
        request = call.post(monitor.GRID_URL, headers=ANY, timeout=30, json=ANY)
        self.assertEqual(events.method_calls, [
            request, call.sleep(3), request, call.sleep(monitor.REQUEST_INTERVAL),
        ])

    @patch.object(monitor.time, "sleep")
    @patch.object(monitor.requests, "Session")
    def test_weekend_hours_and_18_excluded(self, session, sleep):
        from datetime import date
        session.return_value.post.return_value.json.return_value = {"availability_grid": {"code": "success", "data": [
            {"t": "2026-11-14T03:00:00Z", "a": True, "sc": monitor.COURT_CATEGORY_ID},
            {"t": "2026-11-14T08:00:00Z", "a": True, "sc": monitor.COURT_CATEGORY_ID},
            {"t": "2026-11-14T09:00:00Z", "a": True, "sc": monitor.COURT_CATEGORY_ID},
        ]}}
        with patch.object(monitor, "datetime") as clock, patch.object(monitor, "WINDOW_DAYS", 0):
            clock.side_effect = __import__("datetime").datetime
            clock.now.return_value = __import__("datetime").datetime(2026, 11, 14, 0, tzinfo=monitor.JST)
            self.assertEqual(self.scan_all(), {"2026-11-14 12:00", "2026-11-14 17:00"})
        self.assertEqual(session.return_value.post.call_count, 1)

    @patch.object(monitor.time, "sleep")
    @patch.object(monitor.requests, "Session")
    def test_public_holiday_uses_weekend_hours(self, session, sleep):
        from datetime import date
        session.return_value.post.return_value.json.return_value = {"availability_grid": {"code": "success", "data": [
            {"t": "2026-11-23T03:00:00Z", "a": True, "sc": monitor.COURT_CATEGORY_ID},
        ]}}
        with patch.object(monitor, "datetime") as clock, patch.object(monitor, "WINDOW_DAYS", 0):
            clock.side_effect = __import__("datetime").datetime
            clock.now.return_value = __import__("datetime").datetime(2026, 11, 23, 0, tzinfo=monitor.JST)
            self.assertEqual(self.scan_all(), {"2026-11-23 12:00"})
        self.assertEqual(session.return_value.post.call_count, 1)


    @patch.object(monitor, "record_rate_limit", return_value=1800000000)
    @patch.object(monitor.time, "sleep")
    @patch.object(monitor.requests, "Session")
    def test_rate_limit_stops_without_retry(self, session, sleep, record):
        from datetime import datetime
        response = session.return_value.post.return_value
        response.status_code = 429
        response.headers = {"Retry-After": "120"}
        with patch.object(monitor, "datetime") as clock, patch.object(monitor, "WINDOW_DAYS", 0):
            clock.side_effect = datetime
            clock.now.return_value = datetime(2026, 11, 12, 0, tzinfo=monitor.JST)
            with self.assertRaisesRegex(RuntimeError, "429.*checked=0.*120"):
                self.scan_all()
        self.assertEqual(session.return_value.post.call_count, 1)
        sleep.assert_not_called()
        record.assert_called_once_with("120")

    @patch.object(monitor, "save_state")
    @patch.object(monitor, "notify_slack")
    @patch.object(monitor.time, "sleep")
    @patch.object(monitor.requests, "Session")
    def test_partial_batch_429_preserves_state_and_stops(self, session, sleep, notify, save):
        ok = Mock(status_code=200)
        ok.json.return_value = {"availability_grid": {"code": "success", "data": [{"t": "other", "a": True, "sc": monitor.COURT_CATEGORY_ID}]}}
        limited = Mock(status_code=429, headers={"Retry-After": "60"})
        post = session.return_value.post
        post.side_effect = [ok, limited]
        with self.assertRaises(SystemExit) as result:
            monitor.main()
        self.assertEqual(result.exception.code, 1)
        self.assertGreater(monitor.cooldown_until(), monitor.time.time())
        monitor.main()
        self.assertEqual(post.call_count, 2)
        notify.assert_not_called()
        save.assert_not_called()

    def test_rate_limit_cooldown_is_persisted_and_prevents_requests(self):
        import json
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as directory, patch.object(monitor, 'RATE_LIMIT_FILE', str(Path(directory) / 'cooldown.json')), \
             patch.object(monitor.time, 'time', return_value=1000), patch.object(monitor.requests, 'Session') as session:
            self.assertEqual(monitor.record_rate_limit('3600'), 4600)
            self.assertEqual(json.loads(Path(monitor.RATE_LIMIT_FILE).read_text())['until'], 4600)
            with self.assertRaisesRegex(RuntimeError, '429待機中'):
                self.scan_all()
            session.assert_not_called()

    @patch.object(monitor.time, "sleep")
    @patch.object(monitor.requests, "Session")
    def test_only_open_future_slots_are_requested(self, session, sleep):
        from datetime import datetime
        response = session.return_value.post.return_value
        response.json.return_value = {"availability_grid": {"code": "success", "data": [{"t": "other", "a": True, "sc": monitor.COURT_CATEGORY_ID}]}}
        with patch.object(monitor, "datetime") as clock, patch.object(monitor, "WINDOW_DAYS", 15):
            clock.side_effect = datetime
            clock.now.return_value = datetime(2026, 11, 12, 19, 30, tzinfo=monitor.JST)
            self.scan_all()
        bodies = [call.kwargs['json']['start_at'] for call in session.return_value.post.call_args_list]
        self.assertNotIn('2026-11-12T10:00:00Z', bodies)
        self.assertIn('2026-11-12T11:00:00Z', bodies)
        self.assertIn('2026-11-26T10:00:00Z', bodies)
        self.assertNotIn('2026-11-26T11:00:00Z', bodies)
        self.assertFalse(any(x.startswith('2026-11-27') for x in bodies))


class OpeningWindowTests(IsolatedCooldownTestCase):
    def at(self, *args):
        from datetime import datetime
        return datetime(*args, tzinfo=monitor.JST)

    def test_all_slots_every_quarter_hour(self):
        for minute in (0, 15, 30, 45):
            slots = monitor.planned_slots(self.at(2026, 12, 29, 12, minute))
            queries = list(monitor.grid_queries(slots))
            self.assertEqual(len(slots), 52)
            self.assertEqual(len(queries), 14)
            self.assertCountEqual(slots, [s for _, group in queries for s in group])
            for center, group in queries:
                self.assertTrue(all(abs(center.hour - s.hour) <= 3 for s in group))
                self.assertTrue(all(center.date() == s.date() for s in group))

    def test_new_opening_day_is_first_only_after_release(self):
        from datetime import timedelta
        for start in [self.at(2026, 12, 5, 12), self.at(2026, 12, 7, 19),
                      self.at(2026, 12, 28, 13)]:
            slot = start + monitor.BOOKING_LEAD
            self.assertNotIn(slot, monitor.planned_slots(start - timedelta(minutes=1)))
            for minute in (0, 15, 20):
                slots = monitor.planned_slots(start + timedelta(minutes=minute))
                self.assertIn(slot, next(monitor.grid_queries(slots))[1])
            self.assertIn(slot, monitor.planned_slots(start + timedelta(minutes=30)))

    @patch.object(monitor, "save_state")
    @patch.object(monitor, "notify_slack")
    @patch.object(monitor, "load_previous", return_value={
        "2026-12-28 19:00", "2027-01-12 19:00", "2026-12-29 20:00"})
    @patch.object(monitor, "scan_availability", return_value={"2026-12-30 20:00"})
    def test_keep_unchecked_drop_expired_and_notify_only_checked(self, scan, load, notify, save):
        from datetime import datetime
        with patch.object(monitor, "datetime", wraps=datetime) as clock:
            clock.now.return_value = self.at(2026, 12, 29, 12, 7)
            monitor.main()
        notify.assert_called_once_with({"2026-12-30 20:00"}, {"2026-12-29 20:00"})
        save.assert_called_once_with({"2027-01-12 19:00", "2026-12-30 20:00"})

    @patch.object(monitor.time, "sleep")
    @patch.object(monitor.requests, "Session")
    def test_one_query_per_day(self, session, sleep):
        from datetime import datetime
        post = session.return_value.post
        post.return_value.json.return_value = {"availability_grid": {"code": "success", "data": [{"t": "other", "a": True, "sc": monitor.COURT_CATEGORY_ID}]}}
        with patch.object(monitor, "datetime", wraps=datetime) as clock:
            clock.now.return_value = self.at(2026, 12, 29, 12, 15)
            monitor.scan_availability()
        self.assertEqual(post.call_count, 14)
        starts = [c.kwargs["json"]["start_at"] for c in post.call_args_list]
        self.assertIn("2027-01-11T05:00:00Z", starts)
        self.assertIn("2026-12-29T10:00:00Z", starts)
        self.assertEqual(len({t[:10] for t in starts}), 14)

    @patch.object(monitor, "save_state")
    @patch.object(monitor, "notify_slack")
    @patch.object(monitor.requests, "Session")
    def test_failed_day_does_not_mark_slots_filled(self, session, notify, save):
        session.return_value.post.return_value.json.return_value = {
            "availability_grid": {"code": "error", "data": []}}
        with self.assertRaises(SystemExit):
            monitor.main()
        notify.assert_not_called()
        save.assert_not_called()


if __name__ == "__main__":
    unittest.main()
