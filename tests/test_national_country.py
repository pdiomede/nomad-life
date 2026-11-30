"""The National Country (2.1.8): one per account, with a Days Goal per year, on the dashboard in
the place of Year elapsed, in Days per Country, in the package and in the delegates' view."""
import os
import re
import sqlite3
from unittest import mock

import app as appmod
import db
import package
from tests.helpers import AppTestCase
from tests.test_delegates import DelegateCase
from tests.test_fixes_158 import other_connection

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class NationalCase(AppTestCase):
    def setUp(self):
        super().setUp()
        self.signup()
        self.new_year(2027, "Sofia", "Bulgaria")

    def save(self, country="Italy", goal="", year=2027, client=None):
        resp = (client or self.client).post(f"/year/{year}/national", data={
            "national_country": country, "national_goal": goal}, follow_redirects=True)
        return resp.get_data(as_text=True)

    def stored(self):
        with self.db() as conn:
            country = conn.execute("SELECT national_country FROM users ORDER BY id").fetchone()[0]
            goals = {r["year"]: r["national_goal"] for r in conn.execute(
                "SELECT year, national_goal FROM years WHERE user_id = (SELECT min(id) FROM users)")}
        return country, goals

    def html(self, year=2027, client=None):
        return (client or self.client).get(f"/year/{year}").get_data(as_text=True)

    def card(self, year=2027):
        """The card's markup, and its visible text with single spaces."""
        html = self.html(year)
        part = html[html.index('<div class="card stat stat-national">'):]
        part = part[:part.index('<div class="card stat">')]
        return part, re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", part)).strip()

    def days_card(self, html):
        html = html[html.index("<h2>Days per Country</h2>"):]
        return html[:html.index("</section>")]


class SetupTests(NationalCase):
    def test_migration_of_an_older_database(self):
        conn = sqlite3.connect(":memory:", isolation_level=None)
        old = re.sub(r",\s*-- The country where[^\n]*\n\s*national_country[^\n]*", "", db.SCHEMA)
        old = re.sub(r"    -- The most days[^\n]*\n\s*national_goal INTEGER,\n", "", old)
        self.assertNotIn("national_", old)
        conn.executescript(old)
        conn.execute("INSERT INTO users (email, password_hash) VALUES ('a@example.com', 'x')")
        conn.execute("INSERT INTO years (user_id, year, base_city, base_country) "
                     "VALUES (1, 2026, 'Sofia', 'Bulgaria')")
        for _ in range(2):  # on every start
            db.migrate(conn)
        self.assertEqual(conn.execute("SELECT national_country FROM users").fetchone()[0], "")
        self.assertIsNone(conn.execute("SELECT national_goal FROM years").fetchone()[0])
        conn.close()

    def test_not_set(self):
        part, text = self.card()
        self.assertIn("Not set", text)
        self.assertIn('<a href="/year/2027/national">Choose your National Country</a>', part)
        self.assertNotIn("meter", part)

    def test_the_page_looks_like_the_base_page(self):
        html = self.client.get("/year/2027/national").get_data(as_text=True)
        for text in ('<p class="eyebrow place-eyebrow">National Country</p>', '<div class="card-head"><h2>Location</h2></div>',
                     'data-country-combo data-base-country="Bulgaria"', "Days Goal in 2027", 'max="365"',
                     "&larr; Back to 2027", '<button class="btn btn-primary" type="submit">Save</button>'):
            self.assertIn(text, html)
        self.assertNotIn("Delete year", html)

    def test_set_change_and_remove(self):
        self.assertIn("National Country updated.", self.save("Italy", "90"))
        self.assertEqual(self.stored(), ("Italy", {2027: 90}))
        page = self.client.get("/year/2027/national").get_data(as_text=True)
        self.assertIn('value="Italy"', page)
        self.assertIn('value="90"', page)
        self.save("Spain", "90")
        self.assertEqual(self.stored(), ("Spain", {2027: 90}))
        self.assertIn("National Country removed.", self.save("", "90"))
        self.assertEqual(self.stored(), ("", {2027: None}))
        self.assertIn("Nothing changed.", self.save("", ""))

    def test_one_country_for_every_year_and_a_goal_for_each(self):
        self.new_year(2028, "Sofia", "Bulgaria")
        self.save("Italy", "90", 2027)
        self.save("Italy", "366", 2028)
        self.add_movement(2027, "Rome", "Italy", "2027-01-01", "2027-02-08")
        self.add_movement(2028, "Rome", "Italy", "2028-01-01", "2028-01-05")
        self.assertIn("39 / 90 goal", self.card(2027)[1])
        self.assertIn("5 / 366 goal", self.card(2028)[1])
        self.save("France", "90", 2027)
        self.assertEqual(self.stored(), ("France", {2027: 90, 2028: 366}))
        self.save("", "", 2027)
        self.assertEqual(self.stored(), ("", {2027: None, 2028: None}))

    def test_names_codes_and_free_text(self):
        for typed, kept in (("IT", "Italy"), ("  italy ", "Italy"), ("usa", "United States"),
                            ("Atlantis", "Atlantis")):
            self.save(typed)
            self.assertEqual(self.stored()[0], kept)

    def test_refused_countries_stay_in_the_form(self):
        self.save("Italy", "90")
        for bad in ("x" * 101, "-", "..."):
            html = self.save(bad, "80")
            self.assertIn(f'value="{bad}"', html)
            self.assertIn('value="80"', html)
            self.assertIn("flash", html)
        self.assertEqual(self.stored(), ("Italy", {2027: 90}))

    def test_goal_values(self):
        for good, kept in (("", None), ("0", 0), ("365", 365), (" 12 ", 12), ("１２", 12)):
            self.save("Italy", good)
            self.assertEqual(self.stored()[1][2027], kept, good)
        for bad in ("366", "-1", "1.5", "ten", "²", "9" * 5000, "1e2"):
            self.assertIn("The Days Goal must be a whole number of days, from 0 to 365.",
                          self.save("Spain", bad))
            self.assertEqual(self.stored(), ("Italy", {2027: 12}))

    def test_a_goal_needs_a_country(self):
        self.assertIn("Choose your National Country to set a Days Goal.", self.save("", "90"))
        self.assertEqual(self.stored(), ("", {2027: None}))

    def test_sign_in_and_owner_only(self):
        other = self.signup("b@example.com", client=self.app.test_client())
        self.assertEqual(other.get("/year/2027/national").status_code, 404)
        self.save("Italy", "90", client=other)
        self.assertEqual(self.stored(), ("", {2027: None}))
        anon = self.app.test_client()
        for resp in (anon.get("/year/2027/national"), anon.post("/year/2027/national")):
            self.assertEqual(resp.status_code, 302)
            self.assertIn("/login", resp.headers["Location"])

    def test_the_year_deleted_meanwhile_saves_nothing(self):
        conn = other_connection(self)
        real = appmod.clean_place

        def meanwhile(value):
            conn.execute("DELETE FROM years")
            conn.commit()
            return real(value)

        with mock.patch.object(appmod, "clean_place", side_effect=meanwhile):
            html = self.save("Italy", "90")
        conn.close()
        self.assertIn("The year 2027 no longer exists", html)
        self.assertEqual(self.stored()[0], "")
        self.assertIn("The year 2027 no longer exists", self.save("Italy", "90"))  # before it

    def test_the_account_deleted_meanwhile(self):
        conn = other_connection(self)
        real = appmod.clean_place

        def meanwhile(value):
            conn.execute("DELETE FROM users")
            conn.commit()
            return real(value)

        with mock.patch.object(appmod, "clean_place", side_effect=meanwhile):
            html = self.save("Italy", "90")
        conn.close()
        self.assertIn("This account no longer exists.", html)


class CardTests(NationalCase):
    def test_four_cards_in_order_without_year_elapsed(self):
        html = self.html()
        stats = html[html.index('<section class="stats year-stats">'):]
        stats = stats[:stats.index("</section>")]
        titles = re.findall(r'<p class="stat-label">(.*?)</p>', stats)
        self.assertEqual(titles, ['Base <span class="stat-label-note">(for Nomad Life)</span>',
                                  "National Country", "Days in Base country",
                                  "Days outside Base country"])
        self.assertNotIn("Year elapsed", html)
        self.assertIn('<a class="fold-gear stat-gear" href="/year/2027/national" '
                      'data-tip="Manage National Country" aria-label="Manage National Country"></a>', stats)
        self.assertIn(".year-stats .stat", open(os.path.join(ROOT, "static/css/style.css")).read())

    def test_without_a_goal(self):
        self.save("Italy")
        self.add_movement(2027, "Rome", "Italy", "2027-01-01", "2027-02-08")
        part, text = self.card()
        self.assertIn("39 / 365", text)
        self.assertNotIn("goal", text)
        self.assertNotIn("goal-marker", part)
        self.assertIn('data-tip="144 days before 183"', part)

    def test_under_at_and_over_the_goal(self):
        self.save("Italy", "40")
        self.add_movement(2027, "Rome", "Italy", "2027-01-01", "2027-02-08")  # 39 days
        part, text = self.card()
        self.assertIn("39 / 40 goal", text)
        self.assertIn("1 day left", text)
        self.assertIn('<i class="goal-marker" style="left: 11.0%"></i>', part)
        self.assertNotIn("meter-hot", part)
        self.save("Italy", "39")
        part, text = self.card()
        self.assertIn("goal reached", text)
        self.assertNotIn("meter-hot", part)
        self.save("Italy", "38")
        part, text = self.card()
        self.assertIn("1 day over", text)
        self.assertIn("meter-hot", part)
        self.save("Italy", "30")
        self.assertIn("9 days over", self.card()[1])

    def test_a_goal_of_no_day(self):
        self.save("Italy", "0")
        self.assertIn("0 / 0 goal", self.card()[1])
        self.assertIn("goal reached", self.card()[1])
        self.add_movement(2027, "Rome", "Italy", "2027-01-01", "2027-01-01")
        self.assertIn("1 day over", self.card()[1])

    def test_the_line_is_one_to_stay_under(self):
        self.save("Italy")
        self.add_movement(2027, "Rome", "Italy", "2027-01-01", "2027-07-01")  # 182 days
        part, _ = self.card()
        self.assertIn('data-tip="1 day before 183"', part)
        self.assertNotIn("meter-hot", part)
        self.add_movement(2027, "Milan", "IT", "2027-07-02", "2027-07-02")
        part, _ = self.card()
        self.assertIn('data-tip="183 days reached"', part)
        self.assertIn("meter-tip is-short", part)
        self.assertIn("meter-hot", part)

    def test_shared_days_count_once(self):
        self.save("Italy")
        self.add_movement(2027, "Rome", "Italy", "2027-01-01", "2027-01-10")
        self.add_movement(2027, "Milan", "Italy", "2027-01-08", "2027-01-12")
        self.add_movement(2027, "Paris", "France", "2027-01-12", "2027-01-20")
        self.assertIn("11 / 365", self.card()[1])

    def test_the_base_as_national_country(self):
        self.save("Bulgaria")
        self.add_movement(2027, "Sofia", "Bulgaria", "2027-01-01", "2027-07-01")
        self.assertIn('data-tip="1 day short of 183"', self.card()[0])
        self.add_movement(2027, "Sofia", "Bulgaria", "2027-07-02", "2027-07-02")
        part, _ = self.card()
        self.assertIn('data-tip="At least 183 days"', part)
        self.assertIn("meter-tip is-ok", part)
        self.assertNotIn("meter-hot", part)  # there the line is the aim
        self.save("Bulgaria", "100")
        self.assertIn("meter-hot", self.card()[0])  # but the goal is one's own maximum
        days = self.days_card(self.html())
        self.assertIn('<span class="tag">Base</span> <span class="tag">National</span>', days)

    def test_the_country_is_escaped(self):
        self.save("<b>Nowhere</b>")
        self.assertIn("&lt;b&gt;Nowhere&lt;/b&gt;", self.html())
        self.assertNotIn("<b>Nowhere", self.html())
        self.assertNotIn("<b>Nowhere", self.client.get("/year/2027/national").get_data(as_text=True))


class ListedTests(NationalCase):
    def test_days_per_country_lists_it_even_without_days(self):
        self.save("Italy")
        days = self.days_card(self.html())
        self.assertIn('Italy  <span class="tag">National</span>', days.replace("\n", ""))
        self.assertIn("0 days (0 so far)", days)
        self.add_movement(2027, "Rome", "italy", "2027-01-01", "2027-01-02")
        days = self.days_card(self.html())
        self.assertEqual(days.count('<span class="tag">National</span>'), 1)
        self.assertEqual(days.count("<li>"), 2)

    def test_colors_calendar_and_map_do_not_change(self):
        for place in ("France", "Spain", "Japan"):
            day = {"France": 1, "Spain": 2, "Japan": 3}[place]
            self.add_movement(2027, "", place, f"2027-01-0{day}", f"2027-01-0{day}")

        def parts():
            html = self.html()
            return (re.findall(r'<td[^>]*class="[^"]*cal-[^"]*"[^>]*>', html),
                    re.findall(r'data-legend-key="[^"]*"|cal-swatch[^"]*', html),
                    re.findall(r'class="map-pin[^"]*"', html))

        before = parts()
        self.save("Italy", "90")
        self.assertEqual(parts(), before)

    def test_rows_stay_as_they_were(self):
        year = {"year": 2027, "base_country": "Bulgaria", "national_goal": None}
        stats = appmod.compute_stats(year, [], "Italy")
        self.assertEqual([r["country"] for r in stats["rows"]], ["Bulgaria"])
        self.assertEqual([r["country"] for r in stats["country_rows"]], ["Bulgaria", "Italy"])
        self.assertEqual(stats["national"]["days"], 0)
        # Without it (the public calendar, the colors) the year needs no goal.
        self.assertIsNone(appmod.compute_stats({"year": 2027, "base_country": "Bulgaria"}, [])["national"])


class SharedTests(DelegateCase):
    def setUp(self):
        super().setUp()
        self.client.post("/year/2026/national", data={"national_country": "Iceland",
                                                      "national_goal": "77"})

    def test_a_delegate_sees_the_owners_card_read_only(self):
        self.d.post("/year/new", data={"year": "2026", "base_city": "Oslo", "base_country": "Norway"})
        self.invite()
        _, sid = self.accept()
        html = self.text(self.d.get(f"/shared/{sid}/year/2026"))
        card = html[html.index('<div class="card stat stat-national">'):]
        card = card[:card.index('<div class="card stat">')]
        self.assertIn("Iceland", card)
        self.assertIn("77 goal", card)
        self.assertNotIn("<a ", card)
        self.assertNotIn("/national", html)
        for method in (self.d.get, self.d.post):
            self.assertEqual(method(f"/shared/{sid}/year/2026/national").status_code, 404)
        self.client.post("/year/2026/national", data={"national_country": ""})
        html = self.text(self.d.get(f"/shared/{sid}/year/2026"))
        self.assertIn("No National Country", html)
        self.assertNotIn("Choose your National Country", html)

    def test_the_public_calendar_never_shows_it(self):
        self.client.post("/settings", data={"action": "public_calendar", "value": "on"})
        with self.db() as conn:
            token = conn.execute("SELECT token FROM public_calendars").fetchone()[0]
        html = self.text(self.app.test_client().get(f"/c/{token}/2026"))
        self.assertIn("Italy", html)
        for word in ("Iceland", "National", "77"):
            self.assertNotIn(word, re.sub(r"\?v=\w+|/c/[\w-]+", "", html))


class PackageTests(NationalCase):
    def setUp(self):
        super().setUp()
        self.set_plan("pro")

    def blocks(self, today):
        with self.app.test_request_context(), mock.patch.object(appmod, "user_today", return_value=today):
            row = db.query("SELECT * FROM years", one=True)
            data = appmod.build_package_data(row, False)
            return data, str(package.summary_blocks(data))

    def test_nothing_when_not_set(self):
        _, zf = self.package(2027)
        readme = zf.read(f"{self.root(zf)}/ReadMe.md").decode()
        self.assertNotIn("ational country", readme)
        self.assertNotIn("ational country", self.blocks(appmod.date(2027, 6, 1))[1])
        self.assertEqual([r["is_national"] for r in self.read_csv(zf, "country-totals.csv")], ["no"])

    def test_set_with_a_goal(self):
        self.save("Italy", "90")
        self.add_movement(2027, "Rome", "Italy", "2027-05-28", "2027-06-06")
        data, text = self.blocks(appmod.date(2027, 6, 1))
        for part in ("National country: Italy", "('Days in national country, Italy (IT)', '10 of 365')",
                     "('Days in national country, Italy (IT)', '5')",
                     "('Days goal in national country (at most)', '90')", "Italy (national)"):
            self.assertIn(part, text)
        _, zf = self.package(2027)
        readme = zf.read(f"{self.root(zf)}/ReadMe.md").decode()
        self.assertIn("- **National country:** Italy (IT) (days goal: at most 90)", readme)
        rows = {r["country"]: r for r in self.read_csv(zf, "country-totals.csv")}
        self.assertEqual(rows["Italy"]["is_national"], "yes")
        self.assertEqual(rows["Bulgaria"]["is_national"], "no")
        self.assertTrue(zf.read(f"{self.root(zf)}/summary.pdf").startswith(b"%PDF"))

    def test_without_days_or_goal(self):
        self.save("Italy")
        data, text = self.blocks(appmod.date(2026, 6, 1))
        self.assertIn("'0 of 365'", text)
        self.assertNotIn("Days goal", text)
        _, zf = self.package(2027)
        self.assertEqual([(r["country"], r["days"]) for r in self.read_csv(zf, "country-totals.csv")],
                         [("Bulgaria", "0"), ("Italy", "0")])

    def test_the_readme_escapes_it(self):
        self.save("*Home* | x")
        _, zf = self.package(2027)
        self.assertIn("- **National country:** \\*Home\\* \\| x\n",
                      zf.read(f"{self.root(zf)}/ReadMe.md").decode())
