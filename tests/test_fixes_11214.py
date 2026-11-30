"""1.12.14 fixes: a review of Refresh Calendar and the reads of Google behind it (in an AUTO
year's calendar since 2.1.8, tests/test_one_calendar.py)."""
from unittest import mock

import app as appmod
from tests.test_calendar_sync import gev
from tests.test_one_calendar import AutoCase


class RefreshReviewTests(AutoCase):
    def setUp(self):
        super().setUp()
        self.clock = [5000.0]
        patcher = mock.patch.object(appmod.time, "monotonic", side_effect=lambda: self.clock[0])
        patcher.start()
        self.addCleanup(patcher.stop)
        appmod._events_cache.clear()
        appmod._events_failures.clear()

    def google_down(self):
        def down(method, url, data=None, token=None):
            if "/events" in url:
                self.google.calls.append((method, url, data, token))
                appmod.g.google_status, appmod.g.google_reason = 429, "rateLimitExceeded"
                return None
            return self.google(method, url, data, token)
        return mock.patch.object(appmod, "google_api", side_effect=down)

    def reads(self):
        return sum("/events" in c[1] for c in self.google.calls)

    def view(self):
        return self.client.get("/year/2026/calendar/google")

    def test_a_view_keeps_a_read_for_a_minute_and_a_refresh_reads_again(self):
        self.dashboard()
        reads = self.reads()
        self.clock[0] += 30
        self.dashboard()
        self.assertEqual(self.reads(), reads)  # reloads do not wait on Google
        self.google.events = [gev("g1", "Madrid, Spain", "2026-05-04", "2026-05-06")]
        self.assertEqual(self.refresh().headers.get("X-Nomad-Synced"), "1")
        self.assertEqual(self.reads(), reads + 1)
        self.assertIn('<span dir="auto">Madrid, Spain</span>', self.dashboard())

    def test_repeated_refreshes_reuse_a_fresh_read(self):
        self.refresh()
        reads = self.reads()
        self.clock[0] += appmod.GOOGLE_REFRESH_MIN_SECONDS - 1
        self.refresh()
        self.assertEqual(self.reads(), reads)
        self.clock[0] += 2
        self.refresh()
        self.assertEqual(self.reads(), reads + 1)

    def test_without_javascript(self):
        self.dashboard()
        reads = self.reads()
        self.clock[0] += 30
        html = self.dashboard("?refresh=1")
        self.assertEqual(self.reads(), reads + 1)
        self.assertIn('<details class="card fold-card cal-card" open>', html)

    def test_1_a_failed_refresh_keeps_the_calendar(self):
        self.view()
        self.clock[0] += 30
        with self.google_down():
            resp = self.refresh()
        html = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('<span dir="auto">Rome, Italy</span>', html)  # the minute's read, kept
        self.assertIn("data-cal-refresh-failed>Google did not answer, so this is the calendar as it was read", html)

    def test_1_with_nothing_to_keep_the_page_keeps_its_view(self):
        with self.google_down():
            self.assertEqual(self.refresh().status_code, 503)  # theme.js keeps what it shows

    def test_5_a_failure_is_not_retried_for_ten_seconds(self):
        with self.google_down():
            self.refresh()
            reads = self.reads()
            self.clock[0] += appmod.GOOGLE_REFRESH_MIN_SECONDS - 1
            self.refresh()
            self.assertEqual(self.reads(), reads)
            self.clock[0] += 2
            self.refresh()
            self.assertEqual(self.reads(), reads + 1)

    def test_the_cache_follows_the_connection(self):
        self.view()
        self.choose("trips@group.calendar.google.com")
        with self.app.test_request_context():
            uid = appmod.db.query("SELECT id FROM users", one=True)["id"]
            appmod.google_year_events(uid, 2026)
        self.assertIn("trips%40group.calendar.google.com/events", self.google.calls[-1][1])

    def test_6_refresh_is_a_button_with_a_live_status(self):
        html = self.dashboard()
        self.assertIn('data-cal-refresh role="button"', html)
        self.assertIn('<p class="visually-hidden" aria-live="polite" data-cal-status></p>', html)

    def test_open_in_google_calendar(self):
        self.assertIn('<a class="cal-open cal-icon" href="https://calendar.google.com/calendar/r/year/2026/1/1?'
                      'cid=work%40group.calendar.google.com&amp;authuser=ada%40gmail.com" target="_blank" '
                      'rel="noopener noreferrer" data-tip="Open the Google calendar &quot;Work&quot;" '
                      'aria-label="Open the Google calendar Work (opens in a new tab)"></a>', self.dashboard())
