"""1.12.13 fixes: a review of the Google Calendar integration, and one found in use (Refresh
list next to a chosen calendar). The tabs reviewed then are gone since 2.1.8."""
from unittest import mock

import app as appmod
from tests.test_calendar_tabs import TabsCase, ev


class FoundInUseTests(TabsCase):
    def test_refresh_list_only_while_choosing(self):
        self.connect()
        html = self.client.get("/settings").get_data(as_text=True)
        self.assertIn(">Refresh list</button>", html)  # no calendar chosen yet
        self.choose()
        html = self.client.get("/settings").get_data(as_text=True)
        self.assertNotIn(">Refresh list</button>", html)
        self.assertIn("Disconnect Google account</button>", html)


class IntegrationReviewTests(TabsCase):
    """A review of the whole Google Calendar integration and how events show (8 bugs), and
    the account chooser found in use."""

    def setUp(self):
        super().setUp()
        self.connect()
        self.choose()

    def events_calls(self):
        return [c for c in self.google.calls if "/events" in c[1]]

    def read(self):
        """What reading the year's events gives (google_year_events())."""
        with self.app.test_request_context():
            uid = appmod.db.query("SELECT id FROM users", one=True)["id"]
            return appmod.google_year_events(uid, 2026)

    def state(self):
        return self.read()["state"]

    def test_1_compact_answers_in_smaller_pages(self):
        # Google's indented JSON for 2500 events passed google_api's 1 MB read, so a busy
        # calendar always said "Google did not answer".
        self.read()
        url = self.events_calls()[-1][1]
        self.assertIn("prettyPrint=false", url)
        self.assertIn("maxResults=1000", url)
        self.assertIn("prettyPrint=false", [c for c in self.google.calls
                                            if c[1].startswith(appmod.GOOGLE_CALENDAR_LIST_URL)][-1][1])

    def test_3_a_deleted_calendar_says_so(self):
        def gone(method, url, data=None, token=None):
            if "/events" in url:
                appmod.g.google_status, appmod.g.google_reason = 404, "notFound"
                return None
            return self.google(method, url, data, token)
        with mock.patch.object(appmod, "google_api", side_effect=gone):
            self.assertEqual(self.state(), "gone")

    def test_3_a_rate_limit_is_an_outage_and_a_lost_permission_asks_again(self):
        def answer(status, reason):
            def fake(method, url, data=None, token=None):
                if "/events" in url:
                    appmod.g.google_status, appmod.g.google_reason = status, reason
                    return None
                return self.google(method, url, data, token)
            return fake
        with mock.patch.object(appmod, "google_api", side_effect=answer(403, "rateLimitExceeded")):
            self.assertEqual(self.state(), "error")
        appmod._events_failures.clear()  # past the 10 seconds a failure is remembered
        with mock.patch.object(appmod, "google_api", side_effect=answer(403, "insufficientPermissions")):
            self.assertEqual(self.state(), "scope")

    def test_4_the_cache_stays_bounded(self):
        with mock.patch.object(appmod, "GOOGLE_EVENTS_CACHE_EVENTS", 3):
            appmod.remember_events(("a",), {"stays": [1, 2], "truncated": False})
            appmod.remember_events(("b",), {"stays": [1, 2], "truncated": False})
            self.assertEqual(list(appmod._events_cache), [("b",)])  # 4 events would not fit
            appmod.remember_events(("c",), {"stays": [1, 2, 3, 4], "truncated": False})
            self.assertNotIn(("c",), appmod._events_cache)  # too big to keep at all
        appmod._events_cache[("old",)] = (0, {"stays": [1], "truncated": False})
        appmod.remember_events(("d",), {"stays": [1], "truncated": False})
        self.assertNotIn(("old",), appmod._events_cache)  # expired entries are dropped

    def test_5_the_calendar_list_cannot_loop(self):
        calls = []

        def endless(method, url, data=None, token=None):
            calls.append(url)
            return {"items": [], "nextPageToken": "again"}
        with self.app.test_request_context():
            with mock.patch.object(appmod, "google_api", side_effect=endless):
                self.assertEqual(appmod.google_calendars("t"), [])
        self.assertEqual(len(calls), 2)  # the token came back the same: stop
        calls.clear()
        tokens = iter(range(100))

        def pages(method, url, data=None, token=None):
            calls.append(url)
            return {"items": [], "nextPageToken": f"p{next(tokens)}"}
        with self.app.test_request_context():
            with mock.patch.object(appmod, "google_api", side_effect=pages):
                appmod.google_calendars("t")
        self.assertEqual(len(calls), appmod.GOOGLE_LIST_PAGES)

    def test_6_the_primary_and_the_chosen_survive_the_cut(self):
        items = [{"id": f"c{i:03d}@group", "summary": f"C {i:03d}"} for i in range(300)]
        items.append({"id": "ada@gmail.com", "summary": "Ada", "primary": True})
        with self.app.test_request_context():
            with mock.patch.object(appmod, "google_api", return_value={"items": items}):
                kept = appmod.google_calendars("t", keep="c299@group")
        self.assertEqual(kept[0]["id"], "ada@gmail.com")
        self.assertIn("c299@group", [c["id"] for c in kept])
        self.assertEqual(len(kept), appmod.GOOGLE_CALENDARS_MAX + 1)

    def test_6_an_unknown_account_never_revokes(self):
        # Without the primary calendar the account read as "", unlike the stored one, so the
        # old token, the same grant as the new one, was revoked.
        self.google.items = [{"id": "work@group.calendar.google.com", "summary": "Work"}]
        self.google.refresh = "refresh-2"
        self.connect()
        self.assertEqual(self.google.revoked(), [])
        conn = __import__("tests.test_fixes_158", fromlist=["x"]).other_connection(self)
        self.assertEqual(conn.execute("SELECT account, calendar_id FROM calendar_links").fetchone(),
                         ("ada@gmail.com", "work@group.calendar.google.com"))
        conn.close()

    def test_7_too_many_events_says_so(self):
        tokens = iter(range(100))

        def many(method, url, data=None, token=None):
            if "/events" in url:
                return {"items": [ev("Lisbon", "2026-01-01", "2026-01-02")],
                        "nextPageToken": f"p{next(tokens)}"}
            return self.google(method, url, data, token)
        with mock.patch.object(appmod, "google_api", side_effect=many):
            self.assertTrue(self.read()["events"]["truncated"])
        # The cache holds the flag: a second read within the minute says so too.
        self.assertTrue(self.read()["events"]["truncated"])

    def test_8_the_right_reason_when_nothing_shows(self):
        self.client.post("/settings", data={"action": "calendar_unchoose"})
        self.assertEqual(self.state(), "unchosen")
        self.choose()
        self.app.config.update(GOOGLE_CLIENT_ID="", GOOGLE_CLIENT_SECRET="")
        self.assertEqual(self.state(), "server_off")

    def test_9_google_shows_the_account_chooser(self):
        resp = self.client.post("/settings/calendar/google/connect")
        self.assertIn("prompt=consent+select_account", resp.headers["Location"])
