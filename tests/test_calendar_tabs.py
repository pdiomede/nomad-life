"""Reading the chosen Google calendar's events (1.12.13), and the base of the tests that need a
fake Google (TabsCase, from when the dashboard had two calendar tabs; since 2.1.8 it shows one
calendar, tests/test_one_calendar.py)."""
import os
import sqlite3
from datetime import date
from unittest import mock

import app as appmod
import db
from tests.helpers import AppTestCase
from tests.test_calendar_integration import ITEMS, FakeGoogle, read
from tests.test_fixes_158 import other_connection

BOTH = f"{appmod.GOOGLE_SCOPE} {appmod.GOOGLE_EVENTS_SCOPE}"


def ev(summary, start, end, timed=False, status="confirmed"):
    if timed:
        return {"summary": summary, "status": status, "start": {"dateTime": start},
                "end": {"dateTime": end}}
    return {"summary": summary, "status": status, "start": {"date": start}, "end": {"date": end}}


class EventsGoogle(FakeGoogle):
    def __init__(self, events=None, **kw):
        super().__init__(scope=BOTH, **kw)
        self.events, self.events_error = list(events or []), False

    def __call__(self, method, url, data=None, token=None):
        if url.startswith("https://www.googleapis.com/calendar/v3/calendars/"):
            self.calls.append((method, url, data, token))
            return None if self.events_error else {"items": self.events}
        return super().__call__(method, url, data, token)


class TabsCase(AppTestCase):
    def setUp(self):
        super().setUp()
        self.app.config.update(GOOGLE_CLIENT_ID="cid", GOOGLE_CLIENT_SECRET="secret",
                               APP_BASE_URL="https://nomad.example")
        self.signup()
        self.new_year(2026)
        self.google = EventsGoogle([ev("Lisbon", "2026-03-02", "2026-03-05")])
        patcher = mock.patch.object(appmod, "google_api", side_effect=self.google)
        patcher.start()
        self.addCleanup(patcher.stop)

    def connect(self):
        resp = self.client.post("/settings/calendar/google/connect")
        state = resp.headers["Location"].split("state=")[1].split("&")[0]
        self.client.get(f"/settings/calendar/google/callback?code=abc&state={state}")

    def choose(self, calendar_id="work@group.calendar.google.com"):
        self.client.post("/settings", data={"action": "calendar_choose", "calendar_id": calendar_id})

    def dashboard(self, query=""):
        return self.client.get(f"/year/2026{query}").get_data(as_text=True)


class EventDaysTests(AppTestCase):
    def days(self, events, year=2026):
        with self.app.test_request_context():
            with mock.patch.object(appmod, "google_api", return_value={"items": events}):
                stays = appmod.google_events("t", "cal@x", year)["stays"]
        return [(s["title"], s["start_date"], s["end_date"]) for s in stays]

    def test_all_day_ends_are_exclusive(self):
        self.assertEqual(self.days([ev("Rome", "2026-04-01", "2026-04-04")]),
                         [("Rome", "2026-04-01", "2026-04-03")])

    def test_timed_events(self):
        self.assertEqual(self.days([
            ev("Flight", "2026-05-01T22:00:00+02:00", "2026-05-02T06:00:00+02:00", timed=True),
            ev("Dinner", "2026-05-03T19:00:00Z", "2026-05-04T00:00:00Z", timed=True)]),
            [("Flight", "2026-05-01", "2026-05-02"), ("Dinner", "2026-05-03", "2026-05-03")])

    def test_clipped_to_the_year_and_cancelled_skipped(self):
        self.assertEqual(self.days([
            ev("New year", "2025-12-30", "2026-01-03"),
            ev("Winter", "2026-12-30", "2027-01-05"),
            ev("Before", "2025-12-01", "2025-12-05"),
            ev("Gone", "2026-06-01", "2026-06-02", status="cancelled"),
            {"summary": "Broken", "start": {}, "end": {}},
            ev("", "2026-07-01", "2026-07-02")]),
            # The real dates (sync_events clips them): the order of a shared day
            # depends on when each event started, also before the year.
            [("New year", "2025-12-30", "2026-01-02"), ("Winter", "2026-12-30", "2027-01-04"),
             ("(No title)", "2026-07-01", "2026-07-01")])

    def test_the_request(self):
        calls = []
        with self.app.test_request_context():
            with mock.patch.object(appmod, "google_api",
                                   side_effect=lambda *a, **k: calls.append((a, k)) or {"items": []}):
                appmod.google_events("token", "a b/c@group.calendar.google.com", 2026)
        url = calls[0][0][1]
        self.assertTrue(url.startswith("https://www.googleapis.com/calendar/v3/calendars/"
                                       "a%20b%2Fc%40group.calendar.google.com/events?"))
        self.assertIn("singleEvents=true", url)
        self.assertIn("timeMin=2025-12-31T00%3A00%3A00Z", url)
        self.assertIn("timeMax=2027-01-02T00%3A00%3A00Z", url)
        self.assertEqual(calls[0][1], {"token": "token"})

    def test_google_down(self):
        with self.app.test_request_context():
            with mock.patch.object(appmod, "google_api", return_value=None):
                self.assertIsNone(appmod.google_events("t", "c", 2026))


def appmod_link(test):
    conn = other_connection(test)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM calendar_links").fetchone()
    finally:
        conn.close()


class MigrationTests(AppTestCase):
    def test_an_old_database_gets_the_scopes_column(self):
        path = os.path.join(self.tmp, "old.db")
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE calendar_links (user_id INTEGER PRIMARY KEY, provider TEXT NOT NULL "
                     "DEFAULT 'google', account TEXT NOT NULL DEFAULT '', refresh_token TEXT NOT NULL, "
                     "calendars TEXT NOT NULL DEFAULT '[]', calendar_id TEXT, calendar_name TEXT NOT NULL "
                     "DEFAULT '', broken INTEGER NOT NULL DEFAULT 0, connected_at TEXT, updated_at TEXT)")
        conn.execute("INSERT INTO calendar_links (user_id, refresh_token) VALUES (1, 'r')")
        conn.commit()
        conn.close()
        db.init_db(path)
        conn = sqlite3.connect(path)
        self.assertEqual(conn.execute("SELECT scopes FROM calendar_links").fetchone(), ("",))
        conn.close()


class LandingShotTests(AppTestCase):
    def test_the_landing_page_shows_the_calendar(self):
        html = self.client.get("/").get_data(as_text=True)
        section = html[html.index('<section class="landing-shot"'):]
        section = section[:section.index("</section>")]
        self.assertIn('<h2 id="calendar-shot-title" class="section-title">Your whole year at a glance</h2>', section)
        self.assertIn('class="doc-shot doc-shot-light" src="/static/img/docs/calendar-light.webp', section)
        self.assertIn('class="doc-shot doc-shot-dark" src="/static/img/docs/calendar-dark.webp', section)
        import json
        size = json.loads(read("static", "img", "docs", "shots.json"))["calendar"]
        self.assertIn(f'width="{size[0]}" height="{size[1]}"', section)  # the screenshot's own size
        self.assertLess(html.index('class="landing-shot"'), html.index('id="how-it-works"'))

    def test_the_docs_show_the_google_tab(self):
        html = self.client.get("/docs").get_data(as_text=True)
        self.assertIn("img/docs/calendar-google-light.webp", html)
        self.assertIn("img/docs/calendar-google-dark.webp", html)
