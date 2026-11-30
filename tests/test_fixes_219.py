"""2.1.9: larger fonts on the National Country and Base pages."""
import os

from tests.helpers import AppTestCase

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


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
