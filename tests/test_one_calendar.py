"""One calendar on the dashboard (2.1.8): the Nomad Life one in MANUAL, the connected Google
calendar's in AUTO (drawn from the movements, under their events' titles), no tabs."""
import os
import re
from unittest import mock

import app as appmod
import db
from tests.test_calendar_integration import read
from tests.test_calendar_sync import SyncCase, gev
from tests.test_calendar_tabs import BOTH, TabsCase
from tests.test_fixes_158 import other_connection


def card(html):
    html = html[html.index('id="calendar">'):]
    return html[:html.index('<details class="card fold-card map-card">')]


def legend(html):
    html = html[html.index('class="cal-legend'):]
    return re.findall(r'<span dir="auto">([^<]+)</span> <span class="muted">(\d+) day', html[:html.index("</ul>")])


def days(html):
    """{iso day: (country key, what the day reads)} of the days that count."""
    found = re.findall(r'<td class="cal-day [^"]*" data-tip="[^"]*"(?: data-c="([^"]*)")?[^>]*>'
                       r'<time datetime="([^"]+)">\d+</time><span class="visually-hidden">, ([^<]+)</span>', html)
    return {iso: (key, where) for key, iso, where in found if key}


class AutoCase(SyncCase):
    ITEMS = (gev("g1", "Rome, Italy", "2026-02-01", "2026-02-06"),
             gev("g2", "Spain", "2026-03-01", "2026-03-04"))

    def setUp(self):
        super().setUp()
        self.events(*self.ITEMS)
        self.turn_auto()
        self.dashboard()  # shows the message of turning AUTO on

    def refresh(self):
        return self.client.get("/year/2026/calendar/google?refresh=1")

    def manual(self):
        self.client.post("/year/2026/sync-mode", data={"mode": "manual"})


class WhichCalendarTests(AutoCase):
    def test_auto_shows_the_google_calendar(self):
        html = card(self.dashboard())
        self.assertEqual(legend(html), [("Rome, Italy", "5"), ("Spain", "3")])
        self.assertIn('data-cal-tools data-src="/year/2026/calendar/google?refresh=1" data-page="/year/2026#calendar"', html)
        self.assertIn('<a class="cal-refresh cal-icon" href="/year/2026?refresh=1#calendar" data-cal-refresh role="button" '
                      'data-tip="Refresh Calendar" aria-label="Refresh Calendar"></a>', html)
        self.assertIn('data-tip="Open the Google calendar &quot;Work&quot;"', html)
        self.assertIn("cal-color-btn", html)
        self.assertEqual(html.count('class="cal-grid"'), 1)
        self.assertNotIn("cal-tab", html)
        self.assertLess(html.index("data-cal-tools"), html.index("<details"))  # no link in the summary

    def test_manual_shows_the_nomad_life_calendar(self):
        self.manual()
        html = card(self.dashboard())
        self.assertEqual(legend(html), [("Italy", "5"), ("Spain", "3")])
        for gone in ("cal-tab", "data-cal-tools", "data-cal-panel", "cal-refresh", "cal-open"):
            self.assertNotIn(gone, html)
        self.assertIn("cal-color-btn", html)  # the colors are chosen here
        self.assertEqual(html.count('class="cal-grid"'), 1)

    def test_manual_never_reads_google(self):
        self.manual()
        appmod._events_cache.clear()
        before = len(self.google.calls)
        self.dashboard()
        self.dashboard("?cal=google")
        self.assertEqual(len(self.google.calls), before)

    def test_old_tab_links_show_the_one_calendar(self):
        for query in ("?cal=local", "?cal=google", "?cal=x"):
            html = self.dashboard(query)
            self.assertEqual(legend(card(html))[0], ("Rome, Italy", "5"))
            self.assertNotIn("cal=", html)

    def test_a_delegate_and_the_public_link_keep_the_nomad_life_calendar(self):
        d = self.signup("d@example.com", client=self.app.test_client())
        self.client.post("/settings", data={"action": "delegate_add", "delegate_email": "d@example.com",
                                            "current_password": "password1"})
        with self.db() as conn:
            sid = conn.execute("SELECT id FROM delegates").fetchone()[0]
        d.post(f"/shared/{sid}/accept")
        self.client.post("/settings", data={"action": "public_calendar", "value": "on"})
        with self.db() as conn:
            token = conn.execute("SELECT token FROM public_calendars").fetchone()[0]
        appmod._events_cache.clear()
        before = len(self.google.calls)
        for html in (d.get(f"/shared/{sid}/year/2026").get_data(as_text=True),
                     self.app.test_client().get(f"/c/{token}/2026").get_data(as_text=True)):
            self.assertEqual(legend(html), [("Italy", "5"), ("Spain", "3")])
            self.assertNotIn("Rome", html[html.index('class="cal-legend'):html.index("</table>")])
            self.assertNotIn("data-cal-tools", html)
        self.assertEqual(len(self.google.calls), before)  # never the owner's Google


class OnlyPlacesTests(AutoCase):
    def test_other_events_do_not_show(self):
        unanswered = gev("g5", "Peru", "2026-06-01", "2026-06-05")
        unanswered["attendees"] = [{"self": True, "responseStatus": "needsAction"}]
        self.events(*self.ITEMS, gev("g3", "Dentist", "2026-05-04", "2026-05-05"),
                    gev("g4", "Christmas in Lisbon", "2026-12-24", "2026-12-27"), unanswered)
        html = card(self.dashboard())
        self.assertEqual(legend(html), [("Rome, Italy", "5"), ("Spain", "3")])
        for title in ("Dentist", "Christmas", "Peru"):
            self.assertNotIn(title, html)

    def test_an_unticked_event_does_not_show(self):
        self.manual()
        self.events(*self.ITEMS, gev("g6", "Chile", "2026-07-01", "2026-07-03"))
        self.turn_auto(untick=("add:g6",))
        self.assertNotIn("Chile", card(self.dashboard()))

    def test_a_movement_not_in_google_says_so(self):
        self.add_receipt(next(r["id"] for r in self.rows() if r["country"] == "Spain"))
        self.events(self.ITEMS[0])
        self.dashboard()
        html = card(self.dashboard())
        self.assertEqual(legend(html), [("Rome, Italy", "5"), ("Spain (not in Google Calendar)", "3")])
        # The color is the country's, and so is what the picker saves.
        self.assertIn('<input type="hidden" name="country" value="Spain">', html)

    def test_a_typed_movement_kept_by_the_review(self):
        self.manual()
        self.add_movement(2026, "", "Chile", "2026-08-01", "2026-08-02")
        chile = next(r["id"] for r in self.rows() if r["country"] == "Chile")
        self.turn_auto(untick=(f"del:{chile}",))
        self.assertIn(("Chile (not in Google Calendar)", "2"), legend(card(self.dashboard())))

    def test_the_title_is_escaped(self):
        self.events(gev("g9", "<b>Rome</b>, Italy", "2026-09-01", "2026-09-03"))
        self.dashboard()
        html = card(self.dashboard())
        self.assertIn("&lt;b&gt;Rome&lt;/b&gt;, Italy", html)
        self.assertNotIn("<b>Rome", html)

    def test_no_movements(self):
        self.events(gev("g3", "Dentist", "2026-05-04", "2026-05-05"))
        self.dashboard()
        html = card(self.dashboard())
        self.assertIn("No movements in 2026 yet: in AUTO they come from the events", html)
        self.assertIn("Not logged", html)


class SameDaysTests(AutoCase):
    def test_every_day_is_the_one_that_counts(self):
        self.events(gev("a", "Italy", "2025-12-20", "2026-01-06"), gev("b", "Spain", "2026-01-01", "2026-01-11"),
                    gev("c", "Rome, Italy", "2026-02-01", "2026-03-01"), gev("d", "Paris, France", "2026-02-10", "2026-02-13"),
                    gev("e", "Peru", "2026-02-10", "2026-02-13"), gev("f", "IT", "2026-03-01", "2026-03-05"),
                    gev("g", "Japan", "2026-12-28", "2027-01-09"), gev("h", "Portugal", "2026-05-01", "2026-05-03"))
        self.dashboard()
        html = card(self.dashboard())
        with self.app.test_request_context():
            year = db.query("SELECT * FROM years", one=True)
            moves = db.query("SELECT * FROM movements ORDER BY start_date, end_date DESC, id")
            stats = appmod.compute_stats(year, moves)
        country = {m["id"]: appmod.fold(m["country"]) for m in moves}
        self.assertEqual({iso: key for iso, (key, _w) in days(html).items()},
                         {d.isoformat(): country[mid] for d, mid in stats["day_owner"].items()})
        self.assertEqual(sum(int(n) for _t, n in legend(html)), len(stats["day_owner"]))
        # The base leads, then the most days; one entry per title, one color per country.
        self.assertEqual(legend(html)[0], ("Portugal", "2"))
        colors = dict(re.findall(r'class="cal-day (cal-\S+?)(?: cal-today)?" data-tip="[^"]*" data-c="(italy)"', html))
        self.assertEqual(len(set(colors)), 1)
        self.assertIn("IT", dict(legend(html)))

    def test_a_stay_whose_days_all_go_to_others(self):
        self.events(gev("a", "Italy", "2026-04-01", "2026-04-02"), gev("b", "Chile", "2026-04-01", "2026-04-02"))
        for _ in range(2):
            self.assertEqual(self.client.get("/year/2026").status_code, 200)
        self.manual()
        self.assertEqual(self.client.get("/year/2026").status_code, 200)

    def test_flags_are_the_countrys(self):
        self.assertIn('data-tip="Sun 1 Feb 2026 \U0001F1EE\U0001F1F9 Rome, Italy" data-c="italy"', self.dashboard())


class GoogleDownTests(AutoCase):
    def test_the_calendar_still_shows(self):
        self.google.events_error = True
        appmod._events_cache.clear()
        html = self.dashboard()
        self.assertIn('<p class="small sync-problem" data-sync-down>Google Calendar did not answer', html)
        self.assertEqual(legend(card(html)), [("Rome, Italy", "5"), ("Spain", "3")])  # the movements' places
        self.assertIn("data-cal-tools", html)  # to try again

    def test_a_refresh_that_fails_keeps_the_view(self):
        self.google.events_error = True
        appmod._events_cache.clear()
        resp = self.refresh()
        self.assertEqual((resp.status_code, resp.get_data()), (503, b""))
        self.assertIsNone(resp.headers.get("X-Nomad-Synced"))

    def test_a_lost_calendar_shows_the_nomad_life_one(self):
        self.google.refresh_error = "invalid_grant"
        appmod._events_cache.clear()
        html = self.dashboard()
        self.assertIn("2026 is back to MANUAL", html)
        self.assertEqual(legend(card(html)), [("Italy", "5"), ("Spain", "3")])
        self.assertNotIn("data-cal-tools", html)


class RefreshTests(AutoCase):
    def test_the_fragment_is_the_page(self):
        def part(html):
            html = html[html.index('<ul class="cal-legend'):]
            return re.sub(r'value="[^"]{40,}"', "", html[:html.rindex("</table>")])

        page = self.dashboard()
        self.client.post("/calendar/colors", data={"country": "Italy", "color": "cal-9", "year": "2026"},
                         headers={"Accept": "application/json"})
        fragment = self.refresh().get_data(as_text=True)
        self.assertNotIn("<html", fragment)
        self.assertNotIn("<script", fragment)
        self.assertNotEqual(part(fragment), part(page[page.index("data-cal-panel"):page.index('id="map-title"')]))
        page = self.dashboard()
        self.assertEqual(part(fragment).split(), part(page[page.index("data-cal-panel"):page.index('id="map-title"')]).split())

    def test_another_year_switched_to_manual_reloads_the_page(self):
        self.manual()
        resp = self.refresh()
        self.assertEqual((resp.status_code, resp.headers.get("X-Nomad-Synced")), (200, "1"))

    def test_another_users_year_is_a_404(self):
        other = self.signup("b@example.com", client=self.app.test_client())
        self.assertEqual(other.get("/year/2026/calendar/google").status_code, 404)

    def test_the_script(self):
        js = read("static", "js", "theme.js")
        block = js[js.index('document.querySelectorAll("[data-cal-tools]")'):js.index("  // Map: zoom")]
        for text in ('if (r.headers.get("X-Nomad-Synced") && !r.redirected) {', "if (!r.ok || r.redirected)",
                     "card.open = true;", "if (!refreshing) reload();", 'if (e.key !== " ") return;',
                     "window.nlColorPickers(panel);", '"Calendar refreshed."', '"Could not refresh the calendar."'):
            self.assertIn(text, block)
        for gone in ("cal-tab", "data-cal-tabs", "legend-key", "nl:calcolors", "searchParams"):
            self.assertNotIn(gone, js)

    def test_a_long_title_wraps(self):
        # 100 letters without a space made a phone's page 1338 px wide.
        css = read("static", "css", "style.css")
        self.assertIn(".cal-legend li > span[dir] { min-width: 0; overflow-wrap: anywhere; }", css)

    def test_the_icons_fit_a_phone(self):
        css = read("static", "css", "style.css")
        self.assertIn(".cal-tools { position: absolute; top: 40px; left: -6px; gap: 0; }", css)

    def test_the_styles(self):
        css = read("static", "css", "style.css")
        for gone in ("cal-tab", "fold-head-grid", "cal-on-google", "fold-sub"):
            self.assertNotIn(gone, css)
        rule = css[css.index(".cal-icon[data-tip]::after {"):]
        self.assertIn("display: none;", rule[:rule.index("}")])  # an invisible one widened phones


class ColorTests(AutoCase):
    def test_a_chosen_color_in_both_modes(self):
        self.client.post("/calendar/colors", data={"country": "Italy", "color": "cal-9", "year": "2026"})
        for _mode in ("auto", "manual"):
            self.assertIn('class="cal-day cal-9" data-tip="Sun 1 Feb 2026', self.dashboard())
            self.manual()

    def test_without_javascript_back_on_the_calendar(self):
        self.assertIn('name="back" value="/year/2026#calendar"', self.dashboard())
        resp = self.client.post("/calendar/colors", data={"country": "Italy", "color": "cal-9", "year": "2026",
                                                          "back": "/year/2026#calendar"})
        self.assertEqual(resp.headers["Location"], "/year/2026#calendar")


# ---------- bugs found in the calendar integration ----------

class EventsPermissionTests(TabsCase):
    """The events permission, asked in Settings now that there is no tab to ask it in."""

    def link(self):
        with self.db() as conn:
            return conn.execute("SELECT * FROM calendar_links").fetchone()

    def settings(self):
        return self.client.get("/settings").get_data(as_text=True)

    def only_the_list(self):
        self.google.scope = appmod.GOOGLE_SCOPE  # the events permission unticked on Google's page
        self.connect()

    def test_connecting_without_it_says_so(self):
        self.only_the_list()
        html = self.settings()
        self.assertIn("Google did not allow Nomad Life to see your events, so a year cannot be in AUTO.", html)
        self.assertIn('<span class="pill pill-warn">Choose a calendar</span>', html)
        self.assertIn(">Allow events</button>", html)
        self.assertNotIn("Your calendar stays chosen.", html)

    def test_allow_events_in_settings(self):
        self.only_the_list()
        self.choose()
        html = self.settings()
        self.assertIn('<span class="pill pill-warn">Allow events</span>', html)
        self.assertIn("Your calendar stays chosen.", html)
        self.google.scope = BOTH
        self.connect()
        html = self.settings()
        self.assertNotIn(">Allow events</button>", html)
        self.assertEqual(self.link()["calendar_id"], "work@group.calendar.google.com")

    def test_the_auto_switch_says_what_is_missing(self):
        self.only_the_list()
        self.choose()
        self.assertIn("Allow Nomad Life to see your events in Settings to turn on AUTO", self.dashboard())
        for resp in (self.client.post("/year/2026/sync-mode", data={"mode": "auto"}, follow_redirects=True),
                     self.client.get("/year/2026/sync", follow_redirects=True)):
            self.assertIn("Allow Nomad Life to see your Google Calendar events in Settings to turn on AUTO.",
                          resp.get_data(as_text=True))

    def test_settings_describe_what_connecting_does(self):
        html = self.settings()
        self.assertNotIn("next to your Nomad Life calendar", html)
        self.assertNotIn("Nomad Life never changes them", html)  # a confirmed delete can
        self.assertIn("instead of the Nomad Life one", html)


class LostAccessTests(AutoCase):
    def answer(self, status, reason="", meanwhile=None):
        def fake(method, url, data=None, token=None):
            if "/events" in url:
                if meanwhile:
                    meanwhile()
                appmod.g.google_status, appmod.g.google_reason = status, reason
                return None
            return self.google(method, url, data, token)
        appmod._events_cache.clear()
        return mock.patch.object(appmod, "google_api", side_effect=fake)

    def scopes(self):
        with self.db() as conn:
            return conn.execute("SELECT scopes FROM calendar_links").fetchone()[0].split()

    def test_a_permission_taken_back_is_asked_again(self):
        with self.answer(403, "insufficientPermissions"):
            self.assertIn("allow them again in Settings", self.dashboard())
        self.assertNotIn(appmod.GOOGLE_EVENTS_SCOPE, self.scopes())
        self.assertIn(appmod.GOOGLE_SCOPE, self.scopes())
        self.assertIn(">Allow events</button>", self.client.get("/settings").get_data(as_text=True))

    def sql(self, statement, *args):
        conn = other_connection(self)
        conn.execute(statement, args)
        conn.commit()
        conn.close()

    def test_connected_again_meanwhile_keeps_auto(self):
        def reconnect():
            self.sql("UPDATE calendar_links SET refresh_token = 'refresh-new'")
        with self.answer(404, meanwhile=reconnect):
            self.dashboard()
        self.assertEqual(self.mode(), "auto")
        self.assertIn(appmod.GOOGLE_EVENTS_SCOPE, self.scopes())

    def test_a_revoked_old_token_does_not_end_the_new_connection(self):
        real = self.google

        def fake(method, url, data=None, token=None):
            if url == appmod.GOOGLE_TOKEN_URL:
                self.sql("UPDATE calendar_links SET refresh_token = 'refresh-new'")
                appmod.g.google_error = "invalid_grant"
                return None
            return real(method, url, data, token)
        appmod._events_cache.clear()
        with mock.patch.object(appmod, "google_api", side_effect=fake):
            self.dashboard()
        self.assertEqual(self.mode(), "auto")
        with self.db() as conn:
            self.assertEqual(conn.execute("SELECT broken FROM calendar_links").fetchone()[0], 0)

    def settings(self):
        html = self.client.get("/settings").get_data(as_text=True)
        return html[html.index('id="calendar-title"'):html.index('id="public-calendar"')]

    def test_a_deleted_calendar_says_so_and_stops_auto(self):
        with self.answer(404):
            self.dashboard()
        page = self.settings()
        self.assertEqual(page.count('<span class="pill pill-warn">Not available</span>'), 2)
        self.assertNotIn(">Connected</span>", page)
        self.assertIn(">Check again</button>", page)
        html = self.dashboard()
        self.assertIn("The Google calendar is no longer available: choose another one in Settings", html)
        self.assertIn('aria-disabled="true"', html[html.index("data-sync-switch"):][:900])
        for resp in (self.client.post("/year/2026/sync-mode", data={"mode": "auto"}, follow_redirects=True),
                     self.client.get("/year/2026/sync", follow_redirects=True)):
            self.assertIn("is no longer available. Choose another one in Settings to turn on AUTO.",
                          resp.get_data(as_text=True))

    def test_every_way_out_of_a_deleted_calendar(self):
        def refresh():
            self.client.post("/settings", data={"action": "calendar_refresh"})

        def another():
            self.client.post("/settings", data={"action": "calendar_unchoose"})
            self.choose()

        for way_out in (refresh, another, self.connect):
            self.sql("UPDATE calendar_links SET gone = 1")
            self.assertIn("Not available", self.settings())
            way_out()
            self.assertNotIn("Not available", self.settings())
            self.assertIn(">Connected</span>", self.settings())

    def test_check_again_when_it_really_is_gone(self):
        self.sql("UPDATE calendar_links SET gone = 1")
        self.google.items = [c for c in self.google.items if not c["id"].startswith("work@")]
        html = self.client.post("/settings", data={"action": "calendar_refresh"},
                                follow_redirects=True).get_data(as_text=True)
        self.assertIn("is no longer one you can edit in this Google account. Choose another one.", html)
        self.assertIn('<span class="pill pill-warn">Choose a calendar</span>', html)

    def test_another_calendar_chosen_meanwhile_is_not_marked(self):
        def choose():
            self.sql("UPDATE calendar_links SET calendar_id = 'trips@group.calendar.google.com'")
        with self.answer(404, meanwhile=choose):
            self.dashboard()
        with self.db() as conn:
            self.assertEqual(conn.execute("SELECT gone FROM calendar_links").fetchone()[0], 0)

    def test_the_other_auto_years_are_named(self):
        self.new_year(2027)
        with self.db() as conn:
            conn.execute("UPDATE years SET sync_mode = 'auto', sync_calendar = "
                         "(SELECT calendar_id FROM calendar_links) WHERE year = 2027")
        with self.answer(404):
            html = self.dashboard()
        self.assertIn("2026 is back to MANUAL", html)
        self.assertIn("Also back to MANUAL: 2027.", html)

    def test_a_read_begun_before_a_delete_is_older_than_it(self):
        # The read began, the event and its movement were deleted, then Google answered with
        # the event still in it: stamped at its end, the read brought the movement back.
        clock = {"now": 2_000_000_000.0}
        real = self.google

        def fake(method, url, data=None, token=None):
            answer = real(method, url, data, token)
            if "/events" in url:
                self.sql("DELETE FROM movements WHERE google_event_id = 'g2'")
                self.sql("UPDATE years SET synced_read_at = ?", clock["now"] + 5)
                clock["now"] += 10
            return answer
        appmod._events_cache.clear()
        with mock.patch.object(appmod, "google_api", side_effect=fake), \
                mock.patch.object(appmod.time, "time", side_effect=lambda: clock["now"]):
            with self.app.test_request_context():
                uid = db.query("SELECT user_id FROM years", one=True)["user_id"]
                read_ = appmod.google_year_events(uid, 2026, fresh=True)
                year = db.query("SELECT * FROM years", one=True)
                done = appmod.apply_sync(year["id"], appmod.sync_events(2026, read_["events"]["stays"]),
                                         read_at=read_["events"]["read_at"])
        self.assertEqual(done["added"], 0)
        self.assertEqual([r["google_event_id"] for r in self.rows()], ["g1"])

    def test_a_rate_limit_on_a_delete_keeps_the_permission(self):
        self.sql("UPDATE calendar_links SET scopes = scopes || ' ' || ?", appmod.GOOGLE_WRITE_SCOPE)
        with self.answer(403, "rateLimitExceeded"):
            resp = self.client.post(f"/movements/{self.rows()[0]['id']}", follow_redirects=True,
                                    data={"action": "delete", "confirm_delete": "2"})
        self.assertIn("Google Calendar did not answer, so nothing was deleted.", resp.get_data(as_text=True))
        self.assertIn(appmod.GOOGLE_WRITE_SCOPE, self.scopes())
        self.assertEqual(len(self.rows()), 2)

    def test_did_not_answer_goes_once_google_answers(self):
        js = read("static", "js", "theme.js")
        self.assertIn('if (document.querySelector("[data-sync-down]") && html.indexOf("data-cal-refresh-failed") < 0) {', js)
