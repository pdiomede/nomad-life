"""2.1.8: a bug hunt over the National Country, and the larger fonts of its page and the Base's.
The calendar's fixes of 2.1.8 are in tests/test_one_calendar.py."""
import os

from tests.helpers import AppTestCase
from tests.test_delegates import DelegateCase
from tests.test_national_country import NationalCase

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def css():
    with open(os.path.join(ROOT, "static", "css", "style.css"), encoding="utf-8") as f:
        return f.read()


class StalePageTests(NationalCase):
    """The country is the account's, its page a year's: a page left open undid, without a word,
    what another year's page had saved since (an empty one removed every year's goal too)."""

    def send(self, was, country, goal, year=2027):
        return self.client.post(f"/year/{year}/national", data={
            "was": was, "national_country": country, "national_goal": goal},
            follow_redirects=True).get_data(as_text=True)

    def setUp(self):
        super().setUp()
        self.new_year(2028, "Sofia", "Bulgaria")
        self.save("Italy", "90", 2028)

    def test_an_empty_page_removes_nothing(self):
        html = self.send("", "", "")
        self.assertIn("Your National Country was changed meanwhile, so nothing was saved.", html)
        self.assertIn('value="Italy"', html)
        self.assertEqual(self.stored(), ("Italy", {2027: None, 2028: 90}))

    def test_an_old_country_does_not_come_back(self):
        self.save("Spain", "90", 2028)
        self.send("Italy", "Italy", "60")
        self.assertEqual(self.stored(), ("Spain", {2027: None, 2028: 90}))

    def test_a_current_page_saves(self):
        self.assertIn('name="was" value="Italy"', self.client.get("/year/2027/national").get_data(as_text=True))
        self.send("Italy", "Spain", "60")
        self.assertEqual(self.stored(), ("Spain", {2027: 60, 2028: 90}))
        self.send("Spain", "", "60")
        self.assertEqual(self.stored(), ("", {2027: None, 2028: None}))

    def test_the_form_sent_twice(self):
        for _ in range(2):
            self.assertIn("National Country updated.", self.send("Italy", "Spain", "60"))
        self.send("Spain", "", "")
        self.assertIn("Nothing changed.", self.send("Spain", "", ""))

    def test_a_refused_page_keeps_what_it_showed(self):
        self.assertIn('name="was" value="Oldland"', self.send("Oldland", "Italy", "-1"))


class CardFixTests(NationalCase):
    def test_red_says_why_also_under_a_higher_goal(self):
        # 190 of a goal of 200: the bar was red and the text said "10 days left".
        self.save("Italy", "200")
        self.add_movement(2027, "Rome", "Italy", "2027-01-01", "2027-07-09")
        part, _ = self.card()
        self.assertIn('<span class="goal-over">183 days reached</span>', part)
        self.assertNotIn("days left", part)
        self.save("Italy")  # and without a goal, with the marker off, nothing said it
        self.assertIn('<span class="goal-over">183 days reached</span>', self.card()[0])

    def test_not_red_at_the_base(self):
        self.save("Bulgaria", "200")
        self.add_movement(2027, "Sofia", "Bulgaria", "2027-01-01", "2027-07-09")
        part, text = self.card()
        self.assertNotIn("goal-over", part)
        self.assertIn("10 days left", text)

    def test_the_name_is_the_one_given(self):
        self.add_movement(2027, "", "atlantis", "2027-01-01", "2027-01-02")
        self.save("Atlantis")
        self.assertIn("<bdi>Atlantis</bdi>", self.card()[0])

    def test_a_right_to_left_name_keeps_the_days_in_place(self):
        self.save("أرض", "90")
        self.assertIn("<bdi>أرض</bdi>, <span class=\"nowrap\">90 days left</span>", self.card()[0])

    def test_the_triangle_stays_clear_of_the_text(self):
        self.assertIn(".stat-national .meter-tip { margin-top: -2px; }", css())

    def test_numbers_line_up_without_subgrid(self):
        self.assertIn("{ .year-stats .stat-foot { min-height: calc(1.5em + 18px); } }", css())


class DisclosureTests(DelegateCase):
    def test_settings_say_delegates_see_it(self):
        self.assertIn("your National Country with its Days Goals", self.text(self.client.get("/settings")))


class PlacePageFontTests(AppTestCase):
    def test_both_pages_use_the_larger_text(self):
        self.signup()
        self.new_year(2027, "Sofia", "Bulgaria")
        for page in ("national", "base"):
            html = self.client.get(f"/year/2027/{page}").get_data(as_text=True)
            for text in ('<div class="narrow place-page">', '<p class="eyebrow place-eyebrow">',
                         '<section class="card place-card">'):
                self.assertEqual(html.count(text), 1, (page, text))

    def test_the_sizes(self):
        with open(os.path.join(ROOT, "static", "css", "style.css"), encoding="utf-8") as f:
            css = f.read()
        for rule in (".place-eyebrow { font-size: 14px; }", ".place-page .card h2 { font-size: 20px; }",
                     ".place-card label, .place-card .small { font-size: 16px; }",
                     ".place-card input { font-size: 18px; }", ".place-card .btn { font-size: 16px; }"):
            self.assertIn(rule, css)
