"""Nomad Life: track your yearly movements and keep your receipts in one place."""
import array
import base64
import csv
import functools
import hashlib
import hmac
import io
import ipaddress
import json
import math
import mimetypes
import os
import re
import secrets
import sqlite3
import struct
import tempfile
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode, urlsplit
import uuid
from collections import OrderedDict
import unicodedata
import zipfile
from datetime import date, datetime, timedelta, timezone

import click
import segno
import webauthn
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url, options_to_json
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, AuthenticatorTransport,
                                      PublicKeyCredentialDescriptor, ResidentKeyRequirement,
                                      UserVerificationRequirement)
from dotenv import load_dotenv
from flask import (Flask, Response, abort, after_this_request, current_app, flash, g,
                   get_flashed_messages, has_request_context, redirect, render_template, request, send_file,
                   send_from_directory, session, stream_with_context, url_for)
from markupsafe import escape
from flask_login import (LoginManager, UserMixin, current_user, login_required,
                         login_url, login_user, logout_user, user_loaded_from_cookie)
from flask_wtf.csrf import CSRFError, CSRFProtect
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.routing import IntegerConverter
from werkzeug.security import check_password_hash, generate_password_hash

import db
import package
from countries import COUNTRIES, COUNTRY_CODES, COUNTRY_DATA, flag_emoji
from countries_geo import COUNTRY_POINTS
import mailer
from mailer import LOGO_CID, send_email

APP_VERSION = "2.1.8"
# "Contact Us" in the footer of every page, the landing page included (static/404.html, a
# standalone file, repeats the address).
CONTACT_EMAIL = "info@nomadlife.pro"
# Where the documentation sends people who need help (a lost phone, questions).
SUPPORT_EMAIL = "support@nomadlife.pro"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# Content types are derived from the extension, never from the browser.
MIME_TYPES = {
    "pdf": "application/pdf",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "heic": "image/heic",
    "webp": "image/webp",
}
ALLOWED_EXTENSIONS = set(MIME_TYPES)
# Hyphens and dashes count as a space, so "Guinea Bissau" is Guinea-Bissau (theme.js folds
# the same way).
FOLD_SPACES = {ord(ch): " " for ch in "-\u2010\u2011\u2012\u2013\u2014\u2015"}


def fold(value):
    """Search key: no accents, no case, single spaces, a hyphen as a space, "&" as "and" and no
    dots ("Côte d’Ivoire" -> "cote d'ivoire", "Trinidad & Tobago" -> "trinidad and tobago",
    "U.S.A." -> "usa")."""
    value = unicodedata.normalize("NFKD", value.replace("\u2019", "'"))
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    # Dots go ("U.S.A." is "usa", "St. Lucia" is "st lucia"), as in theme.js.
    return " ".join(value.translate(FOLD_SPACES).replace("&", " and ").replace(".", "")
                    .casefold().split())


# Canonical names win over codes, and codes over aliases, when keys collide.
COUNTRY_LOOKUP = {}
for _pass in (0, 1, 2):
    for _name, _code, _aliases in COUNTRY_DATA:
        for _key in ((_name,), (_code,), _aliases)[_pass]:
            COUNTRY_LOOKUP.setdefault(fold(_key), _name)
DOCUMENT_KINDS = OrderedDict([
    ("rental_contract", "Rental contract"),
    ("accommodation", "Hotel / Home rent"),
    ("flight", "Flight ticket"),
    ("other", "Other"),
])
RESIDENCE_THRESHOLD = 183
# Plans, cheapest first. Free takes its limits from config.env (USER_QUOTA_MB, MAX_RECEIPT_MB);
# a paid plan is never below Free. Paid plans are yearly only (Stripe, see "billing"): a
# monthly payment of a few cents would mostly go to card fees. users.plan follows Stripe's
# webhook, or an admin's choice for a gift.
PLANS = OrderedDict([
    # "year_cents": the price of a year, in US cents, before VAT or sales tax (Stripe adds it
    # at checkout where it applies). It must match the plan's Stripe price. "package" is the
    # accountant package, from Pro on.
    ("free", {"name": "Free", "year_cents": 0, "quota_mb": None, "receipt_mb": None,
              "package": False, "extras": []}),
    ("pro", {"name": "Pro", "year_cents": 999, "quota_mb": 5 * 1024, "receipt_mb": 25,
             "package": True, "extras": ["Accountant package (PDF, spreadsheets, receipts)"]}),
    ("plus", {"name": "Nomad+", "year_cents": 1999, "quota_mb": 25 * 1024, "receipt_mb": 50,
              "package": True, "extras": ["Priority support"]}),
])
PLAN_CURRENCY, PLAN_SYMBOL = "USD", "$"
# Stripe (billing): API, timeouts, how old a webhook signature may be, the largest event body
# read, and the subscription states that still pay for a plan (past_due: Stripe is retrying
# the card, so the plan stays meanwhile).
STRIPE_API_URL = "https://api.stripe.com/v1/"
# Every request names this API version, so what Stripe sends back never changes under the app
# when the account's default version moves on; create the webhook endpoint with the same one.
STRIPE_API_VERSION = "2026-08-26.dahlia"
STRIPE_TIMEOUT_SECONDS = 10
STRIPE_TOLERANCE_SECONDS = 300
BILLING_WEBHOOK_MAX = 256 * 1024
PAID_STATUSES = ("active", "trialing", "past_due")
# States in which a subscription still exists and Stripe may charge it again: no second
# checkout, no account deletion, "Manage billing" instead (Stripe counts these as active).
OPEN_STATUSES = PAID_STATUSES + ("unpaid", "paused")
# The company that runs Nomad Life and sells its plans (legal pages, footer, structured data).
COMPANY = {"name": "Nemax Tech LLC", "short": "Nemax Tech", "url": "https://nemax.tech",
           "city": "Sofia", "country": "Bulgaria", "country_code": "BG", "uic": "207405380",
           "vat": "BG207405380"}
MAX_PRICE_CENTS = 1_000_000  # $10,000, a sanity cap for prices typed on the admin page
PLAN_FEATURES = ["Unlimited years and stays", "Days per country with the 183 day line"]
NOTES_MAX = 5000
UPLOAD_GONE = "This stay or year no longer exists, so the file was not saved."
MOVEMENTS_PER_PAGE = 10
PER_PAGE_OPTIONS = (10, 25, 50)
SITE_TITLE = "Nomad Life | Every day. Every place."
SITE_DESCRIPTION = ("Track the days you spend in each country and keep your travel receipts safe, "
                    "all in one place. Made for digital nomads.")
SHARE_TEXT = "Track the days you spend in each country and keep your travel receipts safe."
# Search result snippet for the landing page (title under 60 and description under 160 characters).
# Public guides (/guides/<slug>, templates/guides/<slug>.html), for people searching about
# day counting and tax residency. Indexable and in the sitemap; updated is the date shown on
# the page, in its structured data and as the sitemap's lastmod: change it with the text.
GUIDES = [
    {"slug": "183-day-rule", "updated": "2026-10-02",
     "title": f"The {RESIDENCE_THRESHOLD} day rule, explained for digital nomads",
     "seo_title": f"The {RESIDENCE_THRESHOLD} day rule explained for digital nomads | Nomad Life",
     "description": (f"What the {RESIDENCE_THRESHOLD} day rule really says about tax residency, "
                     "why staying under it "
                     "everywhere does not make you tax free, and how to keep a record that holds "
                     "up.")},
    {"slug": "count-days-in-a-country", "updated": "2026-11-06",
     "title": "How to count the days you spend in each country",
     "seo_title": "How to count your days in each country | Nomad Life",
     "description": ("Arrival and departure days, overlapping stays, short trips and leap years: "
                     "how to count your days per country correctly, and how to rebuild a past "
                     "year.")},
    {"slug": "proof-of-residence-documents", "updated": "2026-10-02",
     "title": "Which documents prove where you lived",
     "seo_title": "Proof of residence documents for digital nomads | Nomad Life",
     "description": ("The rental contracts, bills, tickets and statements that show where you "
                     "spent your year, which ones carry the most weight, and how long to keep "
                     "them.")},
]
GUIDES_BY_SLUG = {g["slug"]: g for g in GUIDES}
# Legal pages (/terms, /privacy, /refunds, templates/legal/<endpoint>.html): public and
# indexable; updated is the date on the page and the sitemap's lastmod.
LEGAL_PAGES = {
    "terms": {"title": "Terms of Service", "updated": "2026-10-02",
              "description": "The terms for using Nomad Life and its paid plans."},
    "privacy": {"title": "Privacy Policy", "updated": "2026-11-30",
                "description": "What Nomad Life stores about you, why, for how long, and your "
                               "rights."},
    "refunds": {"title": "Refund Policy", "updated": "2026-10-02",
                "description": "How cancelling and refunds work for Nomad Life's yearly plans."},
    # The Policy of /.well-known/security.txt: how to report a vulnerability.
    "security": {"title": "Security Policy", "updated": "2026-10-02",
                 "description": "How to report a security problem in Nomad Life, and what we "
                                "do with your report."},
}
# Days after a payment (the first one or a renewal) in which it is refunded in full on request.
REFUND_DAYS = 14
GUIDES_TITLE = "Guides for digital nomads | Nomad Life"
GUIDES_DESCRIPTION = (f"Plain guides on the {RESIDENCE_THRESHOLD} day rule, counting your days per "
                      "country and the "
                      "documents that prove where you lived.")
DOCS_TITLE = "Documentation | Nomad Life"
DOCS_DESCRIPTION = ("How to use Nomad Life: set up a year and your base, log your stays, see how "
                    "days are counted toward the 183 day line, keep receipts and download the "
                    "accountant package.")
SEO_TITLE = "Digital nomad day tracker and receipt vault | Nomad Life"
SEO_DESCRIPTION = ("Count your days in each country, watch the 183 day line and keep rental contracts, "
                   "hotel bills and flight tickets in one place. Free for digital nomads.")
# Table of contents of /docs: (id, title, [(id, title) of the subsections]), in page order.
# tests/test_docs.py checks it against the sections of templates/docs.html.
DOCS_TOC = [
    ("getting-started", "Getting started", [("sign-up", "Create your account"),
                                            ("sign-in", "Sign in and passwords")]),
    ("years", "Years and your base", [("create-year", "Create a year"),
                                      ("base", "Change your base or delete a year"),
                                      ("national-country", "Your National Country")]),
    ("movements", "Movements", [("add-movement", "Add a movement"),
                                ("country-picker", "The country picker"),
                                ("edit-movement", "Edit or delete a movement"),
                                ("auto-movements", "Movements from Google Calendar")]),
    ("counting", "How days are counted", [("counting-example", "A worked example"),
                                          ("threshold", "The 183 day line")]),
    ("dashboard", "Your dashboard", [("cards", "The four cards"),
                                     ("movements-table", "The Movements table"),
                                     ("days-per-country", "Days per country"),
                                     ("calendar", "The calendar"),
                                     ("map", "The map")]),
    ("receipts", "Receipts", [("upload", "Upload a receipt"),
                              ("manage-receipts", "Download, rename or delete"),
                              ("storage", "Storage")]),
    ("package", "Accountant package", []),
    ("plans", "Plans", [("billing", "Upgrade and billing")]),
    ("settings", "Settings", [("profile", "Name, password and email"),
                              ("calendar-integration", "Calendar integration"),
                              ("delegates", "Delegates"),
                              ("two-factor", "Two-factor sign in"),
                              ("devices", "Devices and activity"),
                              ("delete-account", "Delete your account")]),
    ("support", "Support", []),
    ("troubleshooting", "Troubleshooting", [("no-email", "No confirmation email"),
                                            ("too-many", "Too many failed sign in attempts"),
                                            ("lost-phone", "Lost phone with the authenticator app"),
                                            ("refused", "A receipt is refused"),
                                            ("numbers", "The day count looks wrong")]),
    ("shortcuts", "Keyboard shortcuts", []),
]
# Paths that need an account. Kept out of search engines via robots.txt.
PRIVATE_PATHS = ["/app", "/year/", "/movements/", "/documents/", "/reset/", "/verify/", "/admin",
                 "/account", "/settings", "/plan", "/support", "/shared"]
# Not /c/ (the public calendar links): a crawler kept out by robots.txt never reads their
# noindex, and may list a linked address (with its secret) without its contents.
ADMIN_USERS_PER_PAGE = 10
# Free page that shows where an IP address is (city, country, network owner), opened from the
# admin account page.
IP_LOOKUP_URL = "https://ipinfo.io/"
MAX_QUOTA_MB = 1024 * 1024  # 1 TB, a sanity cap for quotas typed on the admin page
RESET_TOKEN_MAX_AGE = 3600
# A new account must be confirmed from its email within this time, or it is deleted.
VERIFY_MINUTES = 20
PURGE_EVERY_SECONDS = 60
# At most one email per account in this time, so sign up, sign in or "forgot password" cannot
# be used to flood someone's inbox (and get the Gmail account blocked for spam).
EMAIL_COOLDOWN_SECONDS = 60
# Password guessing limits: failed sign ins (or wrong current passwords on the Settings page)
# within LIMIT_WINDOW_MINUTES, per account and per IP address, and password reset requests
# per IP address.
LIMIT_WINDOW_MINUTES = 15
# A browser that signed in before carries a device cookie: its failures count per device
# instead of per account, so strangers failing on purpose cannot lock the owner out.
LIMITS = {("fail", "email"): 5, ("fail", "device"): 5, ("fail", "ip"): 20,
          ("forgot", "ip"): 5, ("signup", "ip"): 10,
          # Wrong two-factor codes count apart from passwords, and only a right code clears
          # them, so typing the password again never buys more guesses.
          ("code", "email"): 5, ("code", "ip"): 20,
          # Support: new tickets and messages per account.
          ("ticket", "email"): 5, ("ticket_msg", "email"): 30,
          # Delegate invitation emails (Invite and Send again) per account, and per invited
          # address whoever sends them (Remove and Invite again cannot flood a stranger).
          ("delegate", "email"): 10, ("delegate_to", "email"): 3,
          # hCaptcha answers checked per network: each check is a blocking call to hCaptcha
          # before any other limit, so one address posting made up answers must not be able to
          # tie up workers or get this server rate limited there (which refuses everyone).
          ("captcha", "ip"): 30,
          # "You already have an account" mails per address: sign up is open to anyone.
          ("exists", "email"): 2,
          # Checkout and portal sessions asked from Stripe, per account.
          ("billing", "email"): 10,
          # Accountant packages built per account (each reads and re-compresses every receipt).
          ("package", "email"): 6}
DEVICE_COOKIE = "nomadlife_device"
DEVICE_MAX_AGE = 365 * 24 * 3600
# Sign up and sign in hash passwords with scrypt (about 32 MB of memory each), so only a few
# may run at once.
HASH_SLOTS = threading.BoundedSemaphore(4)
# Place names and the number of stays per year are capped so one account cannot fill the
# disk or make its dashboard slow for everyone.
PLACE_MAX = 100
# First and last name on the Settings page, each.
NAME_MAX = 60
MOVEMENTS_MAX = 1000
# Receipts per year and per account. The storage quota counts bytes of ZIP, and a tiny file
# still takes a disk block and an inode, so tens of thousands of them could fill the disk, and
# every page listing them would render a row for each.
RECEIPTS_YEAR_MAX = 1000
RECEIPTS_ACCOUNT_MAX = 5000
# The quota counts the ZIP, but the accountant package unpacks, hashes and packs every receipt
# again and is sent whole: a 25 MB file of zeros is a 25 KB ZIP. Real receipts (PDFs, photos)
# compress a few times at most, so a file of RECEIPT_RATIO_FROM bytes or more that compresses
# more than RECEIPT_MAX_RATIO times is refused.
RECEIPT_RATIO_FROM = 1024 * 1024
RECEIPT_MAX_RATIO = 25
# Delegates (Settings): people an account lets view it, read only, invitations included.
DELEGATES_MAX = 5
# How often a delegate's visits update "last viewed" on the owner's Settings page.
DELEGATE_SEEN_MINUTES = 60
# Security history kept on the admin and Settings pages.
AUDIT_DAYS = 365
ADMIN_AUDIT_PER_PAGE = 20
# Security Activity menu: "last 30 days" exports and purges cover this many days; exports
# read the log this many rows at a time, so a year of events is never held in memory.
AUDIT_EXPORT_DAYS = 30
AUDIT_EXPORT_CHUNK = 1000
AUDIT_RANGES = {"30": f"last-{AUDIT_EXPORT_DAYS}-days", "all": "all"}
# Two-factor sign in (TOTP, RFC 6238): 6 digits every 30 seconds, one step of clock drift
# either way, and this long to type the code after the password.
# Passkeys: at most this many per account; names as long as a first name; a ceremony (the
# browser's passkey prompt) must finish within these seconds; the credential JSON a form may
# carry (a few KB in practice).
PASSKEYS_MAX = 10
PASSKEY_CEREMONY_SECONDS = 300
PASSKEY_CREDENTIAL_MAX = 64 * 1024
TOTP_STEP_SECONDS = 30
TOTP_PENDING_SECONDS = 300
# A signed in browser not seen for this long is forgotten (the cookies last 30 days).
SESSION_IDLE_DAYS = 31
# Passwords are checked against Have I Been Pwned's list of breached passwords. Only the
# first 5 characters of the password's SHA-1 leave the server (k-anonymity), and the check is
# skipped when the service does not answer in time.
PWNED_URL = "https://api.pwnedpasswords.com/range/"
PWNED_TIMEOUT_SECONDS = 3
# hCaptcha on Sign up and Forgot password (off while config.env has no keys).
HCAPTCHA_VERIFY_URL = "https://api.hcaptcha.com/siteverify"
HCAPTCHA_TIMEOUT_SECONDS = 5
# The off screen field no person sees: only bots fill it in. Not called "website" or the like,
# which password managers fill from a saved identity (the person would get no email).
HONEYPOT_FIELD = "hp_check"
# hCaptcha refusals that mean config.env is wrong, not that a bot answered: every form fails.
# (not-using-dummy-secret: the test site key with a real secret.)
HCAPTCHA_CONFIG_ERRORS = frozenset({"missing-input-secret", "invalid-input-secret",
                                    "sitekey-secret-mismatch", "not-using-dummy-passcode",
                                    "not-using-dummy-secret"})
# Gmail ignores dots, so bots sign up as t.o.n.yluu.5.5.95@gmail.com: one mailbox, endless
# "new" addresses. People rarely use more than two (first.middle.last).
GMAIL_DOMAINS = ("gmail.com", "googlemail.com")
GMAIL_MAX_DOTS = 2
# First bytes of each allowed receipt type, so a renamed file (an HTML page saved as .pdf,
# say) is refused. PDFs may start with a little junk before %PDF (allowed by the format).
FILE_SIGNATURES = {
    "png": lambda h: h.startswith(b"\x89PNG\r\n\x1a\n"),
    "jpg": lambda h: h.startswith(b"\xff\xd8\xff"),
    "jpeg": lambda h: h.startswith(b"\xff\xd8\xff"),
    "webp": lambda h: h[:4] == b"RIFF" and h[8:12] == b"WEBP",
    "heic": lambda h: h[4:8] == b"ftyp" and h[8:12] in (b"heic", b"heix", b"hevc", b"hevx",
                                                        b"heim", b"heis", b"mif1", b"msf1"),
    # The header may start anywhere in the first 1024 bytes, so look 4 bytes further.
    "pdf": lambda h: b"%PDF-" in h[:1028],
}
# Content-Security-Policy of every HTML page. Scripts only from static/js (no inline scripts or
# on* attributes anywhere); inline style attributes stay allowed for the meters and map pins.
CSP = ("default-src 'self'; script-src 'self'; "
       "style-src 'self' 'unsafe-inline'; "
       "font-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'")
# The same policy on the pages that show the hCaptcha widget (its script, iframe, styles and
# requests come from hcaptcha.com); every other page keeps CSP.
HCAPTCHA_HOSTS = "https://hcaptcha.com https://*.hcaptcha.com"
CAPTCHA_CSP = (CSP.replace("script-src 'self'", f"script-src 'self' {HCAPTCHA_HOSTS}")
               .replace("style-src 'self'", f"style-src 'self' {HCAPTCHA_HOSTS}")
               .replace("connect-src 'self'", f"connect-src 'self' {HCAPTCHA_HOSTS}")
               .replace("object-src", f"frame-src {HCAPTCHA_HOSTS}; object-src"))
# The plan page's forms answer with a redirect to Stripe's checkout or customer portal, and
# browsers hold such redirects to form-action too: only that page may send them there.
STRIPE_FORM_HOSTS = "https://checkout.stripe.com https://billing.stripe.com"
BILLING_CSP = CSP.replace("form-action 'self'", f"form-action 'self' {STRIPE_FORM_HOSTS}")
# Likewise the Settings page's Connect Google Calendar form answers with a redirect to Google.
GOOGLE_FORM_HOSTS = "https://accounts.google.com"
CALENDAR_CSP = CSP.replace("form-action 'self'", f"form-action 'self' {GOOGLE_FORM_HOSTS}")
# Browser features no page uses: refused for the page and anything it embeds (hCaptcha too).
PERMISSIONS_POLICY = ("accelerometer=(), browsing-topics=(), camera=(), display-capture=(), "
                      "geolocation=(), gyroscope=(), magnetometer=(), microphone=(), midi=(), "
                      "payment=(), usb=()")
# /.well-known/security.txt (RFC 9116): its Expires is always this far ahead.
SECURITY_TXT_DAYS = 180
EMAIL_CHANGE_MAX_AGE = 3600
# How long the "undo this change" link sent to the old address works.
EMAIL_REVERT_MAX_AGE = 7 * 24 * 3600

# config.env is the source of truth, as the README says: it overrides variables that happen to
# be exported in the shell (SECRET_KEY or DATABASE_PATH from another project, for example).
load_dotenv(os.path.join(BASE_DIR, "config.env"), override=True)
mimetypes.add_type("application/manifest+json", ".webmanifest")


def _abs(path):
    path = os.path.expanduser(path)  # "~/NomadReceipts" is the home folder, not a folder named ~
    return path if os.path.isabs(path) else os.path.join(BASE_DIR, path)


def clean_place(value):
    """A city or country as typed: composed (NFC), spaces collapsed, control and invisible
    format characters (such as U+202E, which reverses how text is shown) and blank letters
    removed, but the zero width joiners kept (Persian and Sinhala names need them). "" when
    nothing visible is left, so a place made of invisible characters counts as missing."""
    value = unicodedata.normalize("NFC", value or "")
    value = "".join(ch for ch in value if ch not in BLANK_LETTERS
                    and (unicodedata.category(ch)[0] != "C" or ch.isspace() or ch in JOINERS))
    value = " ".join(value.split())
    return value if visible(value) else ""


# Characters that draw nothing although they count as letters, so a "name" made of them would
# look empty. Zero width joiners (U+200C, U+200D) are kept: Persian, Sinhala and emoji need them.
BLANK_LETTERS = {"\u115f", "\u1160", "\u3164", "\uffa0", "\u2800"}
JOINERS = {"\u200c", "\u200d"}


def hidden_char(ch):
    """A control (Cc), invisible format (Cf, such as U+202E) or surrogate character, or a
    noncharacter: removed from typed text. Characters this server's Unicode version does not
    know yet (Cn: the newest emoji, sent by phones a year before Python learns them) and
    private use ones are kept."""
    cat = unicodedata.category(ch)
    if cat == "Cn":
        cp = ord(ch)
        return 0xFDD0 <= cp <= 0xFDEF or (cp & 0xFFFE) == 0xFFFE
    return cat in ("Cc", "Cf", "Cs")


def visible(text):
    """Text holds something one can read: a character that is not a space, an invisible
    format or control character, a blank letter, or only a mark (a variation selector or
    combining grapheme joiner alone draws nothing)."""
    return any(unicodedata.category(ch)[0] not in "MZ" and not hidden_char(ch)
               and ch not in BLANK_LETTERS for ch in text)


def clean_name(value):
    """A first or last name as typed: control and format characters removed (U+202E and the
    like) except the joiners, blank letters removed, spaces collapsed, composed (NFC) so the
    same name always compares equal. "" when nothing visible is left."""
    value = unicodedata.normalize("NFC", value or "")
    kept = "".join(ch for ch in value if ch not in BLANK_LETTERS
                   and (not hidden_char(ch) or ch.isspace() or ch in JOINERS))
    name = " ".join(kept.split())
    return name if visible(name) else ""


def full_name(row):
    """"First Last" of a users row, or "" when no name was given."""
    keys = row.keys()
    first = row["first_name"] if "first_name" in keys else ""
    last = row["last_name"] if "last_name" in keys else ""
    return " ".join(part for part in (first, last) if part)


def valid_email(email):
    """Pragmatic address check: one @, no spaces or brackets, a dotted domain with a real TLD."""
    if len(email) > 254 or email.count("@") != 1:
        return False
    local, domain = email.split("@")
    # Control and invisible format characters (such as U+202E, which shows text reversed) are
    # refused, so an address can never be displayed as a different one.
    if not local or any(ch.isspace() or ch in '<>()[],;:"' or unicodedata.category(ch)[0] == "C"
                        for ch in email):
        return False
    labels = domain.split(".")
    return len(labels) >= 2 and all(labels) and len(labels[-1]) >= 2


def password_fingerprint(password_hash):
    """Short digest of the password hash. Changes whenever the password changes."""
    return hashlib.sha256(password_hash.encode()).hexdigest()[:16]


class User(UserMixin):
    def __init__(self, row, sid=None):
        self.id = row["id"]
        self.sid = sid  # the user_sessions row of this browser
        self.email = row["email"]
        self.fingerprint = password_fingerprint(row["password_hash"])
        self.version = row["session_version"] if "session_version" in row.keys() else 0
        self.plan = row["plan"] if "plan" in row.keys() and row["plan"] in PLANS else "free"
        self.first_name = row["first_name"] if "first_name" in row.keys() else ""
        self.name = full_name(row)  # shown in the header menu instead of the email

    @property
    def is_admin(self):
        from flask import current_app
        return self.email in current_app.config["ADMIN_EMAILS"]

    def get_id(self):
        # Binding the session to the password means a reset signs out every other session; the
        # version (only added once raised, so older sessions keep working) does the same when
        # an account is disabled.
        base = f"{self.id}:{self.fingerprint}"
        base = f"{base}:{self.version}" if self.version else base
        return f"{base}/{self.sid}" if self.sid else base


def load_or_create_secret(path):
    """Return a persistent random secret so sessions never use a guessable key."""
    try:
        with open(path) as fh:
            key = fh.read().strip()
        if key:
            return key
    except FileNotFoundError:
        pass
    # Written to a temporary file first, then linked into place: the key file never exists
    # half written, and when several server processes start at once only one link succeeds,
    # so they all sign sessions with the same secret.
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(secrets.token_hex(32))
        os.chmod(tmp, 0o600)
        try:
            os.link(tmp, path)
        except FileExistsError:
            with open(path) as fh:
                existing = fh.read().strip()
            if existing:
                return existing
            os.replace(tmp, path)  # an empty key file (a full disk once): replace it
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    with open(path) as fh:
        return fh.read().strip()


MB = 1024 * 1024


def mb_setting(name, default, legacy=None):
    """Read a size in megabytes from the environment and return bytes.
    Fails fast with a clear message instead of running with a wrong limit."""
    raw = os.getenv(name)
    if (raw is None or not raw.strip()) and legacy and os.getenv(legacy, "").strip():
        name, raw = legacy, os.getenv(legacy)  # report errors against the key the user wrote
    raw = (raw or "").strip() or str(default)
    try:
        value = float(raw)
    except ValueError:
        raise SystemExit(f"config.env: {name} must be a number of megabytes (got '{raw}').")
    if not value > 0 or value != value or value == float("inf"):
        raise SystemExit(f"config.env: {name} must be greater than 0 (got '{raw}').")
    # Round up: int(1.2 * MB) is one byte short of 1.2 MB and would be shown as "1.1 MB".
    return math.ceil(value * MB)


def proxy_count():
    raw = (os.getenv("PROXY_COUNT") or "").strip() or "0"
    if not raw.isdigit() or int(raw) > 10:
        raise SystemExit(f"config.env: PROXY_COUNT must be a number from 0 to 10 (got '{raw}').")
    return int(raw)


def smtp_port():
    raw = (os.getenv("SMTP_PORT") or "").strip() or "587"
    if not raw.isdigit() or not 0 < int(raw) < 65536:
        raise SystemExit(f"config.env: SMTP_PORT must be a port number, 465 or 587 for most "
                         f"providers (got '{raw}').")
    return int(raw)


def hcaptcha_settings():
    """(site key, secret) from config.env: both empty turns the captcha off, one alone is a
    mistake that would either show a widget nobody can pass or check nothing."""
    sitekey = (os.getenv("HCAPTCHA_SITEKEY") or "").strip()
    secret = (os.getenv("HCAPTCHA_SECRET") or "").strip()
    if bool(sitekey) != bool(secret):
        raise SystemExit("config.env: set both HCAPTCHA_SITEKEY and HCAPTCHA_SECRET, or "
                         "leave both empty to turn the captcha off.")
    return sitekey, secret


BILLING_KEYS = ("STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "STRIPE_PRICE_PRO",
                "STRIPE_PRICE_PLUS")


def billing_settings():
    """The Stripe settings from config.env: all four set turns online payment on, all empty
    leaves it off ("coming soon"); a partial setup would take money without knowing which plan
    it pays for, or never hear of it, so it stops the app."""
    values = {k: (os.getenv(k) or "").strip() for k in BILLING_KEYS}
    if any(values.values()) and not all(values.values()):
        missing = ", ".join(k for k, v in values.items() if not v)
        raise SystemExit(f"config.env: online payment needs all of {', '.join(BILLING_KEYS)} "
                         f"(missing: {missing}), or none of them to keep it off.")
    return values


GOOGLE_KEYS = ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET")


def google_settings():
    """The Google OAuth client from config.env (Calendar Integration): both set turns it on,
    both empty leaves it off; one alone could never finish a connection, so it stops the app."""
    values = {k: (os.getenv(k) or "").strip() for k in GOOGLE_KEYS}
    if any(values.values()) and not all(values.values()):
        raise SystemExit("config.env: set both GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET, or "
                         "leave both empty to turn Calendar Integration off.")
    return values


def admin_emails(raw):
    return frozenset(e.strip().lower() for e in raw.replace(";", ",").split(",") if e.strip())


def port_setting():
    """APP_PORT from config.env; empty means the default, anything else must be a real port."""
    raw = (os.getenv("APP_PORT") or "").strip() or "5050"
    try:
        port = int(raw)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise SystemExit(f"config.env: APP_PORT must be a number between 1 and 65535 (got '{raw}').")
    return port


class DbIntConverter(IntegerConverter):
    """<int:...> URL parts larger than SQLite can store are a plain 404, not a 500."""
    def __init__(self, url_map, *args, **kwargs):
        kwargs.setdefault("max", 2 ** 63 - 1)
        super().__init__(url_map, *args, **kwargs)


def cross_site_request():
    """A request made by another site: Sec-Fetch-Site says so (a sibling subdomain included),
    or else the Origin header names another site. Browsers without either header count as
    this site (a stale page of ours)."""
    fetch_site = request.headers.get("Sec-Fetch-Site")
    if fetch_site:
        return fetch_site not in ("same-origin", "none")
    origin = request.headers.get("Origin")
    if not origin:
        return False
    ours = {request.host_url.rstrip("/")}
    base = current_app.config.get("APP_BASE_URL") or ""
    if base:
        parts = urlsplit(base)
        ours.add(f"{parts.scheme}://{parts.netloc}")
    return origin.rstrip("/") not in ours


def form_id(name):
    """A row id from the form: None for anything SQLite cannot store (a 25 digit value would
    raise OverflowError, a 500), like DbIntConverter for URLs."""
    value = request.form.get(name, type=int)
    return value if value is not None and 0 < value < 2 ** 63 else None


def safe_next(value):
    """Only same site paths are allowed after sign in. Browsers and URL parsers drop tabs and
    newlines, so "/<tab>/evil.com" would become "//evil.com": refuse any control character."""
    if (value.startswith("/") and not value.startswith("//") and "\\" not in value
            and value.isprintable()):
        return value
    return None


def create_app(overrides=None):
    app = Flask(__name__)
    hcaptcha_sitekey, hcaptcha_secret = hcaptcha_settings()
    billing = billing_settings()
    app.config.update(
        SECRET_KEY=os.getenv("SECRET_KEY", "").strip(),
        APP_PORT=port_setting(),
        APP_BASE_URL=os.getenv("APP_BASE_URL", ""),
        GMAIL_USER=os.getenv("GMAIL_USER", ""),
        # The SMTP server behind GMAIL_USER and GMAIL_APP_PASSWORD (Gmail unless changed).
        SMTP_HOST=os.getenv("SMTP_HOST", "").strip() or "smtp.gmail.com",
        SMTP_PORT=smtp_port(),
        # Accounts that may open /admin. Only config.env can grant it, never the app itself.
        ADMIN_EMAILS=admin_emails(os.getenv("ADMIN_EMAILS", "")),
        # Reverse proxies in front of the app (0 when it is reached directly). The sign in
        # limits per IP address need the visitor's address, not the proxy's.
        PROXY_COUNT=proxy_count(),
        # hCaptcha on Sign up and Forgot password, so bots are refused before any email.
        HCAPTCHA_SITEKEY=hcaptcha_sitekey,
        HCAPTCHA_SECRET=hcaptcha_secret,
        # Stripe: yearly plans paid on Stripe's hosted checkout (off while empty).
        **billing,
        # Google OAuth client: Settings > Calendar Integration (off while empty).
        **google_settings(),
        GMAIL_APP_PASSWORD=os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", ""),
        DATABASE_PATH=_abs(os.getenv("DATABASE_PATH", "data/nomad.db")),
        # The log file (see mailer.setup_logging); None until the database folder is known.
        LOG_FILE=_abs(os.getenv("LOG_FILE")) if os.getenv("LOG_FILE") else
        ("" if os.getenv("LOG_FILE") is not None else None),
        UPLOAD_DIR=_abs(os.getenv("UPLOAD_DIR", "uploads")),
        # MAX_UPLOAD_MB is the pre 0.0.4 name of MAX_RECEIPT_MB.
        MAX_RECEIPT_BYTES=mb_setting("MAX_RECEIPT_MB", 10, legacy="MAX_UPLOAD_MB"),
        USER_QUOTA_BYTES=mb_setting("USER_QUOTA_MB", 500),
        # Cookies are shared by every app on localhost regardless of port, so use unique names.
        # Static files are cached for a week; CSS and JS URLs carry ?v=<version> so releases
        # are picked up at once. Receipts override this with no-store.
        SEND_FILE_MAX_AGE_DEFAULT=timedelta(days=7),
        SESSION_COOKIE_NAME="nomadlife_session",
        REMEMBER_COOKIE_NAME="nomadlife_remember",
        SESSION_COOKIE_SAMESITE="Lax",
        REMEMBER_COOKIE_SAMESITE="Lax",
        # "Remember me" lasts a month instead of Flask-Login's year, so a copied cookie does
        # not stay useful for long; "Sign out everywhere" on the Settings page ends it at once.
        REMEMBER_COOKIE_DURATION=timedelta(days=30),
        # The admin page needs two-factor sign in (tests of other features turn this off).
        ADMIN_REQUIRE_2FA=True,
        # "Forgot password" sends its email after answering, so how long Gmail takes does not
        # tell whether the address has an account (tests send at once, to read the outbox).
        EMAIL_IN_BACKGROUND=True,
        # Refuse passwords found in data breaches (Have I Been Pwned). Set PWNED_CHECK=0 in
        # config.env on a server that cannot reach api.pwnedpasswords.com.
        PWNED_CHECK=os.getenv("PWNED_CHECK", "1").strip().lower() not in ("0", "false", "no", "off"),
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
        # Form tokens stay valid as long as the session, instead of expiring after an hour
        # (which made "Sign out" on a page left open fail while the user stayed signed in).
        WTF_CSRF_TIME_LIMIT=None,
    )
    if overrides:
        app.config.update(overrides)
    if app.config["LOG_FILE"] is None:  # next to the database, also for a test's own folder
        app.config["LOG_FILE"] = os.path.join(
            os.path.dirname(app.config["DATABASE_PATH"]), "nomadlife.log")
    mailer.setup_logging(app)
    # Reject oversized request bodies before reading them. The extra megabyte leaves room for
    # the other form fields; the exact per receipt limit of the user's plan is checked in
    # save_upload.
    app.config["MAX_CONTENT_LENGTH"] = max(p["receipt_bytes"]
                                           for p in plan_catalog(app.config)) + MB

    db.init_db(app.config["DATABASE_PATH"])
    os.makedirs(app.config["UPLOAD_DIR"], exist_ok=True)
    app.teardown_appcontext(db.close_db)
    with app.app_context():
        purge_unverified()

    if not app.config["SECRET_KEY"]:
        app.config["SECRET_KEY"] = load_or_create_secret(
            os.path.join(os.path.dirname(app.config["DATABASE_PATH"]), ".secret_key"))
    if not app.config["APP_BASE_URL"]:
        # Never build reset links from the request Host header.
        app.config["APP_BASE_URL"] = f"http://localhost:{app.config['APP_PORT']}"
    if app.config["APP_BASE_URL"].lower().startswith("https://"):
        # Served over HTTPS: never send the sign in cookies over plain HTTP.
        app.config["SESSION_COOKIE_SECURE"] = app.config["REMEMBER_COOKIE_SECURE"] = True
    app.url_map.converters["int"] = DbIntConverter
    if app.config["PROXY_COUNT"]:
        n = app.config["PROXY_COUNT"]
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=n, x_proto=n, x_host=n)

    login_manager = LoginManager(app)

    @user_loaded_from_cookie.connect_via(app)
    def remembered(_app, user):
        session["nl_remember"] = True  # signed in again from the "Remember me" cookie
    login_manager.login_view = "login"
    login_manager.login_message = "Please sign in to see this page."  # "Sign in" everywhere
    login_manager.login_message_category = "info"
    # An auth page showing an error puts no autofocus on a field: screen readers would read
    # the field and never the error (role="alert"), such as "Invalid email or password."
    app.add_template_global(lambda: bool(get_flashed_messages(category_filter=["error"])),
                            "error_shown")

    @login_manager.unauthorized_handler
    def unauthorized():
        flash(login_manager.login_message, login_manager.login_message_category)
        # The redirect after sign in is a GET, so a form post (Delete, Save, Sign out) must not
        # become `next`: it would end on a "405 Method Not Allowed" page.
        if request.method in ("GET", "HEAD"):
            return redirect(login_url("login", next_url=request.url))
        return redirect(url_for("login"))

    stamp_skipped = {}  # sid: when its last seen stamp was skipped (database busy)

    @login_manager.user_loader
    def load_user(session_id):
        session_id, _, sid = session_id.partition("/")
        uid, _, rest = session_id.partition(":")
        fingerprint, _, version = rest.partition(":")
        row = db.query("SELECT * FROM users WHERE id = ? AND verified_at IS NOT NULL", (uid,),
                       one=True)
        if row is None or password_fingerprint(row["password_hash"]) != fingerprint:
            return None
        if str(row["session_version"]) != (version or "0"):  # signed out by an admin
            return None
        if row["disabled"]:  # disabling an account ends its open sessions too
            return None
        if not sid:
            # Every sign in since 1.2.10 carries the id of its user_sessions row. A cookie
            # without one is refused: it would never be checked against that table, so sign
            # out and "Sign out everywhere else" could not end it, and anyone who held the
            # signing key and a copy of the users table could forge one for any account.
            return None
        # Signed out (here or with "Sign out everywhere else") or unused for too long.
        seen = db.query("SELECT last_seen_at < datetime('now', '-1 hour') AS stale "
                        "FROM user_sessions WHERE id = ? AND user_id = ? AND "
                        "last_seen_at >= datetime('now', ?)",
                        (sid, row["id"], f"-{SESSION_IDLE_DAYS} days"), one=True)
        if not seen:
            return None
        # At most once an hour, and never a reason to fail the page: an UPDATE takes the
        # database write lock even when it changes nothing, so a page view would otherwise
        # wait for (and fail behind) any other request that is writing.
        # A stamp skipped because the database was busy waits a minute before the next try,
        # so the following pages do not each wait for the lock again.
        if seen["stale"] and time.monotonic() - stamp_skipped.get(sid, -60.0) >= 60:
            if db.try_execute("UPDATE user_sessions SET last_seen_at = CURRENT_TIMESTAMP "
                              "WHERE id = ?", (sid,)) is None:
                if len(stamp_skipped) > 10000:
                    stamp_skipped.clear()
                stamp_skipped[sid] = time.monotonic()
            else:
                stamp_skipped.pop(sid, None)
        return User(row, sid)

    # Unconfirmed accounts are removed once their time is up. The auth pages purge on every
    # request, so a late link or sign in never sees them; this hook cleans up in between.
    last_purge = [0.0]

    @app.before_request
    def request_size_limit():
        # MAX_CONTENT_LENGTH fits the largest plan; each request gets its sender's own cap, so
        # a Free user's oversized upload is still refused before the server reads it.
        if request.endpoint == "static":  # no body, and no need to load the user
            return
        request.max_content_length = receipt_limit() + MB

    # Registered after the size hook on purpose: the CSRF check reads the form, and before
    # request hooks run in order, so the per plan cap must already be in place by then.
    CSRFProtect(app)

    @app.before_request
    def purge_now_and_then():
        if time.monotonic() - last_purge[0] >= PURGE_EVERY_SECONDS:
            last_purge[0] = time.monotonic()
            # Housekeeping only: when another request holds the write lock it waits for the
            # next round instead of failing the page that happened to trigger it.
            if purge_unverified(best_effort=True) is None:
                return
            db.try_execute("DELETE FROM audit_log WHERE created_at < datetime('now', ?)",
                           (f"-{AUDIT_DAYS} days",))
            db.try_execute("DELETE FROM user_sessions WHERE last_seen_at < datetime('now', ?)",
                           (f"-{SESSION_IDLE_DAYS} days",))
            # Numbered email changes are only read by their undo links (a day of margin).
            db.try_execute("DELETE FROM email_changes WHERE created_at < datetime('now', ?)",
                           (f"-{EMAIL_REVERT_MAX_AGE // 86400 + 1} days",))
            db.try_execute("DELETE FROM billing_events WHERE received_at < datetime('now', ?)",
                           (f"-{AUDIT_DAYS} days",))
            db.try_execute("DELETE FROM passkey_challenges WHERE created_at < datetime('now', ?)",
                           (f"-{PASSKEY_CEREMONY_SECONDS} seconds",))

    @app.after_request
    def security_headers(resp):
        # No page may be framed (clickjacking), sniffed into another type, or leak its path to
        # other sites. Signed in pages hold private data: never keep them in a cache.
        resp.headers.setdefault("X-Frame-Options", "DENY")
        # Pages may only run the app's own script files: even if some text ever escaped the
        # template escaping, an injected <script> or onerror= would not run. Receipts (PDFs
        # and images) only get frame-ancestors, as a full policy breaks Chrome's PDF viewer.
        if resp.mimetype == "text/html":
            policy = (CAPTCHA_CSP if g.get("captcha")
                      else BILLING_CSP if g.get("billing_forms")
                      else CALENDAR_CSP if g.get("calendar_forms") else CSP)
        else:
            policy = "frame-ancestors 'none'"
        resp.headers.setdefault("Content-Security-Policy", policy)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("Permissions-Policy", PERMISSIONS_POLICY)
        if resp.status_code == 429 and g.get("retry_after"):
            resp.headers.setdefault("Retry-After", str(g.retry_after))
        if request.endpoint != "static" and current_user.is_authenticated:
            resp.headers["Cache-Control"] = "private, no-store"
        return resp

    # CSS and JS are cached for a week, so their URLs change whenever their content does,
    # also between releases.
    digest = hashlib.sha256()
    for name in ("css/style.css", "js/theme.js", "js/theme-init.js", "js/docs.js",
                 "js/captcha.js", "js/passkeys.js", "js/billing.js"):
        with open(os.path.join(app.static_folder, name), "rb") as fh:
            digest.update(fh.read())
    asset_version = digest.hexdigest()[:10]

    @app.context_processor
    def inject_globals():
        return {"app_version": APP_VERSION, "contact_email": CONTACT_EMAIL, "support_email": SUPPORT_EMAIL, "asset_version": asset_version, "countries": COUNTRIES, "country_data": COUNTRY_DATA,
                "document_kinds": DOCUMENT_KINDS,
                "billing_on": billing_on(), "company": COMPANY,
                "max_receipt_bytes": receipt_limit(),
                "max_receipt_label": format_size(receipt_limit(), "down"),
                "current_plan": current_plan() if current_user.is_authenticated else None,
                "next_plan_name": (next_plan(current_user.plan) or {}).get("name")
                if current_user.is_authenticated else None,
                "storage": storage_summary(current_user.id)
                if current_user.is_authenticated else None,
                "site": site_meta(),
                "support_unread": support_unread(current_user.id)
                if current_user.is_authenticated else 0,
                # Delegates: the header's Shared with you item, and the account being viewed.
                "shared_menu": shared_counts(current_user)
                if current_user.is_authenticated else None,
                "share": viewing_share()}

    app.add_template_filter(parse_date, "todate")
    app.add_template_filter(day_date, "daydate")
    app.add_template_filter(format_size, "filesize")
    app.add_template_filter(used_size, "usedsize")
    app.add_template_filter(local_date, "localdate")
    app.add_template_filter(local_datetime, "localdatetime")
    app.add_template_filter(utc_datetime, "utcdatetime")
    app.add_template_filter(utc_date, "utcdate")
    app.add_template_filter(ticket_ref, "ticket_ref")
    app.add_template_global(chat_rows, "chat_rows")
    app.add_template_global(favorite_countries, "favorite_countries")
    app.add_template_global(CALENDAR_COLOR_NAMES, "calendar_colors")
    app.add_template_global(ip_lookup_url, "ip_lookup_url")
    # Links that point to the shared pages while a delegate views an account (g.share).
    for helper in (year_url, movement_url, base_url, document_url, package_url, own_years):
        app.add_template_global(helper)
    app.add_template_filter(country_flag, "flag")
    app.add_template_filter(lambda m: place_label(m["city"], m["country"]), "place")

    @app.errorhandler(413)
    def too_large(_e):
        if cross_site_request():
            # Another site posted a body this big: answer without touching the session, as
            # csrf_error does (a message would send a new session cookie that replaces this
            # one, so any site could sign people out), and never to its Referer.
            return redirect(url_for("index"))
        # Also raised for oversized text fields, so do not claim a file was sent.
        flash(f"This form was too large to save. Receipts can be at most "
              f"{format_size(receipt_limit(), 'down')} each.", "error")
        return redirect(request.referrer or url_for("index"))

    @app.errorhandler(CSRFError)
    def csrf_error(_e):
        if cross_site_request():
            # Another site posted here (its form carries no token): answer without touching
            # the session. A message or a sign out would send a new session cookie, which
            # the browser keeps in place of this one: any site could sign people out.
            return redirect(url_for("index"))
        if request.endpoint == "logout":
            # Never leave someone signed in because the page they signed out from was stale.
            sign_out()
            flash("You have been signed out.", "info")
            return redirect(url_for("login"))
        flash("Your session expired. Please try again.", "error")
        return redirect(request.referrer or url_for("index"))

    @app.errorhandler(404)
    def not_found(_e):
        # Standalone page, so a web server in front of the app can serve the same file.
        resp = send_from_directory(app.static_folder, "404.html", max_age=0)
        resp.status_code = 404
        return resp

    register_routes(app)

    @app.cli.command("zip-receipts")
    @click.option("--no-shrink", is_flag=True, help="Only zip; keep big photos as they are.")
    def zip_receipts(no_shrink):
        """Store receipts uploaded before 1.2.12 as ZIP files (and shrink big photos)."""
        rows = db.query("SELECT * FROM documents WHERE stored_name NOT LIKE '%.zip' ORDER BY id")
        done = missing = failed = skipped = 0
        before = after = 0
        for doc in rows:
            folder = os.path.join(app.config["UPLOAD_DIR"], str(doc["user_id"]))
            old_path = os.path.join(folder, doc["stored_name"])
            if not os.path.isfile(old_path):
                missing += 1
                continue
            try:
                with open(old_path, "rb") as fh:
                    data = fh.read()
                ext, name = doc_format(doc), doc["original_name"]
                shrunk = None if no_shrink else shrink_photo(data, ext)
                if shrunk is not None:
                    data, ext, name = shrunk, "jpg", display_name(stem(name) + ".jpg")
                stored = f"{uuid.uuid4().hex}.zip"
                new_path = os.path.join(folder, stored)
                size = write_receipt_zip(new_path, zip_member_name(name, ext), data)
            except (OSError, ValueError) as exc:
                failed += 1
                click.echo(f"Could not convert document {doc['id']}: {exc}", err=True)
                continue
            try:
                # The row points to the ZIP before the old file goes, so an interruption
                # never leaves a document without its file. The row must still be as read:
                # a rename or delete while the app runs wins, and this one is tried again
                # on the next run.
                with db.transaction() as conn:
                    changed = conn.execute(
                        "UPDATE documents SET stored_name = ?, size = ?, format = ?, "
                        "file_size = ?, original_name = ?, mime = ? WHERE id = ? AND "
                        "stored_name = ? AND original_name = ?",
                        (stored, size, ext, len(data), name, MIME_TYPES[ext], doc["id"],
                         doc["stored_name"], doc["original_name"])).rowcount
            except BaseException:
                os.remove(new_path)
                raise
            if not changed:
                os.remove(new_path)
                skipped += 1
                continue
            try:
                os.remove(old_path)
            except FileNotFoundError:
                pass
            done += 1
            before += doc["size"]
            after += size
        click.echo(f"Converted {done} receipt{'' if done == 1 else 's'} to ZIP: "
                   f"{format_size(before, 'up')} before, {format_size(after, 'up')} after."
                   + (f" {missing} file{'' if missing == 1 else 's'} missing on disk." if missing
                      else "") + (f" {failed} failed." if failed else "")
                   + (f" {skipped} changed meanwhile, run the command again." if skipped
                      else ""))

    @app.cli.command("test-email")
    @click.argument("to", required=False)
    def test_email(to):
        """Send a test email step by step (DNS, connect, login, send), saying which step
        fails and why. TO defaults to the mailbox that sends (GMAIL_USER)."""
        to = (to or app.config["GMAIL_USER"] or "").strip()
        if not to:
            raise click.ClickException("Give an address: flask --app app test-email you@example.com")
        if not mailer.diagnose(app.config, to, say=click.echo):
            click.echo(f"Details are also in the log file: {app.config['LOG_FILE'] or '(off)'}")
            raise SystemExit(1)

    @app.cli.command("reset-2fa")
    @click.argument("email")
    def reset_2fa(email):
        """Remove two-factor sign in from an account whose phone was lost."""
        email = email.strip().lower()
        # Emails build their links with url_for, which needs a request.
        with app.test_request_context(environ_base={"REMOTE_ADDR": "command line"}):
            row = db.query("SELECT id, totp_secret FROM users WHERE email = ?", (email,),
                           one=True)
            if row is None:
                raise click.ClickException(f"No account for {email}.")
            if not has_two_factor(row):
                raise click.ClickException(f"Two-factor sign in is not on for {email}.")
            # Both methods: the authenticator app and every passkey.
            with db.transaction() as conn:
                conn.execute("UPDATE users SET totp_secret = NULL, totp_step = 0 WHERE id = ?",
                             (row["id"],))
                conn.execute("DELETE FROM passkeys WHERE user_id = ?", (row["id"],))
            audit("2fa_reset", row["id"], email, "", "command line")
            security_alert(email, "Two-factor sign in was removed from your Nomad Life account "
                           "by the person who runs the server.",
                           advice=("This is usually because you lost the phone with your "
                                   "authenticator app or your passkey: sign in with your password "
                                   "and set up two-factor sign in again on the Settings page. If "
                                   "you did "
                                   "not ask for this, reset your password now with the link "
                                   "below and contact the person who runs the server."))
        click.echo(f"Two-factor sign in removed from {email}. They can sign in with the "
                   "password alone and turn it on again on the Settings page.")

    @app.cli.command("forget-test-billing")
    @click.option("--dry-run", is_flag=True, help="Only show the report, change nothing.")
    def forget_test_billing(dry_run):
        """After switching to live Stripe keys: forget the subscriptions and customers made in
        test mode, which the live webhook never updates (a test purchase would keep its plan,
        block a real checkout and the account's deletion). Asks Stripe about each one with the
        live key: only what Stripe answers "No such ..." for is forgotten."""
        if not billing_on() or "_live_" not in app.config["STRIPE_SECRET_KEY"]:
            raise click.ClickException("Put the live Stripe keys in config.env first: this "
                                       "asks the live account which ids it does not know.")
        with app.test_request_context(environ_base={"REMOTE_ADDR": "command line"}):
            def unknown(kind, object_id):
                if stripe_api("GET", f"{kind}s/{object_id}") is not None:
                    return False
                if f"no such {kind}" in g.get("stripe_error", "").lower():
                    return True
                raise click.ClickException(f"Stripe did not answer about {object_id}; nothing "
                                           "was changed. Try again later.")
            subs = [r for r in db.query("SELECT * FROM subscriptions ORDER BY id")
                    if unknown("subscription", r["subscription_id"])]
            customers = [r for r in db.query("SELECT id, email, stripe_customer_id FROM users "
                                             "WHERE stripe_customer_id IS NOT NULL ORDER BY id")
                         if unknown("customer", r["stripe_customer_id"])]
            if not subs and not customers:
                click.echo("Nothing from test mode: every stored subscription and customer "
                           "exists in the live account.")
                return
            for r in subs:
                click.echo(f"Subscription {r['subscription_id']} ({r['plan']}, {r['status']}), "
                           f"account {r['user_id'] or 'deleted'}")
            for r in customers:
                click.echo(f"Customer {r['stripe_customer_id']} of {r['email']}")
            if dry_run:
                click.echo("Dry run: nothing changed.")
                return
            if not click.confirm(f"Forget these {len(subs)} subscriptions and {len(customers)} "
                                 "customers?"):
                click.echo("Nothing changed.")
                return
            changed = []
            with db.transaction() as conn:
                for r in subs:
                    conn.execute("DELETE FROM subscriptions WHERE id = ? AND subscription_id = ?",
                                 (r["id"], r["subscription_id"]))
                for r in customers:
                    conn.execute("UPDATE users SET stripe_customer_id = NULL WHERE id = ? AND "
                                 "stripe_customer_id = ?", (r["id"], r["stripe_customer_id"]))
                # Accounts whose plan a test subscription paid for: what is left pays, or Free
                # (a plan an admin gave, which no test subscription paid for, stays).
                for uid in {r["user_id"] for r in subs if r["user_id"]}:
                    user = conn.execute("SELECT email, plan FROM users WHERE id = ?",
                                        (uid,)).fetchone()
                    test_paid = {r["plan"] for r in subs
                                 if r["user_id"] == uid and r["status"] in PAID_STATUSES}
                    after = paid_plan(conn, uid)
                    if user and user["plan"] in test_paid and after != user["plan"]:
                        conn.execute("UPDATE users SET plan = ? WHERE id = ?", (after, uid))
                        audit("plan_downgraded", uid, user["email"],
                              f"{plan_named(user['plan'])['name']} to {plan_named(after)['name']}"
                              " (test mode purchase forgotten)", "command line", conn=conn)
                        changed.append(user["email"])
        click.echo(f"Forgot {len(subs)} subscriptions and {len(customers)} customers."
                   + (f" Back on a lower plan: {', '.join(changed)}." if changed else ""))

    @app.cli.command("check-fake-users")
    @click.option("--min-age-hours", type=click.IntRange(0, None), default=FAKE_MIN_AGE_HOURS,
                  show_default=True, help="Only accounts that joined at least this long ago.")
    @click.option("--dry-run", is_flag=True, help="Only show the report, delete nothing.")
    def check_fake_users(min_age_hours, dry_run):
        """Report accounts that look fake and offer to delete them.

        Listed: confirmed, never signed in, no years, receipts or tickets, not an admin, not
        disabled, no plan or quota set by an admin, joined at least --min-age-hours ago. Bots sign people's work addresses up, and until 1.4.0 the
        company mail scanners that open every link confirmed those accounts."""
        admins = app.config["ADMIN_EMAILS"]
        rows = fake_user_candidates(min_age_hours, admins)
        if not rows:
            click.echo("No accounts look fake: every confirmed account has signed in or holds "
                       "data.")
            return
        head = ("#", "Email", "Joined (UTC)", "Confirmed after", "Confirm IP", "Sign up IP")
        table = [head] + [
            (str(i), r["email"], r["created_at"][:16],
             short_duration(r["confirm_seconds"]) + (", likely scanner" if r["scanner"] else ""),
             r["confirm_ip"] or "not recorded", r["signup_ip"] or "not recorded")
            for i, r in enumerate(rows, 1)]
        widths = [max(len(line[c]) for line in table) for c in range(len(head))]
        for line in table:
            click.echo("  ".join(cell.ljust(w) for cell, w in zip(line, widths)).rstrip())
        scanners = sum(r["scanner"] for r in rows)
        click.echo(f"\n{len(rows)} account{'' if len(rows) == 1 else 's'} confirmed but never "
                   f"signed in, with no data, joined over {min_age_hours} hours ago. "
                   f"{scanners} {'was' if scanners == 1 else 'were'} confirmed within "
                   f"{SCANNER_SECONDS // 60} minutes of signing up. That is typical of a mail "
                   "scanner opening the link, not proof: check the Confirm IP (a cloud network "
                   "such as Microsoft or Amazon, not a home or office line).")
        if dry_run:
            click.echo("Dry run: nothing deleted.")
            return
        click.echo("Take a backup first: .venv/bin/python scripts/backup.py --dest DIR --keep 14")
        chosen = None
        while chosen is None:
            chosen = parse_selection(click.prompt(
                f"Delete all {len(rows)} (a), some (numbers like 1,3,5-7), or none (n)?",
                default="n", show_default=False), len(rows))
            if chosen is None:
                click.echo(f"Please answer a, n, or numbers from 1 to {len(rows)}.")
        if not chosen:
            click.echo("Nothing deleted.")
            return
        picked = [rows[i - 1] for i in chosen]
        if click.prompt(f"Type DELETE to delete {len(picked)} account"
                        f"{'' if len(picked) == 1 else 's'}", default="",
                        show_default=False) != "DELETE":
            click.echo("Nothing deleted.")
            return
        deleted, kept = [], []
        for r in picked:
            # The same conditions again in the DELETE itself: an account that signed in or
            # added data since the report stays (and an admin is never touched).
            fake_sql, fake_params = fake_user_sql(admins, min_age_hours)
            gone = r["email"] not in admins and db.execute_rowcount(
                f"DELETE FROM users WHERE id = ? AND id IN (SELECT u.id FROM users u WHERE "
                f"{fake_sql}) AND email = ?", (r["id"], *fake_params, r["email"]))
            if not gone:
                kept.append(r["email"])
                continue
            deleted.append(r["email"])
            audit("admin_delete_fake", r["id"], r["email"],
                  fake_reason(r["created_at"], r["confirmed_at"], min_age_hours),
                  "check-fake-users")
            try:  # an account without receipts has at most an empty folder
                os.rmdir(os.path.join(app.config["UPLOAD_DIR"], str(r["id"])))
            except OSError:
                pass
        if deleted:  # one row for the whole run too, as for "Delete these N accounts"
            audit("admin_fake_cleanup", None, "", plural(len(deleted), "account"),
                  "check-fake-users")
        click.echo(f"Deleted {len(deleted)} account{'' if len(deleted) == 1 else 's'}"
                   + (": " + ", ".join(deleted) if deleted else "") + ".")
        if kept:
            click.echo("Kept, because they signed in, added data or were changed by an admin "
                       "meanwhile: "
                       + ", ".join(kept) + ".")

    return app


# ---------- helpers ----------

FAKE_MIN_AGE_HOURS = 24  # check-fake-users leaves newer accounts alone: they may sign in yet
SCANNER_SECONDS = 120  # confirmed this soon after sign up: likely a mail scanner opening the link

# An account check-fake-users may list and delete: confirmed, never signed in, holding nothing
# (no years, so no stays or receipts, and no tickets), and never touched by an admin: a disabled
# account blocks its address from signing up again, and a plan or quota set by hand means a
# real customer. Used again in the DELETE itself, so an account that signs in, adds data or is
# changed by an admin between the report and the answer is kept.
FAKE_USER_WHERE = (
    "u.verified_at IS NOT NULL AND u.last_login_at IS NULL AND u.disabled = 0 "
    "AND u.plan = 'free' AND u.quota_bytes IS NULL "
    "AND NOT EXISTS (SELECT 1 FROM years y WHERE y.user_id = u.id) "
    "AND NOT EXISTS (SELECT 1 FROM documents d WHERE d.user_id = u.id) "
    "AND NOT EXISTS (SELECT 1 FROM tickets t WHERE t.user_id = u.id)")


def quota_mb_text(quota_bytes):
    """A custom quota in MB for the admin form, to two decimals as it was typed (1.25, 1.04,
    500): saving the form unchanged keeps the same quota."""
    if quota_bytes is None:
        return ""
    return f"{quota_bytes / MB:.2f}".rstrip("0").rstrip(".")


def fake_user_sql(admins, min_age_hours=FAKE_MIN_AGE_HOURS, asof=None):
    """(sql, params): the condition on `users u` for an account that looks fake. The one rule
    behind check-fake-users, its DELETE, and the "Likely fake" chip and filter of the admin
    table: FAKE_USER_WHERE, joined at least min_age_hours ago, and not an admin. asof (UTC,
    "YYYY-MM-DD HH:MM:SS") fixes "ago" to a moment, so a list and its deletion agree."""
    sql = f"({FAKE_USER_WHERE} AND u.created_at <= datetime(?, ?)"
    params = [asof or "now", f"-{int(min_age_hours)} hours"]
    if admins:
        sql += f" AND u.email NOT IN ({', '.join('?' * len(admins))})"
        params += sorted(admins)
    return sql + ")", params


def fake_reason(created_at, confirmed_at, min_age_hours=FAKE_MIN_AGE_HOURS):
    """Why an account looks fake, for the chip: how soon after sign up it was confirmed (a
    mail scanner when under SCANNER_SECONDS), then the common part."""
    seconds = confirm_delay(created_at, confirmed_at)
    if seconds is not None and 0 <= seconds < SCANNER_SECONDS:
        first = f"Confirmed {short_duration(seconds)} after sign up, likely by a mail scanner"
    elif seconds is not None and seconds >= 0:
        first = f"Confirmed {short_duration(seconds)} after sign up"
    else:
        first = "Confirmed"
    return f"{first}; never signed in, no data after {plural(int(min_age_hours), 'hour')}."


def confirm_delay(created_at, confirmed_at):
    """Seconds between sign up and email confirmation, or None when unknown."""
    if not created_at or not confirmed_at:
        return None
    try:
        return (datetime.strptime(confirmed_at[:19], "%Y-%m-%d %H:%M:%S")
                - datetime.strptime(created_at[:19], "%Y-%m-%d %H:%M:%S")).total_seconds()
    except ValueError:
        return None


def fake_user_candidates(min_age_hours, admins):
    """Accounts that look fake, oldest first, with the evidence: when and from where the email
    was confirmed (the first account_confirmed event) and the sign up IP. Admins never."""
    fake_sql, fake_params = fake_user_sql(admins, min_age_hours)
    rows = db.query(
        "SELECT u.id, u.email, u.created_at, u.signup_ip, "
        "(SELECT a.created_at FROM audit_log a WHERE a.user_id = u.id "
        " AND a.event = 'account_confirmed' ORDER BY a.id LIMIT 1) AS confirmed_at, "
        "(SELECT a.ip FROM audit_log a WHERE a.user_id = u.id "
        " AND a.event = 'account_confirmed' ORDER BY a.id LIMIT 1) AS confirm_ip "
        f"FROM users u WHERE {fake_sql} "
        "ORDER BY u.created_at, u.id", fake_params)
    out = []
    for r in rows:
        if r["email"] in admins:
            continue
        seconds = confirm_delay(r["created_at"], r["confirmed_at"])
        out.append(dict(r, confirm_seconds=seconds,
                        scanner=seconds is not None and 0 <= seconds < SCANNER_SECONDS))
    return out


def short_duration(seconds):
    """30 s, 4 min, 3 h, 2 d."""
    if seconds is None:
        return "not recorded"
    seconds = max(int(seconds), 0)
    for unit, size in (("d", 86400), ("h", 3600), ("min", 60)):
        if seconds >= size:
            return f"{seconds // size} {unit}"
    return f"{seconds} s"


def parse_selection(answer, count):
    """The accounts chosen at the prompt: "a" for all, "n" or nothing for none, or numbers
    and ranges ("1,3,5-7"). None when the answer cannot be read."""
    answer = answer.strip().lower()
    if answer in ("a", "all"):
        return list(range(1, count + 1))
    if answer in ("", "n", "no", "none"):
        return []
    chosen = set()
    for part in answer.replace(" ", ",").split(","):
        if not part:
            continue
        low, _, high = part.partition("-")
        if not low.isdigit() or (high and not high.isdigit()):
            return None
        low, high = int(low), int(high or low)
        if not 1 <= low <= high <= count:
            return None
        chosen.update(range(low, high + 1))
    return sorted(chosen)


def serializer(salt="password-reset"):
    """Signed tokens for emailed links. Each kind of link has its own salt, so a password
    reset link can never confirm an account and a confirmation link can never reset one."""
    from flask import current_app
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt=salt)


class LinkUsed(Exception):
    """Raised inside db.transaction() to undo it when a one time link lost a race."""


class LimitReached(Exception):
    """Raised inside db.transaction() to undo it when a cap (DELEGATES_MAX) is already met."""


def purge_unverified(best_effort=False):
    """Delete accounts that were not confirmed within VERIFY_MINUTES. An account that holds
    data is never one of them (it can only come from a server running an older version), so it
    is kept rather than deleted with everything in it."""
    # A disabled account is kept too, so a new sign up cannot undo an admin's decision.
    # best_effort returns None instead of failing when the database is busy.
    run = db.try_execute if best_effort else db.execute
    return run("DELETE FROM users WHERE verified_at IS NULL AND disabled = 0 AND "
               "created_at <= datetime('now', ?) "
               "AND NOT EXISTS (SELECT 1 FROM years WHERE years.user_id = users.id)",
               (f"-{VERIFY_MINUTES} minutes",))


def email_allowed(user_id):
    """Claim the right to email this account now. False if an email went out less than
    EMAIL_COOLDOWN_SECONDS ago."""
    with db.transaction() as conn:
        cur = conn.execute("UPDATE users SET email_sent_at = CURRENT_TIMESTAMP WHERE id = ? AND "
                           "(email_sent_at IS NULL OR email_sent_at <= datetime('now', ?))",
                           (user_id, f"-{EMAIL_COOLDOWN_SECONDS} seconds"))
        return cur.rowcount == 1


def ip_lookup_url(ip):
    """The ipinfo.io page of a public address, or None for text that is not an IP or for an
    address with no location (local, private and documentation ranges)."""
    try:
        addr = ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return None
    if not addr.is_global:
        return None
    return IP_LOOKUP_URL + quote(str(addr), safe=":.")


def client_ip():
    return request.remote_addr or "unknown"


def ip_limit_key(ip):
    """The address the per network limits count under: an IPv6 address stands for its /64
    network, which is what one subscriber or server is handed (rotating the rest of the
    address would otherwise give an attacker billions of "networks"); an IPv4 address mapped
    into IPv6 counts as the IPv4 address. Anything else is kept as it is."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if addr.version == 6:
        if addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(addr)


def limit_keys(kind, email=None, device=None):
    keys = [("ip", f"ip:{ip_limit_key(client_ip())}")]
    if device:
        # The account is part of the key, so a password reset can lift every device's lock.
        keys.append(("device", f"device:{email}:{device}"))
    elif email:
        keys.append(("email", f"email:{email}"))
    return [(scope, key) for scope, key in keys if (kind, scope) in LIMITS]


def take_attempt(kind, email=None, device=None):
    """Count this attempt against the limits, or refuse it. Returns (minutes to wait, scope
    that hit its limit, ids of the rows recorded). Checking and recording happen under one
    write lock, so requests sent in parallel cannot all pass the check before any is counted."""
    window = f"-{LIMIT_WINDOW_MINUTES} minutes"
    keys = limit_keys(kind, email, device)
    with db.transaction() as conn:
        conn.execute("DELETE FROM auth_events WHERE created_at <= datetime('now', ?)", (window,))
        wait, hit = 0, None
        for scope, key in keys:
            limit = LIMITS[(kind, scope)]
            rows = conn.execute("SELECT created_at FROM auth_events WHERE kind = ? AND key = ? "
                                "ORDER BY created_at DESC LIMIT ?", (kind, key, limit)).fetchall()
            if len(rows) >= limit:
                # Free again when the oldest of the last N attempts leaves the window.
                oldest = datetime.strptime(rows[-1]["created_at"], "%Y-%m-%d %H:%M:%S")
                free_at = (oldest.replace(tzinfo=timezone.utc)
                           + timedelta(minutes=LIMIT_WINDOW_MINUTES))
                left = (free_at - datetime.now(timezone.utc)).total_seconds()
                minutes = max(math.ceil(left / 60), 1)
                if minutes > wait:
                    wait, hit = minutes, scope
        if wait:
            return wait, hit, []
        ids = [conn.execute("INSERT INTO auth_events (kind, key) VALUES (?, ?)",
                            (kind, key)).lastrowid for _scope, key in keys]
    return 0, None, ids


def clear_code_failures(email, ids=()):
    """A right code: drop this attempt and the account's earlier wrong codes (per network
    counts stay, as for passwords)."""
    if ids:
        db.execute(f"DELETE FROM auth_events WHERE id IN ({','.join('?' * len(ids))})", ids)
    db.execute("DELETE FROM auth_events WHERE kind = 'code' AND key = ?", (f"email:{email}",))


def forgive(ids, email, device=None):
    """A right password: drop this attempt and the account's (or device's) earlier failures."""
    if ids:
        db.execute(f"DELETE FROM auth_events WHERE id IN ({','.join('?' * len(ids))})", ids)
    db.execute("DELETE FROM auth_events WHERE kind = 'fail' AND key IN (?, ?)",
               (f"email:{email}", f"device:{email}:{device}"))


_dummy_hash = []


def hash_password(password):
    with HASH_SLOTS:
        return generate_password_hash(password)


def password_matches(pw_hash, password):
    """Check a password. Without a stored hash (an unknown email), check against a dummy hash
    anyway, so the answer takes as long as for a real account and does not reveal it."""
    if not pw_hash:
        if not _dummy_hash:
            _dummy_hash.append(hash_password(secrets.token_hex(16)))
        pw_hash = _dummy_hash[0]
        with HASH_SLOTS:
            check_password_hash(pw_hash, password)
        return False
    with HASH_SLOTS:
        return check_password_hash(pw_hash, password)


def device_for(email):
    """The device id of this browser, if its device cookie was issued for this email."""
    raw = request.cookies.get(DEVICE_COOKIE)
    if not raw or not email:
        return None
    try:
        data = serializer("device").loads(raw, max_age=DEVICE_MAX_AGE)
    except BadSignature:
        return None
    return data.get("d") if data.get("e") == device_email_tag(email) else None


def device_email_tag(email):
    """What the device cookie keeps of the email: a keyed hash. The cookie is signed but
    readable and stays after Sign out, so on a shared computer the address would tell the
    next person who used it. (Cookies from before 1.12.17 hold the address: they count per
    account until the next sign in.)"""
    key = current_app.secret_key
    key = key.encode() if isinstance(key, str) else key
    return hmac.new(key, b"device:" + email.encode(), "sha256").hexdigest()[:32]


def remember_device(resp, email):
    token = serializer("device").dumps({"e": device_email_tag(email),
                                        "d": device_for(email) or uuid.uuid4().hex})
    resp.set_cookie(DEVICE_COOKIE, token, max_age=DEVICE_MAX_AGE, httponly=True,
                    samesite="Lax", secure=current_app.config.get("SESSION_COOKIE_SECURE", False))
    return resp


# ---------- two-factor sign in ----------

def new_totp_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode()


def totp_code(secret, step):
    digest = hmac.new(base64.b32decode(secret), struct.pack(">Q", step), "sha1").digest()
    offset = digest[-1] & 15
    return f"{(struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF) % 1000000:06d}"


def totp_match(secret, code, last_step=0):
    """The time step the code belongs to, or None. Steps at or before last_step were used
    already, so a code seen once (over a shoulder, in a proxy log) never works again."""
    # Phone keyboards may send full width or other digits; compare plain ASCII only.
    code = "".join(unicodedata.normalize("NFKC", code or "").split())
    if not secret or len(code) != 6 or not code.isascii() or not code.isdigit():
        return None
    now = int(time.time() // TOTP_STEP_SECONDS)
    for step in (now - 1, now, now + 1):
        if step > last_step and hmac.compare_digest(totp_code(secret, step), code):
            return step
    return None


def use_totp_step(user_id, step):
    """Record the step as used. False if another request used it (or a later one) first."""
    with db.transaction() as conn:
        return conn.execute("UPDATE users SET totp_step = ? WHERE id = ? AND totp_step < ?",
                            (step, user_id, step)).rowcount == 1


def totp_setup_secret(user_id, create=True):
    """The authenticator key this browser is setting up, kept in its user_sessions row: the
    session cookie is signed but readable, so a key in it could be read from any copy of the
    cookie and make codes for good. One per browser, so a key someone else saw while signed in
    elsewhere is never the one turned on here; gone at sign out. None for a session without a
    row (from before 1.2.10)."""
    sid = getattr(current_user, "sid", None)
    if not sid:
        return None
    found = db.query("SELECT totp_setup FROM user_sessions WHERE id = ? AND user_id = ?",
                     (sid, user_id), one=True)
    if create and found and found["totp_setup"] is None:
        # Written once, on the first view: every later view only reads, so Settings never
        # waits for the write lock behind another request.
        db.execute("UPDATE user_sessions SET totp_setup = ? WHERE id = ? AND user_id = ? "
                   "AND totp_setup IS NULL", (new_totp_secret(), sid, user_id))
        found = db.query("SELECT totp_setup FROM user_sessions WHERE id = ? AND user_id = ?",
                         (sid, user_id), one=True)
    return found["totp_setup"] if found else None


def totp_uri(secret, email):
    return (f"otpauth://totp/{quote('Nomad Life')}:{quote(email)}?secret={secret}"
            f"&issuer={quote('Nomad Life')}&period={TOTP_STEP_SECONDS}&digits=6")


def totp_qr(secret, email):
    """The setup QR code as a data URI (no inline SVG, so no markup built from user data)."""
    return segno.make(totp_uri(secret, email), error="m").svg_data_uri(
        scale=5, border=4, dark="#000000", light="#ffffff")


# ---------- passkeys (WebAuthn), the other second sign in step ----------

def passkey_site():
    """(rp_id, origin) of the passkeys: from APP_BASE_URL, the address people use, so a
    passkey made on a look-alike site never works here. Without one (a local run), the
    address the browser used."""
    parts = urlsplit(current_app.config.get("APP_BASE_URL") or request.host_url)
    return parts.hostname or "localhost", f"{parts.scheme}://{parts.netloc}"


def user_passkeys(user_id):
    return db.query("SELECT * FROM passkeys WHERE user_id = ? ORDER BY id", (user_id,))


def has_two_factor(row):
    """Two-factor sign in is on while the account has an authenticator app or a passkey."""
    return bool(row["totp_secret"]) or bool(db.query(
        "SELECT 1 FROM passkeys WHERE user_id = ? LIMIT 1", (row["id"],), one=True))


def passkey_descriptors(rows):
    """The browser's description of passkeys (to exclude at registration, allow at sign in)."""
    known = {t.value for t in AuthenticatorTransport}
    out = []
    for r in rows:
        try:
            transports = [AuthenticatorTransport(t) for t in json.loads(r["transports"])
                          if t in known]
        except (ValueError, TypeError):
            transports = []
        out.append(PublicKeyCredentialDescriptor(id=base64url_to_bytes(r["credential_id"]),
                                                 transports=transports or None))
    return out


def new_passkey_challenge(user_id, kind, challenge):
    """Record the challenge of a ceremony (see passkey_challenges); its base64url text. Only
    the newest of an account and kind counts: asking again ends the earlier prompt, so asking
    in a loop cannot pile up rows."""
    text = bytes_to_base64url(challenge)
    with db.transaction() as conn:
        conn.execute("DELETE FROM passkey_challenges WHERE user_id = ? AND kind = ?",
                     (user_id, kind))
        conn.execute("INSERT INTO passkey_challenges (challenge, user_id, kind) VALUES (?, ?, ?)",
                     (text, user_id, kind))
    return text


def use_passkey_challenge(user_id, kind, text):
    """Spend a challenge: True only once, and only while it is recent."""
    if not isinstance(text, str) or not text:
        return False
    return db.execute_rowcount(
        "DELETE FROM passkey_challenges WHERE challenge = ? AND user_id = ? AND kind = ? "
        "AND created_at >= datetime('now', ?)",
        (text, user_id, kind, f"-{PASSKEY_CEREMONY_SECONDS} seconds")) == 1


def credential_from_form():
    """The credential the browser made or signed (JSON in the form's credential field), as a
    dict, or None when it is missing or not JSON."""
    raw = request.form.get("credential", "")
    if not raw or len(raw) > PASSKEY_CREDENTIAL_MAX:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) and isinstance(data.get("id"), str) else None


def default_passkey_name():
    """A name for a new passkey when none is typed: the device and browser it was made on."""
    ua = request.headers.get("User-Agent", "")
    device = next((name for key, name in (("iPhone", "iPhone"), ("iPad", "iPad"),
                                          ("Android", "Android"), ("CrOS", "Chromebook"),
                                          ("Macintosh", "Mac"), ("Windows", "Windows"),
                                          ("Linux", "Linux")) if key in ua), "")
    browser = next((name for key, name in (("Edg/", "Edge"), ("OPR/", "Opera"),
                                           ("Firefox/", "Firefox"), ("FxiOS", "Firefox"),
                                           ("CriOS", "Chrome"), ("Chrome/", "Chrome"),
                                           ("Safari/", "Safari")) if key in ua), "")
    if device and browser:
        return f"{device} ({browser})"
    return device or browser or "Passkey"


# ---------- sessions and passwords ----------

def sign_in_user(row, remember, keep_current=False):
    """Sign this browser in with its own user_sessions row. keep_current reuses the row of the
    current session (the password changed here, so only the other browsers must go)."""
    sid = current_user.sid if keep_current and current_user.is_authenticated else None
    if not sid:
        sid = secrets.token_urlsafe(24)
        db.execute("INSERT INTO user_sessions (id, user_id) VALUES (?, ?)", (sid, row["id"]))
    login_user(User(row, sid), remember=remember)
    # What this browser chose, so a later re-sign in (new password, sign out elsewhere) keeps
    # it; a leftover remember cookie from an ended session must not turn it on.
    session["nl_remember"] = bool(remember)
    return sid


def end_other_sessions(user_id, keep_sid):
    db.execute("DELETE FROM user_sessions WHERE user_id = ? AND id != ?", (user_id, keep_sid or ""))


def stay_signed_in_here(user_id):
    """After a change that ends the other sessions (new password, new session version): keep
    this browser signed in, with the same session row, and forget every other one. False (and
    signed out) when the account was deleted meanwhile."""
    remember = session.get("nl_remember", False)
    row = db.query("SELECT * FROM users WHERE id = ?", (user_id,), one=True)
    if row is None:
        sign_out()
        return False
    end_other_sessions(user_id, sign_in_user(row, remember, keep_current=True))
    return True


def account_gone():
    """The signed in account was deleted while this request ran: sign in again (it fails)."""
    sign_out()
    flash("This account no longer exists.", "error")
    return redirect(url_for("login"))


def sign_out():
    """End this browser's session for good (a copy of its cookies stops working too)."""
    if current_user.is_authenticated and current_user.sid:
        db.execute("DELETE FROM user_sessions WHERE id = ?", (current_user.sid,))
    logout_user()
    # Nothing of this account may stay for the next person on this browser.
    for key in ("totp_setup", "tfa", "nl_remember"):
        session.pop(key, None)


def breach_count(password):
    """How often the password appears in known data breaches, or 0 when it does not, when the
    check is turned off, or when the service cannot be reached (sign up never waits on it)."""
    if not current_app.config.get("PWNED_CHECK") or not password:
        return 0
    digest = hashlib.sha1(password.encode("utf-8")).hexdigest().upper()
    req = urllib.request.Request(PWNED_URL + digest[:5],
                                 headers={"Add-Padding": "true", "User-Agent": "Nomad-Life"})
    try:
        with urllib.request.urlopen(req, timeout=PWNED_TIMEOUT_SECONDS) as resp:
            body = resp.read(4 * MB).decode("ascii", "replace")
    except Exception as exc:  # noqa: BLE001 - offline, slow or changed service: do not block
        current_app.logger.warning("Breached password check skipped: %s", exc)
        return 0
    for line in body.splitlines():
        suffix, _, count = line.strip().partition(":")
        if suffix == digest[5:]:
            try:
                return int(count)
            except ValueError:
                return 0
    return 0


def billing_on():
    """Online payment works: config.env has every Stripe setting (billing_settings)."""
    return all(current_app.config.get(k) for k in BILLING_KEYS)


def captcha_on():
    return bool(current_app.config.get("HCAPTCHA_SITEKEY")
                and current_app.config.get("HCAPTCHA_SECRET"))


def hcaptcha_verify(token):
    """True or False as hCaptcha answers for this token, None when it cannot be reached."""
    cfg = current_app.config
    params = {"secret": cfg["HCAPTCHA_SECRET"], "response": token,
              "sitekey": cfg["HCAPTCHA_SITEKEY"]}
    try:
        params["remoteip"] = str(ipaddress.ip_address(client_ip()))
    except ValueError:
        pass  # "unknown": hCaptcha refuses even a right answer (invalid-remoteip)
    data = urlencode(params).encode()
    req = urllib.request.Request(HCAPTCHA_VERIFY_URL, data=data,
                                 headers={"User-Agent": "Nomad-Life"})
    try:
        with urllib.request.urlopen(req, timeout=HCAPTCHA_TIMEOUT_SECONDS) as resp:
            answer = json.loads(resp.read(64 * 1024).decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        exc.close()
        # hCaptcha answered, so it is not out of reach: a refusal such as 429 (too many checks,
        # which a bot posting made up answers can cause) must not let every form through.
        current_app.logger.warning("hCaptcha check failed with HTTP %s", exc.code)
        return None if exc.code >= 500 else False
    except Exception as exc:  # noqa: BLE001 - offline, slow or changed service
        current_app.logger.warning("hCaptcha check skipped: %s", exc)
        return None
    if answer.get("success") is True:
        return True
    codes = answer.get("error-codes") or []
    if HCAPTCHA_CONFIG_ERRORS.intersection(codes):
        current_app.logger.error("hCaptcha refuses every form: check HCAPTCHA_SITEKEY and "
                                 "HCAPTCHA_SECRET in config.env (%s)", ", ".join(codes))
    else:
        current_app.logger.warning("hCaptcha refused a form: %s", ", ".join(codes) or "no reason")
    return False


def captcha_passed():
    """Whether the form's hCaptcha answer is good, or the captcha is off. A form without an
    answer (a bot posting directly) fails without asking hCaptcha; a service that cannot be
    reached lets the form through, as the breach check does, since nobody can cause that."""
    if not captcha_on():
        return True
    token = request.form.get("h-captcha-response", "").strip()
    if not token or len(token) > 8192:
        return False
    wait, _scope, _ids = take_attempt("captcha")
    if wait:  # refused here, without asking hCaptcha
        current_app.logger.warning("Too many captcha answers from %s: refused for %s more "
                                   "minutes", client_ip(), wait)
        return False
    return hcaptcha_verify(token) is not False


def dotted_gmail(email):
    """A Gmail address with more dots than people use (the part after a + does not count)."""
    local, _, domain = email.rpartition("@")
    return domain in GMAIL_DOMAINS and local.split("+", 1)[0].count(".") > GMAIL_MAX_DOTS


def honeypot_filled():
    """Only bots fill in the off screen field."""
    return bool(request.form.get(HONEYPOT_FIELD, "").strip())


def captcha_page(template, status=200):
    """Render Sign up or Forgot password, allowing the hCaptcha hosts in this page's CSP."""
    g.captcha = captcha_on()
    return render_template(template), status


CAPTCHA_MESSAGE = "Please complete the check that shows you are not a robot."


def password_problem(password, confirm, breaches=True):
    """The error for a new password, or None. breaches=False skips the (network) breach
    check, for callers that run it after their rate limit."""
    if len(password) < 8:
        return "Password must be at least 8 characters."
    if password != confirm:
        return "Passwords do not match."
    found = breach_count(password) if breaches else 0
    if found:
        times = f"{found:,} time{'' if found == 1 else 's'}"
        return (f"This password appears {times} in known data breaches, so attackers "
                "try it early. Please choose another one.")
    return None


IMAGE_EXTENSIONS = ("jpg", "png", "webp", "heic")


def detect_type(file, ext):
    """The extension the content really has: ext when it matches, another image type when an
    image was saved under the wrong image extension (a WebP downloaded as .jpg is common), or
    None when the content is not an allowed type at all."""
    stream = file.stream
    pos = stream.tell()
    stream.seek(0)
    head = stream.read(1028)
    stream.seek(pos)
    if FILE_SIGNATURES[ext](head):
        return ext
    if ext in IMAGE_EXTENSIONS or ext == "jpeg":
        return next((other for other in IMAGE_EXTENSIONS if FILE_SIGNATURES[other](head)), None)
    return None


# ---------- support tickets ----------

TICKET_KINDS = {"bug": "Report a bug", "feature": "Feature request", "question": "General question"}
TICKET_SUBJECT_MAX = 150
TICKET_BODY_MAX = 5000
OPEN_TICKETS_MAX = 20
TICKETS_PER_PAGE = 25
# Admin table columns that can be sorted, with the SQL behind them. Tickets still open have
# no closed date: they go last in both directions.
TICKET_SORTS = {
    # Type sorts by the name shown (Feature request, General question, Report a bug).
    "id": "t.ref_year, t.ref_seq", "kind": "CASE t.kind WHEN 'feature' THEN 1 WHEN 'question' THEN 2 ELSE 3 END",
    "subject": "sort_fold(t.subject)", "messages": "messages",
    "user": "sort_fold(u.email)", "status": "t.status", "created": "t.created_at",
    "updated": "t.updated_at", "closed": "t.closed_at IS NULL, t.closed_at",
}
# Sortable columns of the admin accounts table. Accounts that never signed in go last.
ADMIN_USER_SORTS = {
    "email": "sort_fold(u.email)", "joined": "u.created_at",
    "last": "u.last_login_at IS NULL, u.last_login_at", "used": "used",
}
# The accounts filter of the admin table: every account, only the likely fake ones, or all but.
ADMIN_FAKE_FILTERS = ("", "only", "hide")
ADMIN_ACCOUNT_AUDIT_ROWS = 20


def clean_ticket_body(value):
    """A message as typed: line breaks kept (as \\n), other control and invisible format
    characters removed, surrounding blank space dropped."""
    value = unicodedata.normalize("NFC", value or "").replace("\r\n", "\n").replace("\r", "\n")
    value = "".join(ch for ch in value if ch not in BLANK_LETTERS and (
        ch in "\n\t" or not hidden_char(ch) or ch in JOINERS)).strip()
    return value if visible(value) else ""  # only spaces, joiners or marks: nothing to read


def open_ticket_cap_reached(ticket):
    """A closed ticket of a user who already has OPEN_TICKETS_MAX open ones: writing on it
    will not reopen it."""
    if ticket["status"] == "open":
        return False
    return db.query("SELECT COUNT(*) AS n FROM tickets WHERE user_id = ? AND status = 'open'",
                    (ticket["user_id"],), one=True)["n"] >= OPEN_TICKETS_MAX


def ticket_limit_key():
    """Ticket limits count per account id, so changing the email starts no new budget."""
    return f"#{current_user.id}"


def support_unread(user_id):
    """Tickets of this user with an admin message the user has not opened yet."""
    row = db.query("SELECT COUNT(*) AS n FROM tickets t WHERE t.user_id = ? AND EXISTS ("
                   "SELECT 1 FROM ticket_messages m WHERE m.ticket_id = t.id AND m.from_admin = 1 "
                   "AND m.id > t.user_seen_id)", (user_id,), one=True)
    return row["n"] if row else 0


def ticket_ref(ticket):
    """The number people see: the year the ticket was opened and its place in that year, 2026-1
    (ref_year and ref_seq, set by the tickets_ref trigger in db.py)."""
    return f"{ticket['ref_year']}-{ticket['ref_seq']}"


def ticket_args(ticket):
    """URL values of a ticket page: url_for("support_ticket", **ticket_args(t)) is /support/2026-1."""
    return {"year": ticket["ref_year"], "seq": ticket["ref_seq"]}


def notify_admins(ticket, event, user_email):
    """Tell every admin that a ticket needs them. A link only, never the ticket's text."""
    ref = ticket_ref(ticket)
    link = email_link("admin_ticket", **ticket_args(ticket))
    for admin in sorted(current_app.config["ADMIN_EMAILS"]):
        if not send_template_email(admin, f"Support ticket #{ref} needs an answer",
                                   "ticket_admin", ticket_ref=ref, event=event,
                                   user_email=user_email, link=link):
            current_app.logger.error("Could not email %s about ticket %s", mailer.mail_domain(admin), ref)


def notify_user(ticket, event):
    """Tell the ticket's owner that support answered or closed it: a link, never the text."""
    owner = db.query("SELECT email FROM users WHERE id = ?", (ticket["user_id"],), one=True)
    if owner is None:
        return
    ref = ticket_ref(ticket)
    subject = (f"Support answered your ticket #{ref}" if event == "reply"
               else f"Your support ticket #{ref} was closed")
    if not send_template_email(owner["email"], subject, "ticket_user", ticket_ref=ref,
                               event=event, link=email_link("support_ticket",
                                                            **ticket_args(ticket))):
        current_app.logger.error("Could not email %s about ticket %s", mailer.mail_domain(owner["email"]),
                                 ref)


CHAT_GROUP_SECONDS = 600  # messages of one side closer than this share a bubble group


def chat_rows(messages, admin_view, owner_name=""):
    """Messages of a ticket laid out as a chat: whose side (mine: support in the admin view, the
    user otherwise), the sender, and where a bubble group or a day (UTC) starts and ends."""
    rows = []
    for m in messages:
        at = datetime.strptime(m["created_at"][:19], "%Y-%m-%d %H:%M:%S")
        party = "support" if m["from_admin"] else "user"
        if party == "support":
            sender = "Nomad Life support"
        else:
            sender = (owner_name or "User") if admin_view else "You"
        rows.append({"id": m["id"], "body": m["body"], "created_at": m["created_at"],
                     "party": party, "mine": bool(m["from_admin"]) == bool(admin_view),
                     "sender": sender, "at": at, "time": at.strftime("%H:%M"),
                     "day": at.date(), "day_label": f"{at.day} {at:%b %Y}"})
    for i, row in enumerate(rows):
        prev = rows[i - 1] if i else None
        nxt = rows[i + 1] if i + 1 < len(rows) else None
        row["new_day"] = prev is None or prev["day"] != row["day"]
        row["group_start"] = row["new_day"] or prev["party"] != row["party"] or \
            (row["at"] - prev["at"]).total_seconds() > CHAT_GROUP_SECONDS
        row["group_end"] = nxt is None or nxt["day"] != row["day"] or nxt["party"] != row["party"] \
            or (nxt["at"] - row["at"]).total_seconds() > CHAT_GROUP_SECONDS
    return rows


DUPLICATE_SECONDS = 60  # the same ticket or message sent again this soon: a double submit


# The same new ticket by the same account within DUPLICATE_SECONDS (a double submit).
DUPLICATE_TICKET_SQL = (
    "SELECT t.* FROM tickets t JOIN ticket_messages m ON m.ticket_id = t.id "
    "WHERE t.user_id = ? AND t.kind = ? AND t.subject = ? AND m.body = ? "
    "AND t.created_at >= datetime('now', ?) ORDER BY t.id DESC LIMIT 1")


def duplicate_message(conn, ticket_id, author_id, from_admin, body):
    """The same text by the same author on this ticket within DUPLICATE_SECONDS: one form sent
    twice (a double click, a retried request). Call inside the write transaction."""
    return conn.execute(
        "SELECT id FROM ticket_messages WHERE ticket_id = ? AND author_id = ? AND from_admin = ? "
        "AND body = ? AND created_at >= datetime('now', ?) ORDER BY id DESC LIMIT 1",
        (ticket_id, author_id, int(bool(from_admin)), body,
         f"-{DUPLICATE_SECONDS} seconds")).fetchone()


def ticket_messages(ticket_id):
    return db.query("SELECT * FROM ticket_messages WHERE ticket_id = ? ORDER BY id",
                    (ticket_id,))


# ---------- security history and alerts ----------

AUDIT_LABELS = {
    "sign_in": "Signed in",
    "sign_in_failed": "Wrong password at sign in",
    "sign_in_code_failed": "Wrong two-factor code at sign in",
    "sign_in_passkey_failed": "Passkey not accepted at sign in",
    "code_failed": "Wrong two-factor code on the Settings page",
    "password_check_failed": "Wrong current password on the Settings page",
    "email_reverted": "Email change undone from the old address",
    "account_confirmed": "Account confirmed",
    "password_changed": "Password changed",
    "password_reset": "Password reset by email link",
    "email_changed": "Email address changed",
    "sessions_revoked": "Signed out on every other device",
    "profile_changed": "Name changed",
    "ticket_opened": "Support ticket opened",
    "ticket_reply": "Support ticket answered",
    "ticket_message": "Support ticket message from the user",
    "ticket_closed": "Support ticket closed",
    "ticket_reopened": "Support ticket reopened",
    "2fa_enabled": "Two-factor sign in turned on",
    "2fa_disabled": "Two-factor sign in turned off",
    "2fa_reset": "Two-factor sign in removed by the server operator",
    "plan_upgraded": "Plan bought",
    "plan_changed": "Plan switched",
    "plan_renewed": "Plan renewed",
    "plan_downgraded": "Plan ended",
    "payment_failed": "Payment failed",
    "passkey_added": "Passkey added",
    "passkey_renamed": "Passkey renamed",
    "passkey_removed": "Passkey removed",
    "calendar_connected": "Google Calendar connected",
    "calendar_chosen": "Google Calendar chosen",
    "calendar_unchosen": "Google Calendar choice removed",
    "calendar_disconnected": "Google Calendar disconnected",
    "delegate_invited": "Delegate invited",
    "delegate_accepted": "Delegate invitation accepted",
    "delegate_declined": "Delegate invitation declined",
    "delegate_removed": "Delegate removed",
    "delegate_left": "Delegate stopped viewing",
    "public_calendar_on": "Public calendar link turned on",
    "public_calendar_off": "Public calendar link turned off",
    "account_deleted": "Account deleted",
    "admin_plan": "Plan changed by an admin",
    "admin_quota": "Storage quota changed by an admin",
    "admin_disable": "Account disabled by an admin",
    "admin_enable": "Account enabled by an admin",
    "admin_delete": "Account deleted by an admin",
    "admin_delete_fake": "Suspected fake account deleted",
    "admin_fake_cleanup": "Suspected fake accounts deleted (bulk)",
    "admin_purge": "Security activity purged by an admin",
    "admin_price": "Plan prices changed",
}


def _sql_text(value):
    return "'" + value.replace("'", "''") + "'"


# Sortable columns of the admin Security activity table: (kept first in both directions, key).
# Ids grow with time, so Time sorts by id. Event sorts by the label shown; events without an
# account email or an IP (command line events) go last either way.
AUDIT_SORTS = {
    "time": ("", "a.id"),
    "event": ("", "CASE a.event " + " ".join(
        f"WHEN {_sql_text(k)} THEN {_sql_text(v)}" for k, v in AUDIT_LABELS.items())
        + " ELSE a.event END COLLATE NOCASE"),
    "account": ("a.email = ''", "sort_fold(a.email)"),
    "ip": ("ip_sort_key(a.ip) IS NULL", "ip_sort_key(a.ip)"),  # 9.x before 10.x
}


def audit(event, user_id=None, email="", detail="", actor="", conn=None, ip=None):
    """Record a security event. Never fails the request it belongs to. With conn (inside
    db.transaction()) the row is part of that transaction: it is saved with the change it
    records, or not at all, and an error is the caller's. ip="": the request is not the
    person's (Stripe's webhook), so its address is not theirs to show."""
    if ip is None:
        ip = client_ip() if has_request_context() else ""  # none on the command line
    sql = ("INSERT INTO audit_log (user_id, email, actor, event, detail, ip) "
           "VALUES (?, ?, ?, ?, ?, ?)")
    args = (user_id, email or "", actor or "", event, detail or "", ip)
    if conn is not None:
        conn.execute(sql, args)
        return
    try:
        db.execute(sql, args)
    except Exception as exc:  # noqa: BLE001 - the history must never break sign in
        current_app.logger.error("Could not record %s for %s: %s", event, mailer.mail_domain(email),
                                 exc)


AUDIT_CSV_HEADER = ["Time (UTC)", "Event", "Event key", "Email", "Actor", "Detail", "IP",
                    "Account id"]


def audit_range_sql(range_key):
    """(where, params) of the events an export or purge of this range covers. The cutoff is
    a fixed time, worked out once: a purge reads its rows and deletes them a moment later,
    and both must mean the same rows."""
    if range_key == "30":
        cutoff = datetime.now(timezone.utc) - timedelta(days=AUDIT_EXPORT_DAYS)
        return "created_at >= ?", [cutoff.strftime("%Y-%m-%d %H:%M:%S")]
    return "1 = 1", []


def audit_csv_lines(rows, header=False):
    """CSV text for audit rows (cells through csv_safe: a spreadsheet must not run them)."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    if header:
        writer.writerow(AUDIT_CSV_HEADER)
    for r in rows:
        writer.writerow([package.csv_safe(v) for v in (
            r["created_at"], AUDIT_LABELS.get(r["event"], r["event"]), r["event"], r["email"],
            r["actor"], r["detail"], r["ip"], "" if r["user_id"] is None else r["user_id"])])
    return buf.getvalue()


def audit_csv_name(range_key):
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return f"nomadlife-security-activity-{AUDIT_RANGES[range_key]}-{day}.csv"


def audit_rows(rows):
    return [dict(r, label=AUDIT_LABELS.get(r["event"], r["event"])) for r in rows]


def security_alert(email, what, account=None, link=None, advice=None, button=None, ip=None,
                   background=False):
    """Tell the account's mailbox that something important changed, with a way to act if it
    was not them. Sent every time (no cooldown): each change needs the password or a link.
    By default the way out is a password reset; callers may give another link and wording.
    ip="" leaves the network address out (a change someone else made, such as a delegate
    accepting: their address is not the owner's to see). background=True sends it from a
    thread (the answer does not wait for the mail server) and returns True."""
    if ip is None:
        ip = client_ip() if has_request_context() else ""

    def failed():
        current_app.logger.error("Could not send the security alert to %s",
                                 mailer.mail_domain(email))
    ok = send_template_email(email, "Security alert for your Nomad Life account",
                             "security_alert", email=email, account=account or email, what=what,
                             ip=ip, when=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                             link=link or email_link("forgot"),
                             advice=advice or ("If this was you, there is nothing to do. If it "
                                               "was not you, reset your password now with the "
                                               "link below. Resetting signs out every browser "
                                               "and device."),
                             button=button or "Reset my password",
                             # Never text the account holder typed: whoever took over an
                             # account could otherwise write "ignore this alert" into it.
                             first_name="", background=background,
                             on_failure=failed if background else None)
    if not ok:
        failed()
    return ok


def too_many_message(wait, scope, what):
    # The 429 answer also says when to try again, in a Retry-After header (security_headers).
    if has_request_context():
        g.retry_after = max(1, int(wait)) * 60
    who = {"ip": "from this network", "device": "on this device"}.get(scope, "for this account")
    return f"Too many {what} {who}. Please wait {plural(wait, 'minute')} and try again."


def utc_now_text():
    """Now in UTC, written like SQLite's CURRENT_TIMESTAMP ("2026-10-01 12:00:00")."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def verify_deadline(created_at):
    created = datetime.strptime(created_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return created + timedelta(minutes=VERIFY_MINUTES)


def minutes_left(row):
    """Whole minutes before an unconfirmed account is deleted (at least 1)."""
    left = verify_deadline(row["created_at"]) - datetime.now(timezone.utc)
    return max(math.ceil(left.total_seconds() / 60), 1)


def email_link(endpoint, **values):
    from flask import current_app
    return current_app.config["APP_BASE_URL"].rstrip("/") + url_for(endpoint, **values)


def expired_payload(ser, exc):
    """What an expired (but genuine) link carried, as a dict ({} when unreadable): to tell a link
    that already did its job from one that came too late."""
    try:
        data = ser.load_payload(exc.payload)
    except Exception:  # noqa: BLE001 - any unreadable payload is simply unknown
        return {}
    return data if isinstance(data, dict) else {}


def undo_status(conn, data, user):
    """Where an email change undo link (its payload) stands for the account (a users row or
    None), read through conn (a db.transaction() connection, or db.get_db()): "back" when the
    account uses the old address again, "ok" while the change can be undone, else "stale". A
    numbered change ("n", a row of email_changes) can be undone while it stands, whatever
    address the account moved on to since. Links from before the numbering only while the
    account still uses the new address."""
    if user is None:
        return "stale"
    if user["email"] == data.get("old"):
        return "back"
    if "n" not in data:
        return "ok" if user["email"] == data.get("new") else "stale"
    standing = conn.execute("SELECT 1 FROM email_changes WHERE id = ? AND user_id = ? AND "
                            "old_email = ? AND undone_at IS NULL",
                            (data["n"], user["id"], data.get("old"))).fetchone()
    return "ok" if standing else "stale"


def undo_already_done(data, user):
    """The answer of an undo link when the account uses the old address again: an undo did it
    (this link pressed twice, or an earlier change's) and emailed a password link, or the
    address was changed back from Settings, and nothing was sent."""
    if "n" in data:
        undone = db.query("SELECT 1 FROM email_changes WHERE id = ? AND undone_at IS NOT NULL",
                          (data["n"],), one=True)
    else:
        undone = db.query("SELECT 1 FROM audit_log WHERE user_id = ? AND event = "
                          "'email_reverted' AND detail = ?",
                          (user["id"], f"{data['new']} to {data['old']}"), one=True)
    flash(f"The account already uses {data['old']} again."
          + (" Use the link we emailed there to choose a new password." if undone else ""),
          "info")
    return redirect(url_for("login"))


def send_template_email(to, subject, name, *, background=False, on_failure=None, **context):
    """Render templates/email/<name>.txt and .html and send them as one email. background
    sends it from a thread once rendered (the answer then does not wait for Gmail) and returns
    True; on_failure runs there, inside the app context, if sending fails."""
    from flask import current_app
    site = current_app.config["APP_BASE_URL"].rstrip("/") + "/"
    if "first_name" not in context:
        # "Hi Paolo," for an account that gave its name on the Settings page, else "Hi,".
        row = db.query("SELECT first_name FROM users WHERE email = ? AND verified_at IS NOT NULL",
                       (to,), one=True)
        context["first_name"] = row["first_name"] if row else ""
    context.update(subject=subject, email=to, site_url=site, logo_cid=LOGO_CID,
                   site_host=site.split("://", 1)[-1].rstrip("/"))
    text = render_template(f"email/{name}.txt", **context)
    html = render_template(f"email/{name}.html", **context)
    if background and current_app.config.get("EMAIL_IN_BACKGROUND", True):
        app = current_app._get_current_object()

        def deliver():
            with app.app_context():
                if not send_email(to, subject, text, html) and on_failure:
                    on_failure()

        # Not a daemon: a server restart waits for the email instead of dropping it.
        threading.Thread(target=deliver, name="email").start()
        return True
    sent = send_email(to, subject, text, html)
    if not sent and on_failure:
        on_failure()
    return sent


def after_answer(work):
    """Run work() once the answer is sent (the server closes the response), from a thread
    with a request context of its own (emails build their links with url_for); at once when
    EMAIL_IN_BACKGROUND is off (tests read the outbox right after the request). For what a
    public form does only for a registered address: run for every address, the answer takes
    as long for both (a thread started during the request still slowed it down)."""
    app = current_app._get_current_object()
    if not app.config.get("EMAIL_IN_BACKGROUND", True):
        work()
        return
    ip = client_ip()

    def run():
        with app.test_request_context(environ_base={"REMOTE_ADDR": ip}):
            work()

    @after_this_request
    def start_when_sent(resp):
        # Not a daemon thread: a server restart waits for the email instead of dropping it.
        resp.call_on_close(lambda: threading.Thread(target=run, name="email").start())
        return resp


def release_email_wait(user_id):
    """Nothing was sent, so do not make the user wait a minute before trying again."""
    db.execute("UPDATE users SET email_sent_at = NULL WHERE id = ?", (user_id,))


def send_password_link(row, template, subject, background=False, **context):
    """Email a link to choose a new password (it also confirms a pending account). context:
    more template values (first_name="" leaves out the name the account holder typed)."""
    token = serializer().dumps({"uid": row["id"], "h": password_fingerprint(row["password_hash"]),
                                "e": row["email"]})
    # An account still waiting for confirmation is deleted VERIFY_MINUTES after its sign up
    # (unless it holds data), so its link works only until then, not RESET_TOKEN_MAX_AGE.
    minutes = None
    if row["verified_at"] is None and not db.query(
            "SELECT 1 FROM years WHERE user_id = ? LIMIT 1", (row["id"],), one=True):
        minutes = min(minutes_left(row), RESET_TOKEN_MAX_AGE // 60)
    user_id = row["id"]
    return send_template_email(row["email"], subject, template, background=background,
                               on_failure=lambda: release_email_wait(user_id),
                               link=email_link("reset", token=token),
                               hours=RESET_TOKEN_MAX_AGE // 3600, minutes=minutes, **context)


def send_verification(row, background=False, on_failure=None):
    # "c" lets a link for an account that is gone say whether it expired or was replaced.
    token = serializer("email-verify").dumps(
        {"uid": row["id"], "h": password_fingerprint(row["password_hash"]),
         "v": row["session_version"],
         # "c" lets a link for an account that is gone say whether it expired.
         "c": row["created_at"]})
    return send_template_email(row["email"], "Confirm your Nomad Life account", "verify",
                               background=background, on_failure=on_failure,
                               link=email_link("verify", token=token), minutes=minutes_left(row))


def parse_date(value):
    """A "YYYY-MM-DD" date, or None. The day math reads every stay's dates many times (a year
    of 1,000 stays: thousands of calls, each a slow strptime), and a year has 366 of them, so
    stored dates are remembered. Only text of a date's length is: a form field can hold
    megabytes, which must not stay in memory. Same answers as before for any value."""
    if isinstance(value, str) and len(value) == 10:
        return _cached_date(value)
    return _read_date(value)


def _read_date(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


_cached_date = functools.lru_cache(maxsize=4096)(_read_date)


def local_date(utc_timestamp):
    """SQLite CURRENT_TIMESTAMP is UTC. Show it as a date in the machine's local time zone."""
    try:
        dt = datetime.strptime(utc_timestamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return utc_timestamp
    return dt.astimezone().strftime("%Y-%m-%d")


def utc_date(utc_timestamp):
    """A stored UTC time as its UTC date: the admin pages, whose Security activity is in UTC
    too, so a sign in near midnight shows the same day in both."""
    try:
        return datetime.strptime(utc_timestamp, "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return utc_timestamp or ""


def utc_datetime(utc_timestamp):
    """A stored UTC time as "2026-09-30 12:43 UTC": the same for every reader, whatever the
    server's time zone (support tickets, like the security activity list)."""
    try:
        dt = datetime.strptime(utc_timestamp, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return utc_timestamp or ""
    return dt.strftime("%Y-%m-%d %H:%M") + " UTC"


def local_datetime(utc_timestamp):
    """Like local_date, with hours and minutes."""
    try:
        dt = datetime.strptime(utc_timestamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return utc_timestamp or ""
    return dt.astimezone().strftime("%Y-%m-%d %H:%M")


def used_size(used, quota):
    """The storage used, as shown next to its quota: rounded down, but up once over the quota,
    so an account over it never reads "500 MB used of 500 MB"."""
    return format_size(used, "up" if quota is not None and used > quota else "down")


def format_size(size, rounding="nearest"):
    """Human readable size. Round capacities ("left", limits) down and offending file sizes up,
    so a message never reads like "10 MB is larger than the 10 MB limit"."""
    step = {"nearest": round, "down": math.floor, "up": math.ceil}[rounding]
    if size < 1024:
        return f"{size} B"
    kb = step(size / 1024)
    if kb < 1024:  # 1,048,300 bytes rounds to 1024 KB: show it as 1 MB instead
        return f"{kb} KB"
    mb = step(size / MB * 10) / 10
    if mb < 1024:  # likewise 1023.96 MB is shown as 1 GB, never "1024 MB"
        return f"{mb:.1f}".rstrip("0").rstrip(".") + " MB"
    return f"{step(size / (MB * 1024) * 10) / 10:.1f}".rstrip("0").rstrip(".") + " GB"


def get_year_or_404(year, user_id=None):
    """A year of the signed in account (or of `user_id`, an owner a delegate views)."""
    row = db.query("SELECT * FROM years WHERE user_id = ? AND year = ?",
                   (current_user.id if user_id is None else user_id, year), one=True)
    if row is None:
        abort(404)
    return row


def get_movement_or_404(movement_id, user_id=None):
    row = db.query(
        "SELECT m.*, y.year FROM movements m JOIN years y ON y.id = m.year_id "
        "WHERE m.id = ? AND y.user_id = ?",
        (movement_id, current_user.id if user_id is None else user_id), one=True)
    if row is None:
        abort(404)
    return row


def get_document_or_404(doc_id, user_id=None):
    row = db.query("SELECT * FROM documents WHERE id = ? AND user_id = ?",
                   (doc_id, current_user.id if user_id is None else user_id), one=True)
    if row is None:
        abort(404)
    return row


# ---------- delegates (2.1.0) ----------
# An owner lets other accounts view theirs, read only (Settings > Delegates). An invitation is
# a delegates row for an address; the account signed in with that address accepts it on
# /shared, and from then on the row names that account (delegate_id), also after it changes
# its email. Every shared page goes through get_share_or_404(), and /shared/<id>/... has GET
# routes only: every route that writes stays scoped to current_user, so nothing a delegate
# sends can change the owner's data.

# The owner a delegate may view: confirmed and not disabled (a disabled account's data is
# not shown, as it cannot sign in itself).
SHARE_OWNER_OK = "o.verified_at IS NOT NULL AND o.disabled = 0"


def delegate_rows(owner_id):
    """The owner's delegates for Settings, invitations first by date, with the address the
    accepting account uses now (it may have changed it since)."""
    return db.query(
        "SELECT d.*, u.email AS delegate_email FROM delegates d "
        "LEFT JOIN users u ON u.id = d.delegate_id WHERE d.owner_id = ? ORDER BY d.id",
        (owner_id,))


def shared_with(user):
    """(invitations waiting for this account's address, accounts it may view)."""
    rows = db.query(
        "SELECT d.*, o.email AS owner_email, o.first_name, o.last_name, o.plan "
        "FROM delegates d JOIN users o ON o.id = d.owner_id "
        f"WHERE {SHARE_OWNER_OK} AND d.owner_id != ? "
        "AND (d.delegate_id = ? OR (d.delegate_id IS NULL AND d.email = ?)) "
        "ORDER BY d.id", (user.id, user.id, user.email))
    return ([r for r in rows if r["delegate_id"] is None],
            [r for r in rows if r["delegate_id"] == user.id])


def shared_counts(user):
    """For the header menu: {"total", "pending"} of shared_with(), or None when there is
    nothing (most accounts: the menu item stays away)."""
    row = db.query(
        "SELECT COUNT(*) AS n, COALESCE(SUM(d.delegate_id IS NULL), 0) AS pending "
        "FROM delegates d JOIN users o ON o.id = d.owner_id "
        f"WHERE {SHARE_OWNER_OK} AND d.owner_id != ? "
        "AND (d.delegate_id = ? OR (d.delegate_id IS NULL AND d.email = ?))",
        (user.id, user.id, user.email), one=True)
    return {"total": row["n"], "pending": row["pending"]} if row and row["n"] else None


def share_notice(user):
    """The banner on the account's own dashboard about accounts shared with it: {"pending":
    [owner emails], "views": [{"id", "label"}]}, or None (most accounts, without a query
    beyond shared_counts()). A waiting invitation names the owner by email only, as on
    Shared with you; an accepted one links straight to that account's calendar."""
    if not shared_counts(user):
        return None
    pending, views = shared_with(user)
    if not pending and not views:
        return None
    return {"pending": [r["owner_email"] for r in pending],
            "views": [{"id": r["id"], "label": owner_label(r)} for r in views]}


def owner_label(row):
    """How a shared account is named to its delegate: "Ada Lovelace (ada@example.com)", or
    the email alone."""
    name = full_name(row)
    return f"{name} ({row['owner_email']})" if name else row["owner_email"]


def get_share_or_404(share_id):
    """The account the signed in delegate views through delegates row `share_id`, as
    {"id", "owner_id", "owner_email", "label", "plan"}; also kept in g.share, which makes
    the year, movement, base and receipt links point to the shared pages. A row that is not
    this account's, not accepted, removed or whose owner is disabled is a 404, never a 403."""
    row = db.query(
        "SELECT d.id, d.owner_id, o.email AS owner_email, o.first_name, o.last_name, o.plan "
        "FROM delegates d JOIN users o ON o.id = d.owner_id "
        f"WHERE d.id = ? AND d.delegate_id = ? AND d.owner_id != ? AND {SHARE_OWNER_OK}",
        (share_id, current_user.id, current_user.id), one=True)
    if row is None:
        abort(404)
    g.share = {"id": row["id"], "owner_id": row["owner_id"], "owner_email": row["owner_email"],
               "label": owner_label(row),
               "plan": row["plan"] if row["plan"] in PLANS else "free"}
    # "Last viewed" on the owner's Settings page; housekeeping, skipped when busy.
    db.try_execute("UPDATE delegates SET last_viewed_at = CURRENT_TIMESTAMP WHERE id = ? AND "
                   "(last_viewed_at IS NULL OR last_viewed_at <= datetime('now', ?))",
                   (row["id"], f"-{DELEGATE_SEEN_MINUTES} minutes"))
    return g.share


def send_delegate_invite(owner_email, address):
    """The invitation email. It names the owner by email only: a name is free text, and
    whoever runs an account could otherwise write anything into our emails to strangers."""
    has_account = db.query("SELECT 1 FROM users WHERE email = ? AND verified_at IS NOT NULL",
                           (address,), one=True) is not None
    # Without an account, the button creates one first; the text says where to go next.
    return send_template_email(
        address, f"{owner_email} shared their Nomad Life account with you", "delegate_invite",
        owner=owner_email, has_account=has_account, shared=email_link("shared"),
        signup=email_link("signup"),
        link=email_link("shared") if has_account else email_link("signup"))


def own_years():
    """The signed in account has years of its own (where "Back to my account" can go)."""
    return db.query("SELECT 1 FROM years WHERE user_id = ? LIMIT 1", (current_user.id,),
                    one=True) is not None


def viewing_share():
    """The share being viewed in this request (get_share_or_404()), else None."""
    return g.get("share") if has_request_context() else None


def year_url(year, **values):
    """A year's dashboard: the owner's own, or the shared one while a delegate views."""
    share = viewing_share()
    if share:
        return url_for("shared_dashboard", share_id=share["id"], year=year, **values)
    return url_for("dashboard", year=year, **values)


def movement_url(m):
    share = viewing_share()
    if share:
        return url_for("shared_movement", share_id=share["id"], movement_id=m["id"])
    return url_for("movement_edit", movement_id=m["id"])


def base_url(year):
    share = viewing_share()
    if share:
        return url_for("shared_base", share_id=share["id"], year=year)
    return url_for("base", year=year)


def document_url(doc):
    share = viewing_share()
    if share:
        return url_for("shared_document", share_id=share["id"], doc_id=doc["id"])
    return url_for("document", doc_id=doc["id"])


def package_url(year):
    share = viewing_share()
    if share:
        return url_for("shared_package", share_id=share["id"], year=year)
    return url_for("year_package", year=year)


def documents_for(year_id, movement_id=None):
    if movement_id is None:
        return db.query("SELECT * FROM documents WHERE year_id = ? AND movement_id IS NULL "
                        "ORDER BY uploaded_at DESC", (year_id,))
    return db.query("SELECT * FROM documents WHERE movement_id = ? ORDER BY uploaded_at DESC",
                    (movement_id,))


def file_ext(name):
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def display_name(filename, limit=150):
    """Human readable file name. Keeps non ASCII letters (the file is stored under a random
    name), drops any client side folder path and invisible control characters (the zero width
    joiners stay, as in names and places: Persian, Sinhala and emoji need them)."""
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if unicodedata.category(ch)[0] != "C" or ch in JOINERS)
    name = " ".join(name.split())
    if len(name) > limit:
        # Keep a real extension; text after a dot in "Booking No. ..." is not one.
        ext = file_ext(name)
        name = (name[:limit - len(ext) - 1].rstrip() + "." + ext if ext in ALLOWED_EXTENSIONS
                else name[:limit])
    return name or "file"


def site_meta():
    """Absolute URLs for link previews and share buttons. Social networks fetch these from
    APP_BASE_URL, so it must be the public address for previews to work."""
    from flask import current_app
    base = current_app.config["APP_BASE_URL"].rstrip("/")
    url = base + url_for("landing")
    q = lambda v: quote(v, safe="")
    links = [
        ("X", "https://twitter.com/intent/tweet?" + urlencode({"text": SHARE_TEXT, "url": url})),
        ("LinkedIn", "https://www.linkedin.com/sharing/share-offsite/?url=" + q(url)),
        ("Facebook", "https://www.facebook.com/sharer/sharer.php?u=" + q(url)),
        ("WhatsApp", "https://wa.me/?text=" + q(f"{SHARE_TEXT} {url}")),
        ("Telegram", "https://t.me/share/url?" + urlencode({"url": url, "text": SHARE_TEXT})),
        ("Reddit", "https://www.reddit.com/submit?" + urlencode({"url": url, "title": SITE_TITLE})),
    ]
    image = base + url_for("static", filename="img/og-image.jpg")
    organization = {"@type": "Organization", "@id": url + "#organization", "name": "Nomad Life",
                    "url": url, "email": CONTACT_EMAIL,
                    "parentOrganization": {"@type": "Organization", "name": COMPANY["name"],
                                           "url": COMPANY["url"], "vatID": COMPANY["vat"],
                                           "address": {"@type": "PostalAddress",
                                                       "addressLocality": COMPANY["city"],
                                                       "addressCountry": COMPANY["country_code"]}},
                    "logo": {"@type": "ImageObject",
                             "url": base + url_for("static", filename="img/icon-512.png"),
                             "width": 512, "height": 512}}
    structured_data = {
        "@context": "https://schema.org",
        "@graph": [
            organization,
            {"@type": "WebSite", "@id": url + "#website", "url": url, "name": "Nomad Life",
             "description": SITE_DESCRIPTION, "inLanguage": "en",
             "publisher": {"@id": url + "#organization"}},
            {"@type": "WebApplication", "@id": url + "#app", "name": "Nomad Life", "url": url,
             "description": SITE_DESCRIPTION, "image": image,
             "applicationCategory": "TravelApplication", "operatingSystem": "Any",
             "browserRequirements": "Requires a modern web browser",
             "isAccessibleForFree": True,
             "offers": [dict({"@type": "Offer", "name": p["name"], "price": p["price"],
                              "priceCurrency": PLAN_CURRENCY, "url": url + "#pricing"},
                             **({"priceSpecification": {
                                 "@type": "UnitPriceSpecification", "price": p["price"],
                                 "priceCurrency": PLAN_CURRENCY, "unitText": "YEAR",
                                 "valueAddedTaxIncluded": False}} if p["price_cents"] else {}))
                        for p in plan_catalog()],
             "featureList": ["Days per country for each solar year",
                             "183 day indicator for your base country",
                             "Receipt storage for rental contracts, hotel bills and flight tickets",
                             "Private workspace for each user"],
             "author": {"@type": "Person", "name": "Paolo Diomede", "url": "https://x.com/pdiomede"},
             "isPartOf": {"@id": url + "#website"}},
        ],
    }
    docs_url = base + url_for("docs")
    docs_data = {
        "@context": "https://schema.org",
        "@graph": [
            organization,
            {"@type": "WebPage", "@id": docs_url + "#page", "url": docs_url,
             "name": DOCS_TITLE, "description": DOCS_DESCRIPTION, "inLanguage": "en",
             "isPartOf": {"@id": url + "#website"}, "publisher": {"@id": url + "#organization"},
             "breadcrumb": {"@id": docs_url + "#breadcrumb"}},
            {"@type": "BreadcrumbList", "@id": docs_url + "#breadcrumb", "itemListElement": [
                {"@type": "ListItem", "position": 1, "name": "Nomad Life", "item": url},
                {"@type": "ListItem", "position": 2, "name": "Documentation", "item": docs_url}]},
        ],
    }
    return {"title": SITE_TITLE, "description": SITE_DESCRIPTION, "share_text": SHARE_TEXT,
            "docs_title": DOCS_TITLE, "docs_description": DOCS_DESCRIPTION, "docs_data": docs_data,
            "guides_title": GUIDES_TITLE, "guides_description": GUIDES_DESCRIPTION,
            "seo_title": SEO_TITLE, "seo_description": SEO_DESCRIPTION, "base": base,
            "url": url, "image": image, "share_links": links, "structured_data": structured_data}


def storage_used(user_id):
    row = db.query("SELECT COALESCE(SUM(size), 0) AS used FROM documents WHERE user_id = ?",
                   (user_id,), one=True)
    return row["used"]


def money(cents):
    """Price for people: 400 -> "4", 450 -> "4.50"."""
    return str(cents // 100) if cents % 100 == 0 else f"{cents / 100:.2f}"


def parse_price(raw):
    """Cents from what an admin typed ("4", "4.5", "$4.50"), or None when it is not a price."""
    raw = raw.strip().removeprefix(PLAN_SYMBOL).strip().replace(",", ".")
    if not re.fullmatch(r"\d{1,6}(\.\d{1,2})?", raw):
        return None
    whole, _, frac = raw.partition(".")
    return int(whole) * 100 + int((frac + "00")[:2])


def price_overrides():
    """Yearly prices set on the admin page, {plan: year_cents}, read once a request."""
    from flask import g, has_app_context
    if not has_app_context():
        return {}
    if "plan_prices" not in g:
        g.plan_prices = {r["plan"]: r["year_cents"] for r in db.query("SELECT * FROM plan_prices")}
    return g.plan_prices


def plan_catalog(config=None):
    """Every plan with its limits in bytes and the feature list shown to people. Free lists
    everything; a paid plan lists only what it adds to the plan before it ("includes")."""
    from flask import current_app
    # With a config passed (app startup) only the limits matter: no database yet.
    overrides = {} if config else price_overrides()
    config = config or current_app.config
    free_quota, free_receipt = config["USER_QUOTA_BYTES"], config["MAX_RECEIPT_BYTES"]
    plans = []
    for key, p in PLANS.items():
        quota = max(p["quota_mb"] * MB, free_quota) if p["quota_mb"] else free_quota
        receipt = max(p["receipt_mb"] * MB, free_receipt) if p["receipt_mb"] else free_receipt
        prev = plans[-1] if plans else None
        storage = f"{format_size(quota, 'down')} of receipt storage"
        if prev and quota // prev["quota_bytes"] >= 2:
            storage += f" ({quota // prev['quota_bytes']}x {prev['name']})"
        limits = [storage, f"Receipts up to {format_size(receipt, 'down')} each"]
        year_cents = p["year_cents"] if key == "free" else overrides.get(key, p["year_cents"])
        # price/price_cents: the yearly price (the only one); month: a twelfth of it, rounded
        # down, shown as "about $0.83 a month".
        plans.append({"key": key, "name": p["name"], "price_cents": year_cents,
                      "year_cents": year_cents, "price": money(year_cents), "year": money(year_cents),
                      "month": money(year_cents // 12),
                      "default_price": money(p["year_cents"]), "default_year": money(p["year_cents"]),
                      "custom_price": key in overrides,
                      "package": p["package"],
                      "quota_bytes": quota, "receipt_bytes": receipt,
                      "includes": prev["name"] if prev else None,
                      "features": limits + p["extras"] if prev else limits + PLAN_FEATURES})
    return plans


def plan_named(key):
    plans = plan_catalog()
    return next((p for p in plans if p["key"] == key), plans[0])


def next_plan(key):
    """The plan after this one, or None on the top plan."""
    keys = list(PLANS)
    i = keys.index(key) if key in keys else 0
    return plan_named(keys[i + 1]) if i + 1 < len(keys) else None


def current_plan():
    return plan_named(current_user.plan if current_user.is_authenticated else "free")


def receipt_limit():
    return current_plan()["receipt_bytes"]


def user_quota(user_id):
    """Storage quota in bytes: the one set on the admin page, else the one of the plan."""
    row = db.query("SELECT quota_bytes, plan FROM users WHERE id = ?", (user_id,), one=True)
    if row is not None and row["quota_bytes"] is not None:
        return row["quota_bytes"]
    return plan_named(row["plan"] if row is not None else "free")["quota_bytes"]


def storage_summary(user_id):
    quota = user_quota(user_id)
    used = storage_used(user_id)
    left = max(quota - used, 0)
    return {"used": used, "quota": quota, "left": left, "over": used > quota,
            "full": left == 0,
            "pct": min(round(used * 100 / quota, 1), 100) if quota else 100,
            "low": left < quota * 0.1}


def quota_message(name, size, left, quota):
    return (f"Not enough storage left for {name} ({format_size(size, 'up')}): "
            f"{format_size(left, 'down')} free of {format_size(quota, 'down')}.")


def upload_size(file):
    """Size of an uploaded file, measured on the spooled upload before it is saved anywhere."""
    stream = file.stream
    pos = stream.tell()
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(pos)
    return size


def save_upload(file, kind, year_id, movement_id=None, required=True):
    """Store an uploaded file. Returns an error message or None."""
    from flask import current_app
    if not file or not file.filename:
        return "Please choose a file to upload." if required else None
    name = display_name(file.filename)
    ext = file_ext(name)
    if ext not in ALLOWED_EXTENSIONS:
        return "Unsupported file type. Allowed: " + ", ".join(sorted(ALLOWED_EXTENSIONS))
    if not visible(stem(name)):
        # ".pdf" or a name of blank letters would list as the extension alone, a name that
        # Rename refuses: give it one.
        name = f"receipt.{ext}"
    if kind not in DOCUMENT_KINDS:
        kind = "other"

    # Check both limits before anything is written to the uploads folder.
    size = upload_size(file)
    limit = receipt_limit()
    quota = user_quota(current_user.id)
    if size == 0:
        return "The file is empty. Please choose another file."
    real = detect_type(file, ext)
    if real is None:
        return (f"{name} is not a real {ext.upper()} file (its content does not match its name). "
                "Please upload the original file.")
    if real != ext:  # keep the image, under the name of what it really is
        name = display_name(name.rsplit(".", 1)[0] + "." + real)
        ext = real
    if size > limit:
        return (f"{name} is {format_size(size, 'up')}, larger than the "
                f"{format_size(limit, 'down')} limit per receipt.")
    left = max(quota - storage_used(current_user.id), 0)
    if left == 0:  # the exact check, with the size on disk, comes after compressing
        return quota_message(name, size, left, quota)
    full = receipts_full(db.get_db(), year_id)  # asked again under the write lock below
    if full:
        return full
    file.stream.seek(0)
    data = file.stream.read()
    shrunk = shrink_photo(data, ext)
    if shrunk is not None:  # a big photo: keep a smaller JPEG instead
        data, ext = shrunk, "jpg"
        name = display_name(stem(name) + ".jpg")

    user_dir = os.path.join(current_app.config["UPLOAD_DIR"], str(current_user.id))
    os.makedirs(user_dir, mode=0o700, exist_ok=True)
    stored = f"{uuid.uuid4().hex}.zip"
    path = os.path.join(user_dir, stored)
    try:
        size = write_receipt_zip(path, zip_member_name(name, ext), data)
        if len(data) >= RECEIPT_RATIO_FROM and len(data) > RECEIPT_MAX_RATIO * size:
            os.remove(path)
            return (f"{name} is mostly empty space, not a receipt: it shrinks more than "
                    f"{RECEIPT_MAX_RATIO} times. Please upload the original file.")
    except OSError as exc:
        current_app.logger.error("Could not store upload %s: %s", path, exc)
        if os.path.exists(path):
            os.remove(path)  # do not keep a partial file that no quota accounts for
        return "The server could not store the file (its disk may be full). Please try again later."
    try:
        # Check the quota with the size really used on disk and insert under one write lock,
        # so parallel uploads cannot both pass the check and exceed the quota together.
        with db.transaction() as conn:
            used = conn.execute("SELECT COALESCE(SUM(size), 0) FROM documents WHERE user_id = ?",
                                (current_user.id,)).fetchone()[0]
            if used + size > quota:
                raise QuotaExceeded(max(quota - used, 0))
            full = receipts_full(conn, year_id)
            if full:
                raise ReceiptsFull(full)
            conn.execute(
                "INSERT INTO documents (user_id, year_id, movement_id, kind, original_name, "
                "stored_name, mime, size, format, file_size) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (current_user.id, year_id, movement_id, kind, name, stored,
                 MIME_TYPES[ext], size, ext, len(data)))
    except QuotaExceeded as exc:
        os.remove(path)
        return quota_message(name, size, exc.left, quota)
    except ReceiptsFull as exc:
        os.remove(path)
        return str(exc)
    except db.IntegrityError:
        os.remove(path)  # the stay or year was deleted while the file was uploading
        return UPLOAD_GONE
    except BaseException:
        os.remove(path)  # no orphan file when the row could not be saved
        raise
    return None


# ---------- receipt files: stored as one file per ZIP, big photos shrunk ----------

# Photos over either limit are resized to PHOTO_MAX_SIDE and re-saved as JPEG; the original
# is not kept. Larger images than PHOTO_MAX_PIXELS are never decoded (decompression bombs).
PHOTO_MAX_AREA = 4_000_000   # pixels kept at most (about 2300 x 1730): receipts stay legible
PHOTO_MIN_SIDE = 1000        # never narrower than this, so long screenshots keep their text
PHOTO_SHRINK_BYTES = 1024 * 1024
PHOTO_MAX_PIXELS = 24_000_000  # bigger images are never decoded (memory, decompression bombs)
PHOTO_QUALITY = 85
SHRINKABLE = ("jpg", "jpeg", "png", "webp")
# Decoding a 24 megapixel image with transparency takes up to about 200 MB, so one at a time
# per server process.
IMAGE_SLOTS = threading.BoundedSemaphore(1)


def photo_target(width, height):
    """(width, height) a photo is resized to: at most PHOTO_MAX_AREA pixels, but never with
    its shorter side under PHOTO_MIN_SIDE (a long receipt screenshot stays readable)."""
    scale = min(1.0, (PHOTO_MAX_AREA / (width * height)) ** 0.5)
    scale = max(scale, min(1.0, PHOTO_MIN_SIDE / min(width, height)))
    return max(1, round(width * scale)), max(1, round(height * scale))


def shrink_photo(data, ext):
    """Smaller JPEG bytes for a big photo, or None to keep the file as it is (small, not a
    photo, unreadable, too many pixels, or not smaller once re-saved)."""
    if ext not in SHRINKABLE:
        return None
    from PIL import Image, ImageOps
    with IMAGE_SLOTS:
        try:
            with Image.open(io.BytesIO(data)) as img:
                width, height = img.size
                if width * height > PHOTO_MAX_PIXELS:
                    return None
                if width * height <= PHOTO_MAX_AREA and len(data) <= PHOTO_SHRINK_BYTES:
                    return None
                target = photo_target(width, height)
                # A photo carrying EXIF or XMP (a phone's location) is always re-saved, even
                # when the JPEG comes out a little bigger: the docs promise the location goes.
                metadata = any(img.info.get(key) for key in ("exif", "xmp", "XML:com.adobe.xmp"))
                if img.format == "JPEG":
                    img.draft("RGB", target)  # decode at a reduced size, much less memory
                if img.getexif().get(0x0112) in (5, 6, 7, 8):  # shown turned by 90 degrees
                    target = target[::-1]
                img = ImageOps.exif_transpose(img)  # the photo stays upright without its EXIF
                transparent = (img.mode in ("RGBA", "LA", "P", "PA")
                               or "transparency" in img.info)
                if img.mode.startswith("I"):
                    # 16 bit grey: scale to 8 bits (a plain RGB conversion clips it to white).
                    img = img.convert("I").point(lambda v: v / 256).convert("L")
                elif transparent:
                    img = img.convert("RGBA")
                elif img.mode not in ("RGB", "L"):
                    img = img.convert("RGB")
                # Resize first, then flatten and convert the small image: less memory.
                img.thumbnail(target, Image.LANCZOS)
                if transparent and img.mode == "RGBA":
                    background = Image.new("RGB", img.size, "white")
                    background.paste(img, mask=img.getchannel("A"))
                    img = background
                elif img.mode != "RGB":
                    img = img.convert("RGB")
                out = io.BytesIO()
                # No EXIF or other metadata is written, so the location of the photo is gone.
                img.save(out, "JPEG", quality=PHOTO_QUALITY, optimize=True, progressive=True)
        except Exception as exc:  # noqa: BLE001 - a photo Pillow cannot handle is kept as is
            current_app.logger.warning("Photo kept unshrunk: %s", exc)
            return None
    smaller = out.getvalue()
    return smaller if metadata or len(smaller) < len(data) else None


# Characters Windows cannot have in a file name: the receipt must extract everywhere.
UNSAFE_NAME_CHARS = str.maketrans({c: "-" for c in '/\\:*?"<>|'})


def zip_member_name(name, ext):
    """The file name inside a receipt ZIP: the receipt's name, never a path."""
    name = name.translate(UNSAFE_NAME_CHARS).strip()
    if name in ("", ".", "..") or name.startswith("."):
        name = f"receipt.{ext}"
    if name.split(".")[0].strip().upper() in package.WINDOWS_RESERVED:
        name = "_" + name  # CON.pdf or nul.jpg cannot be extracted on Windows
    return name


def write_receipt_zip(path, member, data):
    """Write a one file ZIP to path through a temporary file of its own, so a crash, or two
    requests writing the same receipt, never leave a half written one. Deflate is used when it
    makes the file smaller, else the file is stored."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    os.close(fd)
    info = zipfile.ZipInfo(member, date_time=time.localtime()[:6])
    info.external_attr = 0o600 << 16
    try:
        for method in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED):
            info.compress_type = method
            with zipfile.ZipFile(tmp, "w") as zf:
                zf.writestr(info, data, compresslevel=6 if method == zipfile.ZIP_DEFLATED else None)
                written = zf.getinfo(member).compress_size
            if method == zipfile.ZIP_STORED or written < len(data):
                break
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return os.path.getsize(path)


def read_receipt(path):
    """(member name, bytes) of a stored receipt; legacy files (before 1.2.12) are plain."""
    if path.endswith(".zip"):
        with zipfile.ZipFile(path) as zf:
            info = zf.infolist()[0]
            return info.filename, zf.read(info)
    with open(path, "rb") as fh:
        return os.path.basename(path), fh.read()


def receipt_readable(path):
    """The stored receipt is there and, for a ZIP, not damaged (every CRC checked)."""
    if not os.path.isfile(path):
        return False
    if not path.endswith(".zip"):
        return True
    try:
        with zipfile.ZipFile(path) as zf:
            return bool(zf.infolist()) and zf.testzip() is None
    except package.RECEIPT_ERRORS:  # a damaged header too: listed as missing, never a 500
        return False


def doc_format(doc):
    """Extension of the file inside a stored receipt."""
    keys = doc.keys()
    return (doc["format"] if "format" in keys and doc["format"] else file_ext(doc["stored_name"]))


def stem(name):
    return name.rsplit(".", 1)[0] if "." in name else name


class QuotaExceeded(Exception):
    def __init__(self, left):
        super().__init__(left)
        self.left = left


class ReceiptsFull(Exception):
    """Too many receipts in the year or the account; the message says which."""


def receipts_full(conn, year_id):
    """The message to show when the year or the account holds as many receipts as allowed
    (RECEIPTS_YEAR_MAX, RECEIPTS_ACCOUNT_MAX), else None."""
    in_year = conn.execute("SELECT COUNT(*) FROM documents WHERE year_id = ?",
                           (year_id,)).fetchone()[0]
    if in_year >= RECEIPTS_YEAR_MAX:
        return (f"This year already holds {plural(RECEIPTS_YEAR_MAX, 'receipt')}, the most one "
                "year can hold. Delete receipts you no longer need to upload new ones.")
    in_account = conn.execute("SELECT COUNT(*) FROM documents WHERE user_id = ?",
                              (current_user.id,)).fetchone()[0]
    if in_account >= RECEIPTS_ACCOUNT_MAX:
        return (f"Your account already holds {plural(RECEIPTS_ACCOUNT_MAX, 'receipt')}, the "
                "most an account can hold. Delete receipts you no longer need to upload new ones.")
    return None


# ---------- Google Calendar (Settings, Calendar Integration) ----------

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GOOGLE_CALENDAR_LIST_URL = "https://www.googleapis.com/calendar/v3/users/me/calendarList"
# Only the list of calendars for now: what the chosen calendar is used for asks for its own
# permission when it ships (include_granted_scopes keeps this one).
GOOGLE_SCOPE = "https://www.googleapis.com/auth/calendar.calendarlist.readonly"
# The chosen calendar's events, read only, for the Google tab of the dashboard calendar. Not
# needed to connect: without it the tab asks to connect again.
GOOGLE_EVENTS_SCOPE = "https://www.googleapis.com/auth/calendar.events.readonly"
# Deleting a movement's event in Google Calendar (2.1.1): asked only the first time a delete
# needs it, never at connect (google_consent with want "write").
GOOGLE_WRITE_SCOPE = "https://www.googleapis.com/auth/calendar.events"
GOOGLE_EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/{}/events"
GOOGLE_EVENTS_PAGES = 10  # of 1000 events each (a page of 2500 could pass google_api's 1 MB)
GOOGLE_EVENTS_PAGE_SIZE = 1000
GOOGLE_TIMEOUT_SECONDS = 10
GOOGLE_STATE_SECONDS = 600  # from Connect to Google's answer
GOOGLE_CALENDARS_MAX = 250
GOOGLE_LIST_PAGES = 10  # of 250 calendars each, read before the list is cut
GOOGLE_NAME_MAX = 200
GOOGLE_COLOR = re.compile(r"#[0-9a-fA-F]{6}")


def google_calendar_on():
    """Calendar Integration works: config.env has the Google OAuth client (google_settings)."""
    return all(current_app.config.get(k) for k in GOOGLE_KEYS)


def google_redirect_uri():
    """Where Google sends people back, from APP_BASE_URL (never the request's Host): the same
    address must be listed in the OAuth client on Google Cloud."""
    return current_app.config["APP_BASE_URL"].rstrip("/") + "/settings/calendar/google/callback"


def google_api(method, url, data=None, token=None):
    """Call a Google endpoint (form encoded POST, or GET; Bearer token when given). The JSON
    answer ({} for an empty one), or None when Google refused (its error code in
    g.google_error, such as invalid_grant) or could not be reached (logged)."""
    body = urlencode(data).encode() if data is not None else None
    headers = {"User-Agent": "Nomad-Life", "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if has_request_context():
        g.google_error, g.google_status, g.google_reason = "", 0, ""
    where = url.split("?", 1)[0]  # never log the query
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=GOOGLE_TIMEOUT_SECONDS) as resp:
            raw = resp.read(1024 * 1024)
            answer = json.loads(raw.decode("utf-8", "replace")) if raw.strip() else {}
            return answer if isinstance(answer, dict) else None
    except urllib.error.HTTPError as exc:
        try:
            error = json.loads(exc.read(64 * 1024).decode("utf-8", "replace")).get("error")
        except (ValueError, AttributeError):
            error = ""
        exc.close()
        reason = ""
        if isinstance(error, dict):  # the Calendar API: {"error": {"errors": [{"reason"}], ...}}
            details = error.get("errors")
            if isinstance(details, list) and details and isinstance(details[0], dict):
                reason = details[0].get("reason") if isinstance(details[0].get("reason"), str) else ""
            error = error.get("status") or ""
        error = error if isinstance(error, str) else ""
        if has_request_context():
            g.google_error, g.google_status, g.google_reason = error, exc.code, reason
        current_app.logger.warning("Google %s %s refused with HTTP %s: %s", method, where,
                                   exc.code, error)
    except Exception as exc:  # noqa: BLE001 - offline, slow or changed service
        current_app.logger.error("Google %s %s failed: %s", method, where, exc)
    return None


def google_access_token(refresh_token):
    """A fresh access token for a stored refresh token, or None (g.google_error says why)."""
    cfg = current_app.config
    answer = google_api("POST", GOOGLE_TOKEN_URL, {
        "client_id": cfg["GOOGLE_CLIENT_ID"], "client_secret": cfg["GOOGLE_CLIENT_SECRET"],
        "refresh_token": refresh_token, "grant_type": "refresh_token"})
    token = answer.get("access_token") if answer else None
    return token if isinstance(token, str) and token else None


def google_revoke(refresh_token):
    """Remove Nomad Life's access from the Google account (best effort: logged when it fails;
    the person can still remove it in their Google account)."""
    if refresh_token:
        google_api("POST", GOOGLE_REVOKE_URL, {"token": refresh_token})


def google_calendars(access_token, keep=None):
    """The calendars the Google account may edit (owner or writer: the ones stays can be added
    to later), primary first, then by name: [{id, name, color, primary}], or None when Google
    did not answer."""
    found, page, seen = [], None, set()
    for _page in range(GOOGLE_LIST_PAGES):  # bounded: Google could keep sending a token
        params = {"minAccessRole": "writer", "maxResults": 250, "prettyPrint": "false",
                  "fields": "items(id,summary,summaryOverride,primary,backgroundColor),"
                            "nextPageToken"}
        if page:
            params["pageToken"] = page
        answer = google_api("GET", f"{GOOGLE_CALENDAR_LIST_URL}?{urlencode(params)}",
                            token=access_token)
        if answer is None or not isinstance(answer.get("items", []), list):
            return None
        for item in answer.get("items", []):
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) \
                    or not item["id"] or len(item["id"]) > 1024:
                continue
            name = ""
            for key in ("summaryOverride", "summary"):
                if isinstance(item.get(key), str) and clean_name(item[key]):
                    name = clean_name(item[key])[:GOOGLE_NAME_MAX]
                    break
            color = item.get("backgroundColor")
            found.append({"id": item["id"], "name": name or item["id"][:GOOGLE_NAME_MAX],
                          "color": color.lower() if isinstance(color, str)
                          and GOOGLE_COLOR.fullmatch(color) else "",
                          "primary": item.get("primary") is True})
        page = answer.get("nextPageToken")
        if not isinstance(page, str) or not page or page in seen:
            break
        seen.add(page)
    # Sorted before the cut, so the primary calendar (the Google address) is always kept; so
    # is the calendar already chosen.
    found.sort(key=lambda c: (not c["primary"], db.sort_fold(c["name"]), c["id"]))
    kept = found[:GOOGLE_CALENDARS_MAX]
    if keep and keep not in {c["id"] for c in kept}:
        kept += [c for c in found if c["id"] == keep][:1]
    return kept


def google_account(calendars):
    """The Google address: the primary calendar's id."""
    return next((c["id"] for c in calendars if c["primary"]), "")


def calendar_link(user_id):
    """The account's Google Calendar connection, or None: its row as a dict with the calendars
    decoded."""
    row = db.query("SELECT * FROM calendar_links WHERE user_id = ?", (user_id,), one=True)
    if not row:
        return None
    link = dict(row)
    link["calendars"] = decoded_calendars(row["calendars"])
    return link


def decoded_calendars(text):
    """The stored JSON list of calendars, [] when it cannot be read."""
    try:
        calendars = json.loads(text)
    except ValueError:
        return []
    return [c for c in calendars if isinstance(c, dict) and isinstance(c.get("id"), str)] \
        if isinstance(calendars, list) else []


def grant_in_use(account):
    """Another Nomad Life account (or this one, connected again) still uses this Google
    account's access. Google keeps one grant per Google account and app: revoking any of its
    tokens would cut every connection to that Google account."""
    return bool(account) and db.query("SELECT 1 FROM calendar_links WHERE account = ? LIMIT 1",
                                      (account,), one=True) is not None


def calendar_events_ok(link):
    """The connection may read the chosen calendar's events (granted since 1.12.13)."""
    return GOOGLE_EVENTS_SCOPE in (link.get("scopes") or "").split()


def calendar_write_ok(link):
    """The connection may change the calendar's events: delete a movement's event (2.1.1)."""
    return GOOGLE_WRITE_SCOPE in (link.get("scopes") or "").split()


def google_delete_calendar(year_row, link):
    """The calendar ({id, name}) a year's movements were synced with, when Nomad Life can
    delete their events there: the connection works and the calendar is still one the
    account may edit (event ids belong to their calendar). Else None."""
    calendar = year_row["sync_calendar"]
    if not link or link["broken"] or not calendar:
        return None
    return next(({"id": c["id"], "name": c["name"]} for c in link["calendars"]
                 if c["id"] == calendar), None)


def google_delete_target(m, year_row, link):
    """The calendar id holding a movement's event, when Nomad Life can delete that event:
    the movement came from an event that is still there (not sync_missing), and see
    google_delete_calendar. Else None."""
    if not m["google_event_id"] or m["sync_missing"]:
        return None
    found = google_delete_calendar(year_row, link)
    return found["id"] if found else None


def google_delete_event(link, calendar_id, m, year):
    """Delete a movement's event in Google Calendar, only while that event still is the
    movement's stay: read first, since it may have been changed in Google after its year
    left AUTO (or since the last sync), and deleting another trip is not what was asked.
    "ok" (deleted), "gone" (no longer in Google Calendar), "changed" (now another place or
    other dates: kept), "scope" (Google refused: the edit permission was taken back),
    "broken" (the access was removed) or "error" (Google did not answer)."""
    token = google_access_token(link["refresh_token"])
    if not token:
        return "broken" if g.get("google_error") == "invalid_grant" else "error"
    event_id = m["google_event_id"]
    url = f"{GOOGLE_EVENTS_URL.format(quote(calendar_id, safe=''))}/{quote(event_id, safe='')}"

    def refused():
        status = g.get("google_status")
        if status in (404, 410):
            return "gone"  # deleted in Google Calendar meanwhile
        return "scope" if status in (401, 403) else "error"

    item = google_api("GET", f"{url}?{urlencode({'fields': 'id,summary,status,start,end'})}",
                      token=token)
    if item is None:
        return refused()
    if item.get("status") == "cancelled":
        return "gone"
    start, end = _event_day(item.get("start")), _event_day(item.get("end"), end=True)
    title = clean_name(item["summary"]) if isinstance(item.get("summary"), str) else ""
    now = sync_events(year, [{"gid": event_id, "title": title,
                              "start_date": start.isoformat() if start else "",
                              "end_date": max(end, start).isoformat() if start and end else ""}]) \
        if start and end else []
    if not now or not _place_fits(m, now[0]) or m["start_date"] != now[0]["start_date"] \
            or m["end_date"] != now[0]["end_date"]:
        return "changed"
    if google_api("DELETE", url, token=token) is not None:
        return "ok"
    return refused()


def google_consent(scope, back=None, want=None, login_hint=None, prompt="consent select_account",
                   tick=False):
    """Send the person to Google's consent page (OAuth with PKCE). The state, the verifier,
    who asked, where to come back and what for (want: "write" asks only to delete events,
    for the connected Google account; tick: the delete came from MANUAL's box, which must be
    ticked again) are kept in the session until Google sends them back."""
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    session["gcal"] = {"state": state, "verifier": verifier, "uid": current_user.id,
                       "fp": current_user.fingerprint, "t": int(time.time()), "back": back,
                       "want": want, "tick": bool(tick)}
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    params = {"client_id": current_app.config["GOOGLE_CLIENT_ID"],
              "redirect_uri": google_redirect_uri(), "response_type": "code",
              "scope": scope, "access_type": "offline",
              # consent every time, so Google always hands over a refresh token
              "prompt": prompt, "include_granted_scopes": "true", "state": state,
              "code_challenge": challenge, "code_challenge_method": "S256"}
    if login_hint:
        params["login_hint"] = login_hint
    return redirect(f"{GOOGLE_AUTH_URL}?{urlencode(params)}", 303)


def google_calendar_web_url(link, year):
    """The chosen calendar in Google Calendar on the web, on the year's view, in the connected
    Google account (authuser) whatever account the browser opens first."""
    params = {"cid": link["calendar_id"]}
    if link.get("account"):
        params["authuser"] = link["account"]
    return f"https://calendar.google.com/calendar/r/year/{year}/1/1?{urlencode(params)}"


def calendar_choice():
    """The calendar tab a dashboard link asks for (?cal=local or ?cal=google), else None."""
    cal = request.args.get("cal")
    return cal if cal in ("local", "google") else None


def calendar_tabs_on(link):
    """The dashboard calendar shows the Nomad Life and Google Calendar tabs: the server has
    the Google client, and the account's connection works and has a calendar chosen."""
    return bool(google_calendar_on() and link and not link["broken"] and link["calendar_id"])


def _event_day(value, end=False):
    """The day of a Google event's start or end: {"date": ...} for an all-day event (the end
    is exclusive), {"dateTime": ...} for a timed one (its own date; an end at 00:00 belongs to
    the day before). None when it cannot be read."""
    if not isinstance(value, dict):
        return None
    if isinstance(value.get("date"), str):
        day = parse_date(value["date"][:10])
        return day - timedelta(days=1) if day and end else day
    stamp = value.get("dateTime")
    if not isinstance(stamp, str):
        return None
    day = parse_date(stamp[:10])
    if day and end and stamp[11:19] == "00:00:00":
        day -= timedelta(days=1)
    return day


def _invite_answer(item):
    """The owner's answer to an invitation, when it is not an acceptance: "declined" or
    "needsAction", else "" (their own event, a calendar without guests, accepted, maybe)."""
    for guest in item.get("attendees") or ():
        if isinstance(guest, dict) and guest.get("self") is True:
            answer = guest.get("responseStatus")
            return answer if answer in ("declined", "needsAction") else ""
    return ""


def google_events(access_token, calendar_id, year):
    """The chosen calendar's events of the year: ({"stays": [{id, title, start_date, end_date}],
    "truncated": bool}), the dates real (google_year_calendar clips them to the year), or None
    when Google did not answer (g.google_status says why). The window reaches a day past each
    end of the year, so no time zone loses its first or last day. truncated: more events than
    GOOGLE_EVENTS_PAGES pages, the rest left out."""
    first, last = date(year, 1, 1), date(year, 12, 31)
    url = GOOGLE_EVENTS_URL.format(quote(calendar_id, safe=""))
    params = {"singleEvents": "true", "orderBy": "startTime", "prettyPrint": "false",
              "maxResults": GOOGLE_EVENTS_PAGE_SIZE,
              "timeMin": f"{first - timedelta(days=1)}T00:00:00Z",
              "timeMax": f"{last + timedelta(days=2)}T00:00:00Z",
              # attendees: only the answer of this calendar's owner ("self"); maxAttendees 1
              # returns just that entry for an event with a long guest list.
              "maxAttendees": 1,
              "fields": "items(id,summary,status,start,end,attendees(self,responseStatus)),"
                        "nextPageToken"}
    stays, seen, truncated = [], set(), False
    for n in range(GOOGLE_EVENTS_PAGES):
        answer = google_api("GET", f"{url}?{urlencode(params)}", token=access_token)
        if answer is None or not isinstance(answer.get("items", []), list):
            return None
        for item in answer.get("items", []):
            if not isinstance(item, dict) or item.get("status") == "cancelled":
                continue
            start, end = _event_day(item.get("start")), _event_day(item.get("end"), end=True)
            if not start or not end:
                continue
            end = max(end, start)  # an end before its start: a one day event
            if start > last or end < first:
                continue  # outside the year
            title = clean_name(item["summary"]) if isinstance(item.get("summary"), str) else ""
            # The real dates: which event a shared day goes to depends on when each one
            # started, also before the year (google_year_calendar clips them to the year).
            gid = item.get("id")
            stays.append({"id": len(stays) + 1, "title": title[:GOOGLE_NAME_MAX] or "(No title)",
                          "start_date": start.isoformat(), "end_date": end.isoformat(),
                          # Google's own id (each instance of a repeating event has one): the
                          # AUTO sync links a movement to it.
                          # (never cut: two long ids would become one)
                          "gid": gid if isinstance(gid, str) and len(gid) <= GOOGLE_NAME_MAX
                          else "",
                          # "declined" or "needsAction": an invitation the owner turned down
                          # or never answered (the sync leaves these out, see sync_events).
                          "invite": _invite_answer(item)})
        page = answer.get("nextPageToken")
        if not isinstance(page, str) or not page or page in seen:
            break
        if n == GOOGLE_EVENTS_PAGES - 1:
            truncated = True  # Google has more: say so instead of showing "No event"
            break
        seen.add(page)
        params["pageToken"] = page
    return {"stays": stays, "truncated": truncated}


def google_year_calendar(year, stays, palette=None, places=None, chosen=None, base=""):
    """The Google tab of the dashboard calendar, in the shape of year_calendar(): each day in
    the color of the event it belongs to (the same rule as stays: a shared day goes to the
    event that started later, then the shorter one), one color per title. palette
    (calendar_palette()): an event named after a country (Thailand, TH) or a city of the
    year's movements (Bangkok) takes that country's Nomad Life color; others take colors no
    country of the year uses. places (calendar_places()): the country of each city of the
    year's movements, for the flag in the tooltip of an event named after that city.
    chosen (country_colors()): the colors picked in this tab's legend, which drive both tabs.
    Each legend entry names what its picker saves: the country of an event named after a
    country or after a city of the stays (so the Nomad Life tab takes the color), else the
    event's own title (its color shows here only). base: the year's base country, whose event
    leads the legend as on the Nomad Life tab; then the most days first."""
    # assign_days() on the year's part of each event, in the order of the real dates (an event
    # that began in December still started before one that began on January 1).
    first, last = date(year, 1, 1), date(year, 12, 31)
    owner = {}
    for s in stay_order(stays):
        d = max(parse_date(s["start_date"]), first)
        end = min(parse_date(s["end_date"]), last)
        while d <= end:
            owner[d] = s["id"]
            d += timedelta(days=1)
    by_id = {s["id"]: s for s in stays}
    counts, names = {}, {}
    for sid in owner.values():
        key = db.search_fold(by_id[sid]["title"])
        counts[key] = counts.get(key, 0) + 1
        names.setdefault(key, by_id[sid]["title"])
    palette, places, chosen = palette or {}, places or {}, chosen or {}
    saved = {}
    for k in counts:
        title = names[k]
        country = normalize_country(title)
        place = event_place(title)
        if place:
            saved[k] = place[1]  # Italy, IT, Rome, Italy (the titles AUTO reads)
        elif COUNTRY_CODES.get(country):
            saved[k] = country
        elif fold(title) in places:
            saved[k] = places[fold(title)]  # Bangkok: Thailand
        elif fold(country) in palette:
            saved[k] = country  # a free-text country of the stays (Atlantis)
        else:
            saved[k] = clean_place(title)  # Dentist: its own color, in this tab only
    base_key = fold(normalize_country(base)) if base else None
    order = sorted(counts, key=lambda k: (fold(saved[k]) != base_key, -counts[k],
                                          db.sort_fold(names[k])))
    used = set(palette.values()) | set(chosen.values())
    spare = [c for c in CALENDAR_PALETTE[1:] if c not in used] or list(CALENDAR_PALETTE[1:])
    colors, flags, n = {}, {}, 0
    for k in order:
        title = names[k]
        country = normalize_country(title)
        color = (chosen.get(fold(saved[k])) or palette.get(fold(saved[k]))
                 or palette.get(fold(country))
                 or palette.get(fold(title)))
        if not color:
            color, n = spare[n % len(spare)], n + 1
        colors[k] = color
        # The tooltip's flag, as on the Nomad Life tab: an event named after a country (Italy,
        # IT), or after a city of the year's stays (Bangkok).
        flags[k] = (country_flag(title) or country_flag(places.get(fold(title)))
                    or country_flag(saved[k]))
    legend = []
    for k in order:
        name = saved[k]
        legend.append({"country": names[k], "days": counts[k], "is_base": False,
                       "color": colors[k], "key": fold(name),
                       # What the picker saves (none for a title too long to be a place).
                       "name": name if name and len(name) <= PLACE_MAX else "",
                       "label": names[k] if fold(name) == fold(names[k]) or event_place(names[k])
                       else f"{names[k]} ({name})"})
    today, months, none = user_today(), [], 0
    for month in range(1, 13):
        start = date(year, month, 1)
        days, d = [], start
        while d.month == month:
            sid = owner.get(d)
            if sid is not None:
                key = db.search_fold(by_id[sid]["title"])
                color, where, flag, c_key = colors[key], names[key], flags[key], fold(saved[key])
            else:
                color, where, flag, c_key = "cal-none", "no event", "", ""
                none += 1
            days.append({"day": d.day, "iso": d.isoformat(), "color": color, "where": where,
                         "key": c_key,
                         "title": f"{d:%a} {d.day} {d:%b} {year}: {where}",
                         "tip": f"{d:%a} {d.day} {d:%b} {year} " + (f"{flag} " if flag else "")
                                + where,
                         "today": d == today})
            d += timedelta(days=1)
        months.append({"name": f"{start:%B}", "blanks": start.weekday(), "days": days})
    return {"months": months, "legend": legend, "not_logged": none}


# 403 reasons that mean "slow down", not "no access".
GOOGLE_RATE_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded",
                       "dailyLimitExceeded"}

# The Google tab's events, kept a short while per account, year and calendar: a reload or a
# second click does not wait on Google again, and one person cannot spend the app's Google
# quota by repeating it. Per process; never written anywhere.
GOOGLE_EVENTS_CACHE_SECONDS = 60
# Refresh Calendar reads Google again, unless the last read is younger than this: repeated
# clicks cannot spend the app's Google quota.
GOOGLE_REFRESH_MIN_SECONDS = 10
GOOGLE_EVENTS_CACHE_MAX = 500
GOOGLE_EVENTS_CACHE_EVENTS = 50000  # events held in all, so memory stays bounded
_events_cache = {}
_events_cache_lock = threading.Lock()


def cached_events(link, year, max_age=None):
    """(cache key, the cached events or None). max_age: how old a cached read may be, in
    seconds (GOOGLE_EVENTS_CACHE_SECONDS by default; a refresh asks for a newer one)."""
    key = (link["user_id"], year, link["calendar_id"],
           hashlib.sha256(link["refresh_token"].encode()).hexdigest())
    now = time.monotonic()
    limit = GOOGLE_EVENTS_CACHE_SECONDS if max_age is None else max_age
    with _events_cache_lock:
        hit = _events_cache.get(key)
        if hit and now - hit[0] < limit:
            return key, hit[1]
    return key, None


def remember_events(key, events):
    size = len(events["stays"])
    if size > GOOGLE_EVENTS_CACHE_EVENTS:
        return  # too big to keep: read again next time
    now = time.monotonic()
    with _events_cache_lock:
        for k in [k for k, v in _events_cache.items()
                  if now - v[0] >= GOOGLE_EVENTS_CACHE_SECONDS]:
            del _events_cache[k]
        held = sum(len(v[1]["stays"]) for v in _events_cache.values())
        if len(_events_cache) >= GOOGLE_EVENTS_CACHE_MAX or held + size > GOOGLE_EVENTS_CACHE_EVENTS:
            _events_cache.clear()
        _events_cache[key] = (now, events)


_events_failures = {}  # cache key: when Google last failed to answer for it


def forget_events(user_id):
    """Drop this process's cached reads of an account's calendars (an event just deleted)."""
    with _events_cache_lock:
        for k in [k for k in _events_cache if k[0] == user_id]:
            del _events_cache[k]


def note_failure(key):
    with _events_cache_lock:
        if len(_events_failures) >= GOOGLE_EVENTS_CACHE_MAX:
            _events_failures.clear()
        _events_failures[key] = time.monotonic()


def recently_failed(key, window=None):
    """Google failed for this calendar and year within window seconds
    (GOOGLE_REFRESH_MIN_SECONDS by default): no new call, so retries and refreshes cannot
    hammer it while it asks the app to slow down."""
    with _events_cache_lock:
        at = _events_failures.get(key)
    return at is not None and time.monotonic() - at < (window or GOOGLE_REFRESH_MIN_SECONDS)


def google_year_events(user_id, year, fresh=False, backoff=None):
    """The chosen Google calendar's events of a year, for the Google tab and the AUTO sync:
    {"state": "ok" | "scope" | "broken" | "gone" | "error" | "server_off" | "unchosen" |
    "off", "link": ..., "events": {"stays", "truncated"} (state ok), "refresh_failed": bool}.
    The events are read from Google (kept a minute, never stored); fresh: the Refresh
    Calendar button, which reads them again unless the last read is a few seconds old.
    backoff: how long a failure waits before Google is called again (the dashboard of an AUTO
    year waits a minute, since the page itself waits on Google)."""
    link = calendar_link(user_id)
    if not google_calendar_on():
        return {"state": "server_off", "link": link}
    if not link:
        return {"state": "off", "link": link}
    if link["broken"]:
        return {"state": "broken", "link": link}
    if not link["calendar_id"]:
        return {"state": "unchosen", "link": link}
    if not calendar_events_ok(link):
        return {"state": "scope", "link": link}
    key, events = cached_events(link, year,
                                max_age=GOOGLE_REFRESH_MIN_SECONDS if fresh else None)
    if events is not None:
        return {"state": "ok", "link": link, "events": events}

    def failed(called=True):
        """Google did not answer: a refresh keeps the read it has (the minute's copy) and
        says so, instead of replacing the calendar on screen with an error. called: a real
        call failed (only that starts the wait, or each click would make it longer)."""
        if called:
            note_failure(key)
        if fresh:
            _key, kept = cached_events(link, year)
            if kept is not None:
                return {"state": "ok", "link": link, "events": kept, "refresh_failed": True}
        return {"state": "error", "link": link}

    if recently_failed(key, backoff):
        return failed(called=False)  # failed seconds ago: no new call (rate limits, quota)
    token = google_access_token(link["refresh_token"])
    if token is None and g.get("google_error") == "invalid_grant":
        lose_calendar(user_id, broken_token=link["refresh_token"])
        return {"state": "broken", "link": link}
    events = google_events(token, link["calendar_id"], year) if token else None
    if events is None:
        status, reason = g.get("google_status", 0), g.get("google_reason", "")
        if token and reason == "insufficientPermissions":
            note_failure(key)  # not asked again at once
            lose_calendar(user_id)
            return {"state": "scope", "link": link}  # the events permission was taken back
        if token and (status == 404 or (status == 403 and reason not in GOOGLE_RATE_REASONS)):
            note_failure(key)
            lose_calendar(user_id)
            return {"state": "gone", "link": link}  # deleted, or no longer shared with them
        return failed()
    events["read_at"] = time.time()  # wall clock: the same in every server process
    remember_events(key, events)
    return {"state": "ok", "link": link, "events": events}


def lose_calendar(user_id, broken_token=None):
    """Google says the chosen calendar can no longer be read (the access removed: broken_token
    is then marked broken; the calendar deleted or unshared; the events permission taken
    back): every AUTO year of the account goes back to MANUAL at once (end_auto_years()),
    also those not open now. Skipped when the database is busy: auto_sync() falls back on
    the next view of each year."""
    try:
        with db.transaction() as conn:
            if broken_token is not None:
                conn.execute("UPDATE calendar_links SET broken = 1 WHERE user_id = ? AND "
                             "refresh_token = ?", (user_id, broken_token))
            end_auto_years(conn, user_id)
    except sqlite3.OperationalError as exc:
        if "locked" not in str(exc) and "busy" not in str(exc):
            raise
        current_app.logger.warning("Skipped while the database was busy: %s", exc)


def google_calendar_view(user_id, year, fresh=False, palette=None, places=None, chosen=None,
                         base="", read=None):
    """What the Google tab shows for a year: google_year_events() (or read, when the caller
    already has it) with "calendar" and "truncated" added when the events could be read."""
    view = dict(read or google_year_events(user_id, year, fresh))
    events = view.pop("events", None)
    if view["state"] == "ok":
        view["truncated"] = events["truncated"]
        view["calendar"] = google_year_calendar(year, events["stays"], palette, places, chosen,
                                                base)
    return view


# ---------- AUTO movements: the year's movements synced from Google Calendar (2.0.0) ----------
#
# A year is "manual" (movements are typed) or "auto": its movements come from the connected
# Google calendar, which wins any difference. Only events named after a place count: a country
# ("Italy", "IT") or "City, Country" ("Rome, Italy"). A synced movement keeps its notes and
# receipts; when its event is gone it is deleted, or kept and flagged (sync_missing) when it
# has receipts. Turning a year to AUTO first shows the differences (sync_review), where each
# one can be ticked or not.

SYNC_MODES = ("manual", "auto")


# States and provinces written after a city ("Chicago, IL", "Austin, Texas", "Sydney, NSW"):
# the country they belong to. A code that is also a country's (IL is Israel, CA Canada, GA
# Gabon) is ambiguous after a city, so such a title is left out rather than guessed.
US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa",
    "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi",
    "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire",
    "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
    "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
    "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee",
    "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia"}
CA_PROVINCES = {
    "AB": "Alberta", "BC": "British Columbia", "MB": "Manitoba", "NB": "New Brunswick",
    "NL": "Newfoundland and Labrador", "NS": "Nova Scotia", "NT": "Northwest Territories",
    "NU": "Nunavut", "ON": "Ontario", "PE": "Prince Edward Island", "QC": "Quebec",
    "SK": "Saskatchewan", "YT": "Yukon"}
AU_STATES = {
    "NSW": "New South Wales", "VIC": "Victoria", "QLD": "Queensland", "SA": "South Australia",
    "WA": "Western Australia", "TAS": "Tasmania", "NT": "Northern Territory",
    "ACT": "Australian Capital Territory"}
# The US Georgia's cities, the one state named like a country ("Tbilisi, Georgia" is the
# country).
GEORGIA_US_CITIES = {"atlanta", "savannah", "augusta", "macon", "columbus", "athens"}


def _region_countries(part):
    """The countries a state or province after a city can belong to: by code (in capitals)
    or by name."""
    found = set()
    for country, regions in (("United States", US_STATES), ("Canada", CA_PROVINCES),
                             ("Australia", AU_STATES)):
        if part in regions or fold(part) in {fold(name) for name in regions.values()}:
            found.add(country)
    return found


def event_place(title):
    """(city, country) of a Google event named after a place, else None: a country by name or
    ISO code ("Italy", "IT"; a code of two or three letters only in capitals, so an event
    called "No" or "In" is not Norway or India), "City, Country" ("Rome, Italy"), or a city and
    its US state, Canadian province or Australian state ("Chicago, Illinois", "Toronto, ON").
    After a city, a code that is both a country's and a state's ("Chicago, IL": Israel or
    Illinois) is not guessed: the event is left out."""
    text = clean_place(title or "")
    if not text or len(text) > 2 * PLACE_MAX:
        return None

    def country_of(part):
        part = clean_place(part)
        if len(part) <= 3 and not part.isupper():
            return None
        country = normalize_country(part)
        return country if COUNTRY_CODES.get(country) else None

    country = country_of(text)
    if country:
        return "", country
    if "," in text:
        city, _, tail = text.rpartition(",")
        city, tail = clean_place(city), clean_place(tail)
        if not city or len(city) > PLACE_MAX:
            return None
        country = country_of(tail)
        if fold(tail) == "georgia" and fold(city) in GEORGIA_US_CITIES:
            return city, "United States"  # Atlanta, Georgia
        if fold(tail) == "georgia":
            return city, "Georgia"
        regions = _region_countries(tail) if (len(tail) > 3 or tail.isupper()) else set()
        if country and regions and len(tail) <= 3:
            return None  # a code of a country and of a state: ambiguous
        if country:
            return city, country
        if len(regions) == 1:
            return city, regions.pop()
    return None


def sync_events(year, stays):
    """The place events of a year as movements to be: [{gid, title, city, country,
    start_date, end_date}], their days clipped to the year, oldest first. Events without an
    id (none from Google) are left out."""
    first, last = date(year, 1, 1), date(year, 12, 31)
    found, seen = [], set()
    for s in stays:
        if s.get("invite"):
            # Anyone who knows the address can send an invitation, and Google adds it to the
            # calendar: a stay the owner declined or never answered must not become a
            # movement that takes days from a real one.
            continue
        place = event_place(s["title"])
        if not place or not s.get("gid") or s["gid"] in seen:
            continue  # an id read twice (pages shifting while Google is read): the first
        seen.add(s["gid"])
        start = max(parse_date(s["start_date"]), first)
        end = min(parse_date(s["end_date"]), last)
        if end < start:
            continue
        found.append({"gid": s["gid"], "title": s["title"], "city": place[0], "country": place[1],
                      "start_date": start.isoformat(), "end_date": end.isoformat()})
    found.sort(key=lambda e: (e["start_date"], e["end_date"], e["gid"]))
    return found


# Most comparisons the review makes between typed movements and events that only share days.
SYNC_MATCH_PAIRS = 300_000


def _place_fits(m, e):
    """The movement already has its event's place: the same country, and the event's city
    when it names one. An event named after a country alone ("Italy") leaves the city to
    the movement: one typed here (2.1.1) stays in Nomad Life, never written to Google."""
    return fold(normalize_country(m["country"])) == fold(e["country"]) and \
        (not e["city"] or fold(m["city"] or "") == fold(e["city"]))


def sync_city(m, e):
    """(city, city_from_event) a movement gets from its event: the event's city when it names
    one, else the movement's own city while the country stays (else none: it was the other
    country's)."""
    if e["city"]:
        return e["city"], 1
    if m and fold(normalize_country(m["country"])) == fold(e["country"]):
        return m["city"] or "", 0
    return "", 0


def sync_changes(movements, receipts, events, reviewing=False, complete=True):
    """What syncing would change: a list of {key, kind, movement, event, receipts, default,
    listed}. kind: "add" (an event without a movement), "edit" (a movement takes its event's
    place and dates), "delete", "link" (a typed movement that already matches an event),
    "flag"/"unflag" (sync_missing, never listed). receipts: {movement id: count}.
    reviewing: turning the year to AUTO, so typed movements are matched to the events too
    (else they are left alone: the review already decided about them). complete: False when
    Google had more events than were read (truncated): then nothing is removed or flagged,
    since a movement's event may only be among those not read."""
    by_gid = {e["gid"]: e for e in events}
    changes, used = [], set()

    def change(kind, key, m=None, e=None, default=True, listed=True):
        # after: the place and days the movement will have (the review's "becomes").
        after = dict(e, city=sync_city(m, e)[0]) if e else None
        changes.append({"key": key, "kind": kind, "movement": m, "event": e, "after": after,
                        "receipts": receipts.get(m["id"], 0) if m else 0,
                        "default": default, "listed": listed})

    typed = []
    for m in movements:
        gid = m["google_event_id"]
        if not gid:
            typed.append(m)
            continue
        e = by_gid.get(gid)
        if e is None or gid in used:
            if not complete:
                continue
            if reviewing:
                # Another calendar, or the event made again under a new id: the review matches
                # it like a typed movement (keeping its notes and receipts), else lists it.
                typed.append(m)
                continue
            if receipts.get(m["id"]):
                if not m["sync_missing"]:
                    change("flag", f"flag:{m['id']}", m, listed=False)
            else:
                change("delete", f"del:{m['id']}", m)
            continue
        used.add(gid)
        if m["sync_missing"]:
            change("unflag", f"unflag:{m['id']}", m, e, listed=False)
        if (not _place_fits(m, e) or m["start_date"] != e["start_date"]
                or m["end_date"] != e["end_date"]):
            change("edit", f"edit:{m['id']}:{gid}", m, e)
        elif m["city_from_event"] != sync_city(m, e)[1]:
            # The event now names the movement's own city ("Rome, Italy": locked), or no
            # longer names one ("Italy": the city stays, now yours to change). Never listed.
            change("city", f"city:{m['id']}", m, e, listed=False)
    if reviewing:
        free = [e for e in events if e["gid"] not in used]

        def same_days(m, e):
            return m["start_date"] == e["start_date"] and m["end_date"] == e["end_date"]

        # Typed movements are matched to the free events, the closest match first: the same
        # place and days, the same country and days, the same place on shared days, the same
        # country on shared days (then the event sharing the most days), so a shifted travel
        # day never swaps two stays. The keys are worked out once (fold() is slow), the passes
        # on the same days look their events up, and the passes on shared days stop after
        # SYNC_MATCH_PAIRS comparisons: a year with a thousand stays against ten thousand
        # events held the database write lock for a minute (a real year is nowhere near).
        def day(value):
            d = parse_date(value)
            return d.toordinal() if d else 0

        def mkey(m):  # country, city, first day, last day
            return (fold(normalize_country(m["country"])), fold(m["city"] or ""),
                    day(m["start_date"]), day(m["end_date"]))

        def ekey(e):  # city None: the event names a country alone
            return (fold(e["country"]), fold(e["city"]) if e["city"] else None,
                    day(e["start_date"]), day(e["end_date"]))

        def fits(mk, ek):  # _place_fits on keys
            return mk[0] == ek[0] and (ek[1] is None or mk[1] == ek[1])

        def shared(mk, ek):
            """Days the movement and the event have in common (0: none)."""
            return max(min(mk[3], ek[3]) - max(mk[2], ek[2]) + 1, 0)

        free_keys = {e["gid"]: ekey(e) for e in free}
        by_country, by_days = {}, {}  # events in their order, by country / by country and days
        for pos, e in enumerate(free):
            k = free_keys[e["gid"]]
            by_country.setdefault(k[0], []).append(e)
            by_days.setdefault((k[0], k[2], k[3]), []).append((pos, e))
        typed_keys = {m["id"]: mkey(m) for m in typed}
        matched = {}

        def take(m, e):
            used.add(e["gid"])
            matched[m["id"]] = e

        def first_unused(options, accept=lambda ek: True):
            return next(((pos, e) for pos, e in options if e["gid"] not in used
                         and accept(free_keys[e["gid"]])), None)

        for same_place in (True, False):  # the same days: the place, then the country
            for m in typed:
                if m["id"] in matched:
                    continue
                mk = typed_keys[m["id"]]
                days = (mk[0], mk[2], mk[3])
                # All of them share the same days, so the first in the events' order wins.
                found = first_unused(by_days.get(days, ()),
                                     (lambda ek: fits(mk, ek)) if same_place else
                                     (lambda ek: True))
                if found:
                    take(m, found[1])
        budget = SYNC_MATCH_PAIRS
        for same_place in (True, False):  # shared days: the place, then the country
            for m in typed:
                if m["id"] in matched:
                    continue
                mk = typed_keys[m["id"]]
                best, best_days = None, 0
                for e in by_country.get(mk[0], ()):
                    if budget <= 0:
                        break
                    budget -= 1
                    if e["gid"] in used:
                        continue
                    ek = free_keys[e["gid"]]
                    if same_place and not fits(mk, ek):
                        continue
                    n = shared(mk, ek)
                    if n > best_days:  # the first of the most shared days, as max() gave
                        best, best_days = e, n
                if best:
                    take(m, best)
        for m in typed:
            e = matched.get(m["id"])
            if e is None:
                if complete:
                    change("delete", f"del:{m['id']}", m, default=not receipts.get(m["id"]))
            elif _place_fits(m, e) and same_days(m, e):
                change("link", f"link:{m['id']}:{e['gid']}", m, e)
            else:
                change("edit", f"edit:{m['id']}:{e['gid']}", m, e)
    for e in events:
        if e["gid"] not in used:
            change("add", f"add:{e['gid']}", e=e)
    return changes


def sync_plan_hash(changes):
    """A fingerprint of the listed changes and what they write, so a review applied after
    Google Calendar changed is shown again instead."""
    parts = []
    for c in changes:
        if c["listed"]:
            # The event and the movement as shown, its receipts too: a receipt added to a
            # movement while the review is open must not be deleted with it unseen.
            e, m = c["event"] or {}, c["movement"]
            parts.append("|".join([c["key"], e.get("city", ""), e.get("country", ""),
                                   e.get("start_date", ""), e.get("end_date", ""),
                                   str(c["receipts"])] + ([m["city"], m["country"], m["start_date"],
                                                          m["end_date"]] if m else [])))
    return hashlib.sha256("\n".join(sorted(parts)).encode()).hexdigest()[:20]


class SyncChanged(Exception):
    """The review no longer matches the year or Google Calendar: show it again."""


class YearGone(SyncChanged):
    """The year was deleted meanwhile (another tab): there is nothing to review."""


def year_sync_rows(conn, year_id):
    movements = conn.execute("SELECT * FROM movements WHERE year_id = ? ORDER BY id",
                             (year_id,)).fetchall()
    receipts = {r[0]: r[1] for r in conn.execute(
        "SELECT movement_id, COUNT(*) FROM documents WHERE year_id = ? AND movement_id IS NOT "
        "NULL GROUP BY movement_id", (year_id,))}
    return movements, receipts


def apply_sync(year_id, events, keys=None, reviewing=False, expect=None, complete=True,
               calendar=None, read_at=0.0):
    """Sync a year's movements with the events, under one write lock: the movements are read
    again there, so what is written always fits what is stored. keys: the changes to apply
    (None: all of them, AUTO's own sync); flags always apply. reviewing: turning the year to
    AUTO, which also sets the mode; expect: the review's sync_plan_hash, which must still hold
    (else SyncChanged). Returns {"added", "changed", "removed", "left_out"} and removes the
    deleted movements' receipt files after the lock. complete: see sync_changes; calendar:
    the Google calendar a review turns AUTO with (years.sync_calendar); read_at: when Google
    was read (each server process caches its own read for a minute): a read older than the
    one last applied is skipped, so another process's stale copy never undoes a newer sync.
    AUTO's own sync first looks without the write lock: a view with nothing to change never
    waits for it (nor fails behind another writer)."""
    done = {"added": 0, "changed": 0, "removed": 0, "left_out": 0}
    if not reviewing:
        conn = db.get_db()
        year = conn.execute("SELECT sync_mode, synced_read_at FROM years WHERE id = ?",
                            (year_id,)).fetchone()
        if year is None or year[0] != "auto" or read_at < year[1]:
            return done  # MANUAL, or an older read than the last applied: nothing to lock for
        movements, receipts = year_sync_rows(conn, year_id)
        ignored = {r[0] for r in conn.execute(
            "SELECT google_event_id FROM sync_ignored WHERE year_id = ?", (year_id,))}
        changes = sync_changes(movements, receipts,
                               [e for e in events if e["gid"] not in ignored], complete=complete)
        # Additions past MOVEMENTS_MAX cannot be made: without anything else to do, the year
        # is left alone (no write lock, no "synced" message at every view).
        room = MOVEMENTS_MAX - len(movements) + sum(c["kind"] == "delete" for c in changes)
        adds = sum(c["kind"] == "add" for c in changes)
        done["left_out"] = max(adds - max(room, 0), 0)
        if len(changes) == done["left_out"]:
            return done
        done["left_out"] = 0
    docs = []
    with db.transaction() as conn:
        mode = conn.execute("SELECT sync_mode, synced_read_at FROM years WHERE id = ?",
                            (year_id,)).fetchone()
        if mode is None:
            raise YearGone  # the year was deleted meanwhile
        if not reviewing and (mode[0] != "auto" or read_at < mode[1]):
            return done  # switched to MANUAL meanwhile, or this read is older than the last
        movements, receipts = year_sync_rows(conn, year_id)
        if not reviewing:  # the events unticked in the review stay out
            ignored = {r[0] for r in conn.execute(
                "SELECT google_event_id FROM sync_ignored WHERE year_id = ?", (year_id,))}
            events = [e for e in events if e["gid"] not in ignored]
        changes = sync_changes(movements, receipts, events, reviewing, complete)
        if expect is not None and sync_plan_hash(changes) != expect:
            raise SyncChanged
        count = len(movements)
        if reviewing:
            conn.execute("DELETE FROM sync_ignored WHERE year_id = ?", (year_id,))
        for c in changes:
            if keys is not None and c["listed"] and c["key"] not in keys:
                # Unticked: its event stays out of the sync, and a synced movement it
                # concerns becomes a typed one, kept as it is.
                if c["event"]:
                    conn.execute("INSERT OR IGNORE INTO sync_ignored (year_id, google_event_id) "
                                 "VALUES (?, ?)", (year_id, c["event"]["gid"]))
                if c["movement"] and c["movement"]["google_event_id"]:
                    conn.execute("UPDATE movements SET google_event_id = NULL, sync_missing = 0 "
                                 "WHERE id = ? AND year_id = ?", (c["movement"]["id"], year_id))
                continue
            m, e = c["movement"], c["event"]
            if c["kind"] == "add":
                if count >= MOVEMENTS_MAX:
                    done["left_out"] += 1
                    continue
                conn.execute("INSERT INTO movements (year_id, city, country, start_date, end_date, "
                             "google_event_id, city_from_event) VALUES (?, ?, ?, ?, ?, ?, ?)",
                             (year_id, e["city"], e["country"], e["start_date"], e["end_date"],
                              e["gid"], int(bool(e["city"]))))
                count += 1
                done["added"] += 1
            elif c["kind"] in ("edit", "link", "city"):
                city, from_event = sync_city(m, e)
                conn.execute("UPDATE movements SET city = ?, country = ?, start_date = ?, "
                             "end_date = ?, google_event_id = ?, sync_missing = 0, "
                             "city_from_event = ? WHERE id = ? AND year_id = ?",
                             (city, e["country"], e["start_date"], e["end_date"], e["gid"],
                              from_event, m["id"], year_id))
                done["changed"] += c["kind"] == "edit"
            elif c["kind"] == "delete":
                docs += conn.execute("SELECT * FROM documents WHERE movement_id = ?",
                                     (m["id"],)).fetchall()
                conn.execute("DELETE FROM movements WHERE id = ? AND year_id = ?",
                             (m["id"], year_id))
                count -= 1
                done["removed"] += 1
            elif c["kind"] in ("flag", "unflag"):
                conn.execute("UPDATE movements SET sync_missing = ? WHERE id = ? AND year_id = ?",
                             (int(c["kind"] == "flag"), m["id"], year_id))
        if reviewing:
            conn.execute("UPDATE years SET synced_at = ?, synced_read_at = ?, sync_mode = 'auto', "
                         "sync_calendar = ? WHERE id = ?",
                         (utc_now_text(), read_at, calendar, year_id))
        else:
            conn.execute("UPDATE years SET synced_at = ?, synced_read_at = MAX(synced_read_at, ?) "
                         "WHERE id = ?", (utc_now_text(), read_at, year_id))
    remove_files(docs)
    return done


def sync_summary(done):
    """"Synced with Google Calendar: 2 added, 1 changed." or "" when nothing changed."""
    parts = [f"{done[k]} {word}" for k, word in (("added", "added"), ("changed", "changed"),
                                                 ("removed", "removed")) if done[k]]
    text = ("Synced with Google Calendar: " + ", ".join(parts) + ".") if parts else ""
    if done["left_out"]:
        text += (f" {plural(done['left_out'], 'event')} left out: a year holds at most "
                 f"{MOVEMENTS_MAX} movements.")
    return text.strip()


def year_auto(year_row, link):
    """The year runs in AUTO: chosen so, and the Google connection can read its calendar.
    Otherwise it works as MANUAL (a broken connection never deletes anything)."""
    return (year_row["sync_mode"] == "auto" and calendar_tabs_on(link)
            and calendar_events_ok(link) and year_row["sync_calendar"] == link["calendar_id"])


def sync_status(year_row, link, read=None):
    """What the year head shows: {"auto": the year runs in AUTO, "can": AUTO can be turned on
    (a working Google connection with a chosen calendar), "name": the calendar's name,
    "problem": why Google did not answer}. A year that lost its calendar is put back to
    MANUAL by auto_sync, which says so."""
    can = bool(calendar_tabs_on(link) and calendar_events_ok(link))
    auto = year_auto(year_row, link)
    problem = ""
    if auto and read is not None and (read["state"] != "ok" or read.get("refresh_failed")):
        problem = "Google Calendar did not answer, so the movements were not synced just now."
    elif auto and g.get("sync_left_out"):
        n = g.sync_left_out
        problem = (f"{plural(n, 'event')} of your Google calendar {'is' if n == 1 else 'are'} "
                   f"left out: a year holds at most {MOVEMENTS_MAX:,} movements.")
    return {"auto": auto, "can": can, "problem": problem,
            "name": (link or {}).get("calendar_name") or "", "synced_at": year_row["synced_at"]}


# Google answers that mean the year cannot follow its calendar any more: the user must act.
SYNC_LOST_STATES = ("server_off", "off", "broken", "unchosen", "scope", "gone")


def sync_lost_reason(state, link=None):
    """Why a year cannot follow its Google calendar, said to the user: one reason per state
    (google_year_events()), "changed" for another calendar chosen than the one reviewed."""
    name = (link or {}).get("calendar_name") or "your Google calendar"
    return {
        "server_off": "Calendar Integration is turned off on this server",
        "off": "Google Calendar is not connected (connect it in Settings)",
        "broken": "Google no longer lets Nomad Life see your calendars (connect again in "
                  "Settings)",
        "unchosen": "no Google calendar is chosen (choose one in Settings)",
        "scope": "Google no longer lets Nomad Life see your events (allow them again in the "
                 "Google Calendar tab)",
        "gone": f"the Google calendar \u201c{name}\u201d is no longer available, deleted or no "
                "longer shared (choose another one in Settings)",
        "changed": "another Google calendar was chosen since it was turned on",
    }.get(state, "Google Calendar is not connected")


def link_state(link):
    """The google_year_events() state a connection is in before Google is asked."""
    if not google_calendar_on():
        return "server_off"
    if not link:
        return "off"
    if link["broken"]:
        return "broken"
    if not link["calendar_id"]:
        return "unchosen"
    if not calendar_events_ok(link):
        return "scope"
    return "ok"


def end_auto_years(conn, user_id, keep_calendar=None):
    """Put the account's AUTO years back to MANUAL when their calendar stops being usable
    (disconnected, unchosen, another one chosen, access lost), inside the caller's
    transaction: meanwhile they work as MANUAL and may be edited, so coming back must go
    through the review, never resume by itself. keep_calendar: years synced with it stay.
    Returns the years changed."""
    where = ("user_id = ? AND sync_mode = 'auto' AND (? IS NULL OR sync_calendar IS NOT ?)")
    args = (user_id, keep_calendar, keep_calendar)
    years = [r[0] for r in conn.execute(f"SELECT year FROM years WHERE {where} ORDER BY year",
                                        args)]
    if years:
        conn.execute(f"UPDATE years SET sync_mode = 'manual' WHERE {where}", args)
    return years


def flash_manual_years(years):
    """Say which AUTO years went back to MANUAL (end_auto_years())."""
    if years:
        names = ", ".join(str(y) for y in years[:-1]) + (" and " if len(years) > 1 else "") \
            + str(years[-1])
        flash(f"{names} {'is' if len(years) == 1 else 'are'} back to MANUAL, with all "
              f"{'its' if len(years) == 1 else 'their'} movements kept. Turn AUTO on again next "
              "to the year to review the changes.", "info")


# ---------- public calendar link (2.1.5) ----------
# A secret link (/c/<token>) to a read only page with the calendar of every year: the legend
# (countries and days) and the months, each day's country in its tooltip. Nothing else of the
# account is on that page: no name, email, city, note, receipt or Google data.

PUBLIC_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{32}")


def public_calendar_token(user_id):
    row = db.query("SELECT token FROM public_calendars WHERE user_id = ?", (user_id,), one=True)
    return row["token"] if row else None


def public_calendar_url(user_id):
    """The full public link of the account's calendar, or None while the switch is off."""
    token = public_calendar_token(user_id)
    if not token:
        return None
    base = (current_app.config["APP_BASE_URL"] or request.host_url).rstrip("/")
    return base + url_for("public_calendar", token=token)


def public_calendar_action(row, on):
    """Settings > Calendar > Generate public calendar URL: on makes a new link (two tabs
    pressing On at once keep one), off deletes it, so it never works again."""
    with db.transaction() as conn:
        if on:
            # Only while the account is as this request read it: a password change or "Sign
            # out everywhere else" finishing meanwhile (secure_account_links() ending the link)
            # must not see the link made again by the session it was ending.
            changed = conn.execute(
                "INSERT OR IGNORE INTO public_calendars (user_id, token) SELECT ?, ? WHERE "
                "EXISTS (SELECT 1 FROM users WHERE id = ? AND password_hash = ? AND "
                "session_version = ? AND disabled = 0)",
                (row["id"], secrets.token_urlsafe(24), row["id"], row["password_hash"],
                 row["session_version"])).rowcount
            exists = conn.execute("SELECT 1 FROM public_calendars WHERE user_id = ?",
                                  (row["id"],)).fetchone() is not None
        else:
            changed = conn.execute("DELETE FROM public_calendars WHERE user_id = ?",
                                   (row["id"],)).rowcount
        if changed:
            audit("public_calendar_on" if on else "public_calendar_off", row["id"], row["email"],
                  conn=conn)
    if on and changed:
        flash("Your public calendar link is ready. Anyone with it sees your calendar: the "
              "countries and their days, nothing else.", "success")
        # It shows the calendar to anyone and needs no password: the mailbox hears about it,
        # so a session someone else held cannot open a lasting view unnoticed.
        security_alert(row["email"], "A public link to the calendar of your Nomad Life account "
                       "was turned on. Anyone who has the link can see your calendar: the "
                       "countries and how many days you spent in each.",
                       link=email_link("settings", _anchor="calendar"), button="Open Settings",
                       advice=("If this was you, there is nothing to do. If it was not you, turn "
                               "the link off in Settings and change your password."),
                       background=True)
    elif on:
        flash("The public calendar link is already on." if exists else
              "Your password or sessions were changed elsewhere in the meantime, so the link "
              "was not made. Please try again.", "info" if exists else "error")
    else:
        flash("The public calendar link was turned off: it no longer works." if changed else
              "The public calendar link was already off.", "success" if changed else "info")


def end_public_calendar(user_id, email):
    """Turn the public link off (the account is being secured): returns True when it was on."""
    with db.transaction() as conn:
        gone = conn.execute("DELETE FROM public_calendars WHERE user_id = ?",
                            (user_id,)).rowcount
        if gone:
            audit("public_calendar_off", user_id, email, "account secured", conn=conn)
    return bool(gone)


def secure_account_links(user_id, email):
    """What a password reset or change and "Sign out everywhere else" end besides the
    sessions: a Google Calendar link and the public calendar link, either of which a session
    someone else held could have made."""
    end_google_link(user_id, email)
    if end_public_calendar(user_id, email):
        flash("The public calendar link was turned off too, as a precaution: turn it on again "
              "in Settings for a new link.", "info")


def end_google_link(user_id, email):
    """Disconnect Google Calendar, and put the AUTO years back to MANUAL, when the account is
    secured (a password reset or change, "Sign out everywhere else"). Connecting Google needs
    only a signed in session, so a session someone else held may have connected their Google
    account: its link would otherwise outlive the password reset that ended the session, and
    AUTO would go on writing their calendar's events into the owner's stays. The owner
    connects again in a click if the connection was theirs."""
    with db.transaction() as conn:
        gone = conn.execute("SELECT account, refresh_token FROM calendar_links WHERE "
                            "user_id = ?", (user_id,)).fetchone()
        manual = []
        if gone:
            conn.execute("DELETE FROM calendar_links WHERE user_id = ?", (user_id,))
            audit("calendar_disconnected", user_id, email, gone["account"], conn=conn)
            manual = end_auto_years(conn, user_id)
    if not gone:
        return
    revoke_after_answer(gone["refresh_token"], gone["account"])
    flash_manual_years(manual)
    flash("Google Calendar was disconnected too, as a precaution: connect it again in Settings "
          "if the connection was yours.", "info")


def auto_sync(year_row, fresh=False):
    """AUTO's own sync, when an AUTO year's dashboard (or its Google tab) is shown: every
    change applied. Returns (google_year_events() answer or None, message, category).
    A year that can no longer follow the calendar it was turned AUTO with (disconnected,
    another calendar chosen, the calendar deleted, the permission taken back) goes back to
    MANUAL: turning AUTO on again shows the review, so another calendar's events, or
    movements typed meanwhile, are never replaced or doubled without asking."""
    if year_row["sync_mode"] != "auto":
        return None, "", ""
    link = calendar_link(year_row["user_id"])
    read = None
    if year_auto(year_row, link):
        read = google_year_events(year_row["user_id"], year_row["year"], fresh,
                                  backoff=None if fresh else GOOGLE_EVENTS_CACHE_SECONDS)
        if read["state"] not in SYNC_LOST_STATES:
            if read["state"] != "ok" or read.get("refresh_failed"):
                return read, "", ""  # Google did not answer: the movements stay as they are
            events = read["events"]
            try:
                done = apply_sync(year_row["id"], sync_events(year_row["year"], events["stays"]),
                                  complete=not events["truncated"],
                                  read_at=events.get("read_at", 0.0))
            except (SyncChanged, sqlite3.OperationalError):
                return read, "", ""  # busy or changed meanwhile: the next view syncs
            # Events past MOVEMENTS_MAX: a note under the year (sync_status), not a message
            # at every view (nor a reload of the page from the Google tab).
            g.sync_left_out = done["left_out"]
            return read, sync_summary(dict(done, left_out=0)), "info"
    # (Already MANUAL when lose_calendar() just ended every AUTO year: still say why.)
    if db.try_execute("UPDATE years SET sync_mode = 'manual' WHERE id = ? AND "
                      "sync_mode = 'auto'", (year_row["id"],)) is None:
        return read, "", ""  # busy: the next view tries again
    state = read["state"] if read else link_state(link)
    reason = sync_lost_reason("changed" if state == "ok" else state, link)
    return read, (f"{year_row['year']} is back to MANUAL: {reason}. Its movements are kept; "
                  "turn AUTO on again to review the changes."), "error"


def revoke_after_answer(refresh_token, account):
    """google_revoke once the answer is sent, so the page never waits on Google; call it after
    the row is gone. Skipped while another connection uses the same Google account."""
    if not refresh_token or grant_in_use(account):
        return False
    after_answer(lambda: google_revoke(refresh_token))
    return True


CALENDAR_GONE = ("Google Calendar was disconnected in the meantime. Connect it again to choose "
                 "a calendar.")


def calendar_action(action, row):
    """The Calendar Integration buttons of Settings: choose a calendar, disconnect it (to
    choose another), refresh the list, disconnect the Google account.
    Each write reads the row again under the write lock, so a choice, a list or a connection
    changed meanwhile (another tab) is never overwritten."""
    link = calendar_link(row["id"])
    if not link:
        flash(CALENDAR_GONE, "info")
        return
    if action == "calendar_disconnect":
        with db.transaction() as conn:  # whatever is stored when deleting is what goes
            gone = conn.execute("SELECT account, refresh_token FROM calendar_links WHERE "
                                "user_id = ?", (row["id"],)).fetchone()
            manual = []
            if gone:
                conn.execute("DELETE FROM calendar_links WHERE user_id = ?", (row["id"],))
                audit("calendar_disconnected", row["id"], row["email"], gone["account"],
                      conn=conn)
                manual = end_auto_years(conn, row["id"])
        flash_manual_years(manual)
        if not gone:
            flash("Google Calendar was already disconnected.", "info")
            return
        if revoke_after_answer(gone["refresh_token"], gone["account"]):
            flash("Google Calendar was disconnected, and Nomad Life no longer has access to "
                  "your Google account.", "success")
        else:  # the same Google account is still connected to another Nomad Life account
            flash("Google Calendar was disconnected from this account.", "success")
        return
    if action == "calendar_unchoose":  # the Google account stays connected: choose another
        with db.transaction() as conn:
            now = conn.execute("SELECT calendar_id, calendar_name FROM calendar_links WHERE "
                               "user_id = ?", (row["id"],)).fetchone()
            manual = []
            if now and now["calendar_id"]:
                conn.execute("UPDATE calendar_links SET calendar_id = NULL, calendar_name = '', "
                             "updated_at = CURRENT_TIMESTAMP WHERE user_id = ?", (row["id"],))
                audit("calendar_unchosen", row["id"], row["email"], now["calendar_name"],
                      conn=conn)
                manual = end_auto_years(conn, row["id"])
        flash_manual_years(manual)
        if not now:
            flash(CALENDAR_GONE, "info")
        elif not now["calendar_id"]:
            flash("No calendar is chosen. Choose one in the list.", "info")
        else:
            flash(f"Nomad Life no longer uses the calendar {now['calendar_name']}. Choose "
                  "another one in the list.", "success")
        return
    if action == "calendar_choose":
        # Checked against the list as stored when writing: a refresh in another tab may have
        # replaced it since this page was made.
        chosen = request.form.get("calendar_id", "")
        with db.transaction() as conn:
            now = conn.execute("SELECT * FROM calendar_links WHERE user_id = ?",
                               (row["id"],)).fetchone()
            match = next((c for c in decoded_calendars(now["calendars"])
                          if c["id"] == chosen), None) if now else None
            changed = bool(now and match and not now["broken"] and chosen != now["calendar_id"])
            manual = []
            if changed:
                conn.execute("UPDATE calendar_links SET calendar_id = ?, calendar_name = ?, "
                             "updated_at = CURRENT_TIMESTAMP WHERE user_id = ?",
                             (chosen, match["name"], row["id"]))
                audit("calendar_chosen", row["id"], row["email"], match["name"], conn=conn)
                manual = end_auto_years(conn, row["id"], keep_calendar=chosen)
        flash_manual_years(manual)
        if not now:
            flash(CALENDAR_GONE, "info")
        elif now["broken"]:
            flash("Google no longer lets Nomad Life see your calendars. Connect again first.",
                  "error")
        elif not match:
            flash("Choose one of the calendars in the list.", "error")
        elif not changed:
            flash("Nothing changed.", "info")
        else:
            flash(f"Nomad Life will use the calendar {match['name']}.", "success")
        return
    # calendar_refresh
    if not google_calendar_on():
        flash("Calendar Integration is not set up on this server.", "error")
        return
    token = google_access_token(link["refresh_token"])
    calendars = google_calendars(token, keep=link["calendar_id"]) if token else None
    if token is None and g.get("google_error") == "invalid_grant":
        with db.transaction() as conn:
            if conn.execute("UPDATE calendar_links SET broken = 1 WHERE user_id = ? AND "
                            "refresh_token = ?", (row["id"], link["refresh_token"])).rowcount:
                manual = end_auto_years(conn, row["id"])
            else:
                manual = []
        flash("Google no longer lets Nomad Life see your calendars (the access was removed in "
              "your Google account, or it expired). Connect again.", "error")
        flash_manual_years(manual)
        return
    if calendars is None:
        flash("Google did not answer, so the list was not updated. Try again in a moment.",
              "error")
        return
    with db.transaction() as conn:  # the choice as it is now: another tab may have changed it
        now = conn.execute("SELECT * FROM calendar_links WHERE user_id = ? AND refresh_token = ?",
                           (row["id"], link["refresh_token"])).fetchone()
        keep = next((c for c in calendars if now and c["id"] == now["calendar_id"]), None)
        manual = []
        if now and now["calendar_id"] and not keep:  # the chosen calendar left the list
            manual = end_auto_years(conn, row["id"])
        if now:
            conn.execute(
                "UPDATE calendar_links SET calendars = ?, account = ?, calendar_id = ?, "
                "calendar_name = ?, broken = 0, updated_at = CURRENT_TIMESTAMP WHERE user_id = ?",
                (json.dumps(calendars), google_account(calendars) or now["account"],
                 keep["id"] if keep else None, keep["name"] if keep else "", row["id"]))
    flash_manual_years(manual)
    if not now:
        flash(CALENDAR_GONE if not calendar_link(row["id"]) else
              "Google Calendar was connected again in the meantime.", "info")
    elif now["calendar_id"] and not keep:
        flash(f"The calendar you had chosen, {now['calendar_name']}, is no longer one you can "
              "edit in this Google account. Choose another one.", "error")
    else:
        flash("The list of calendars was updated.", "success")


def delete_account(user_id, password_hash=None):
    """Delete an account with all its years, movements and documents, then its files.
    Returns False when there was no such account any more (deleted meanwhile), when a
    subscription Stripe still charges was stored meanwhile (its webhook arrived after the
    check), or, with password_hash, when its password is no longer that one (reset by email
    meanwhile)."""
    from flask import current_app
    where, charging = charging_where("s")
    sql = ("DELETE FROM users WHERE id = ? AND NOT EXISTS (SELECT 1 FROM subscriptions s "
           f"WHERE s.user_id = users.id AND {where})")
    args = (user_id, *charging)
    if password_hash is not None:
        sql, args = sql + " AND password_hash = ?", (*args, password_hash)
    with db.transaction() as conn:  # list and delete together, see the year delete
        docs = conn.execute("SELECT * FROM documents WHERE user_id = ?", (user_id,)).fetchall()
        link = conn.execute("SELECT account, refresh_token FROM calendar_links WHERE "
                            "user_id = ?", (user_id,)).fetchone()
        deleted = conn.execute(sql, args).rowcount
    if not deleted:
        return False
    if link:  # the row went with the account: take back its Google access too
        if has_request_context():
            revoke_after_answer(link["refresh_token"], link["account"])
        elif not grant_in_use(link["account"]):
            google_revoke(link["refresh_token"])
    remove_files(docs)
    try:
        os.rmdir(os.path.join(current_app.config["UPLOAD_DIR"], str(user_id)))
    except OSError:
        pass  # missing, or holds files no row points to: leave them for the operator
    return True


def remove_files(rows):
    """Delete stored files. Call only after the matching rows are deleted and committed."""
    from flask import current_app
    for doc in rows:
        path = os.path.join(current_app.config["UPLOAD_DIR"], str(doc["user_id"]),
                            doc["stored_name"])
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def normalize_country(value):
    """Collapse spacing and map names, aliases and ISO codes to the canonical country name.
    Unknown places (free text) are kept as typed."""
    value = " ".join(value.split())
    return COUNTRY_LOOKUP.get(fold(value), value)


def country_flag(name):
    """Emoji flag for a stored country name, or an empty string for unknown places."""
    return flag_emoji(COUNTRY_CODES.get(normalize_country(name or "")))


def map_pins(year_row, movements, stats=None):
    """Pins for the dashboard map: one per country (base first), with its cities and its days
    from compute_stats (the same numbers as "Days per country"). Places the map cannot show
    (free text, or no point for the country) are returned apart."""
    stats = stats or compute_stats(year_row, movements)
    days = {fold(r["country"]): r["days"] for r in stats["rows"]}
    pins, missing, seen = OrderedDict(), [], set()
    places = [(year_row["base_country"], year_row["base_city"], True)]
    places += [(m["country"], m["city"], False) for m in movements]
    for country, city, is_base in places:
        name = normalize_country(country)
        code = COUNTRY_CODES.get(name)
        point = COUNTRY_POINTS.get(code)
        if point is None:
            # Spellings that Days per country counts as one place are listed once.
            if ("missing", fold(name)) not in seen:
                seen.add(("missing", fold(name)))
                missing.append(name)
            continue
        pin = pins.setdefault(code, {"country": name, "flag": flag_emoji(code), "cities": [],
                                     "days": days.get(fold(name), 0),
                                     "is_base": False, "left": point[0], "top": point[1]})
        pin["is_base"] = pin["is_base"] or is_base
        if city and (code, fold(city)) not in seen:  # "Lisbon" and "lisbon" are one; no city: none
            seen.add((code, fold(city)))
            pin["cities"].append(city)
    for pin in pins.values():
        # Keep the tooltip inside the map near its edges.
        pin["side"] = "right" if pin["left"] < 18 else "left" if pin["left"] > 82 else ""
        pin["below"] = pin["top"] < 22
    # Stays on top of the base, so a trip is never hidden under the bigger base pin.
    return sorted(pins.values(), key=lambda p: not p["is_base"]), missing


# Colors of the stay countries in the dashboard calendar (--cal-1 to --cal-8 in style.css);
# after eight countries they repeat, and the legend and hover text still name every day.
CALENDAR_COLORS = 14
# The colors a country can be given with the legend's picker: the base pink and the 16 above.
CALENDAR_PALETTE = ("cal-base",) + tuple(f"cal-{i}" for i in range(1, CALENDAR_COLORS + 1))
COLORS_MAX = 300  # chosen colors per account
# Their names, for the picker's buttons (screen readers) and its messages.
# In the picker's order (5 a row): the user's palette of 15 colors (2.0.0), the base pink among them.
CALENDAR_COLOR_NAMES = {"cal-7": "Red", "cal-2": "Orange", "cal-5": "Yellow", "cal-9": "Lime", "cal-3": "Green", "cal-6": "Teal", "cal-11": "Cyan", "cal-1": "Blue", "cal-8": "Indigo", "cal-4": "Purple", "cal-10": "Magenta", "cal-base": "Pink", "cal-13": "Raspberry", "cal-12": "Brown", "cal-14": "Slate"}


def country_colors(user_id):
    """The calendar colors the account chose: {fold(country): color}."""
    return {fold(r["country"]): r["color"]
            for r in db.query("SELECT country, color FROM country_colors WHERE user_id = ?",
                              (user_id,)) if r["color"] in CALENDAR_PALETTE}


def year_colors(stats, chosen):
    """{fold(country): color} for a year's countries: the color the account chose, else the
    base pink for the base and the next automatic color for the others, skipping colors chosen
    for this year's countries so two of them do not share one by surprise."""
    keys = [fold(r["country"]) for r in stats["rows"]]
    taken = {chosen[k] for k in keys if k in chosen}
    auto = [c for c in CALENDAR_PALETTE[1:] if c not in taken] or list(CALENDAR_PALETTE[1:])
    colors, n = {}, 0
    for r, key in zip(stats["rows"], keys):
        if key in chosen:
            colors[key] = chosen[key]
        elif r["is_base"] and "cal-base" not in taken:  # another country chose pink: the
            colors[key] = "cal-base"                     # base takes an automatic color
        else:
            colors[key] = auto[n % len(auto)]
            n += 1
    return colors


def calendar_places(movements):
    """{fold(city): country} for each city of the year's movements. A city of two countries
    (Santiago) names neither, whatever the movements' order."""
    cities = {}
    for m in movements:
        city = fold(m["city"] or "")
        if city:
            country = normalize_country(m["country"])
            cities.setdefault(city, {}).setdefault(fold(country), country)
    return {city: next(iter(found.values())) for city, found in cities.items() if len(found) == 1}


def calendar_palette(movements, colors):
    """The Nomad Life colors the Google tab matches its events with: each country's key, and
    each city of the year's movements under its country's color."""
    palette = dict(colors)
    for city, country in calendar_places(movements).items():
        if city not in palette:
            color = colors.get(fold(country))
            if color:
                palette[city] = color
    return palette


PUBLIC_OTHER_PLACE = "Other place"
COUNTRY_SET = frozenset(COUNTRIES)


def year_calendar(year_row, movements, stats, chosen=None, public=False):
    """The dashboard calendar: the year's 12 months (Monday first), each day with the color of
    the country it counts for, from compute_stats (day_owner), so it never disagrees with
    "Days per country". A day without a stay counts nowhere and is grey ("not logged"). The
    legend lists the base country first, then the others as the Days per country rows (most
    days first), like the Google tab's legend. public: the public calendar link's page, where a
    country typed as free text that is not a known country (it can hold anything, a city or a
    person's name) shows as PUBLIC_OTHER_PLACE."""
    others = {}

    def shown(name):
        if not public or name in COUNTRY_SET:
            return name
        # Two places typed as free text stay apart in the legend (they have their own
        # colors): "Other place", then "Other place 2".
        if name not in others:
            others[name] = PUBLIC_OTHER_PLACE + (f" {len(others) + 1}" if others else "")
        return others[name]

    y = year_row["year"]
    by_id = {m["id"]: m for m in movements}
    colors, legend = year_colors(stats, chosen or {}), []
    for r in sorted(stats["rows"], key=lambda r: not r["is_base"]):  # stable: days order kept
        key = fold(r["country"])
        if r["days"]:
            legend.append({"country": shown(r["country"]), "days": r["days"], "is_base": r["is_base"],
                           "color": colors[key], "key": key})
    names = {fold(r["country"]): shown(r["country"]) for r in stats["rows"]}
    today, owner = user_today(), stats["day_owner"]
    months, none = [], 0
    for month in range(1, 13):
        start = date(y, month, 1)
        days = []
        d = start
        while d.month == month:
            mid = owner.get(d)
            if mid is not None:
                m = by_id[mid]
                key = fold(normalize_country(m["country"]))
                color, where = colors[key], names[key]  # the country: a city is optional
            else:
                key, color, where = "", "cal-none", "not logged"
                none += 1
            # The place is in the hover text and, for screen readers, in the cell itself: the
            # color alone would tell them nothing.
            days.append({"day": d.day, "iso": d.isoformat(), "color": color, "where": where,
                         "title": f"{d:%a} {d.day} {d:%b} {y}: {where}",
                         # the CSS tooltip: the country with its flag (none for "not logged")
                         "key": key,  # data-c: the picker recolors the country's days in place
                         "tip": f"{d:%a} {d.day} {d:%b} {y} "
                                + (f"{country_flag(where)} " if mid is not None and country_flag(where) else "")
                                + where,
                         "today": d == today})
            d += timedelta(days=1)
        months.append({"name": f"{start:%B}", "blanks": start.weekday(), "days": days})
    return {"months": months, "legend": legend, "not_logged": none}


def delete_confirmed():
    """Deletes must come from the two step confirmation dialog, which sets confirm_delete=2."""
    if request.form.get("confirm_delete") == "2":
        return True
    flash("Please confirm the deletion twice.", "error")
    return False


# Favorite countries of the country picker (the star), per account.
FAVORITES_MAX = 50


def favorite_countries():
    """The signed in account's favorite countries, in the order of the country list (a Jinja
    global for _countries.html); [] for visitors."""
    if not current_user.is_authenticated:
        return []
    names = {r["country"] for r in db.query("SELECT country FROM favorite_countries WHERE "
                                            "user_id = ?", (current_user.id,))}
    return [c for c in COUNTRIES if c in names]


def day_date(value):
    """A stored date (or a date) for people: 2027-01-18 as 18-Jan-2027, in the Movements table
    and the overlap report (English month names). Text that is not a date is shown as it is."""
    d = parse_date(value) if isinstance(value, str) else value
    return f"{d.day:02d}-{MONTH_ABBR[d.month - 1]}-{d.year}" if isinstance(d, date) else value


MONTH_ABBR = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def place_label(city, country):
    """A movement's place for people: its city, or its country when no city was given (the
    city is optional; the country is what counts). Also the Jinja filter `place`."""
    return city or country


def validate_movement(form, year, current_notes=None):
    city = clean_place(form.get("city", ""))  # optional
    country = normalize_country(clean_place(form.get("country", "")))
    start = parse_date(form.get("start_date"))
    end = parse_date(form.get("end_date"))
    if not country:
        return None, "Country is required."
    if len(city) > PLACE_MAX or len(country) > PLACE_MAX:
        return None, f"Country and city can be at most {PLACE_MAX} characters."
    if not start or not end:
        return None, "Please provide valid start and end dates."
    if end < start:
        return None, "The end date must be on or after the start date."
    if start.year != year or end.year != year:
        return None, f"Dates must fall within {year}."
    # Browsers send each line break as CRLF but count it as one character for maxlength.
    notes = form.get("notes", "").replace("\r\n", "\n").replace("\r", "\n").strip()
    # Notes saved before the limit existed can stay as they are while other fields change.
    if len(notes) > NOTES_MAX and notes != (current_notes or "").replace("\r\n", "\n").strip():
        return None, f"Notes can be at most {NOTES_MAX} characters."
    return {"city": city, "country": country, "start_date": start.isoformat(),
            "end_date": end.isoformat(), "notes": notes}, None


def stay_length(m):
    """Calendar days of a stay, counting both the first and the last day."""
    return (parse_date(m["end_date"]) - parse_date(m["start_date"])).days + 1


def stay_order(movements):
    """Start date ascending, then longer stays first, then oldest entry first."""
    ordered = sorted(movements, key=lambda r: r["id"])
    ordered.sort(key=lambda r: r["end_date"], reverse=True)
    ordered.sort(key=lambda r: r["start_date"])
    return ordered


def assign_days(movements):
    """{date: movement id} for every day some movement covers: the one place each day counts.
    A shared day belongs to the stay that started later (the arrival); on the same start day
    the shorter stay wins, so a side trip is never hidden by the longer stay around it; with
    identical dates, the newest entry. The single source for compute_stats and the overlap
    report."""
    owner = {}
    for m in stay_order(movements):
        d, end = parse_date(m["start_date"]), parse_date(m["end_date"])
        while d <= end:
            owner[d] = m["id"]
            d += timedelta(days=1)
    return owner


# The dashboard report details at most this many overlapping pairs (and counts the rest), so a
# year of many overlapping stays cannot make the page slow.
OVERLAP_REPORT_MAX = 50


def shares_days(a_start, a_end, b_start, b_end):
    """Days two stays share, when that is an overlap to report, else 0. A travel day (the
    first stay ends the day the other begins: leave one place, arrive in the next) is normal
    and not an overlap. The one rule for the warning on save and the dashboard alert."""
    if (b_start, -b_end.toordinal()) < (a_start, -a_end.toordinal()):
        a_start, a_end, b_start, b_end = b_start, b_end, a_start, a_end  # a starts first
    days = (min(a_end, b_end) - b_start).days + 1
    if days <= 0 or (days == 1 and a_start < b_start and a_end == b_start):
        return 0
    return days


def movement_overlaps(movements, owner=None, limit=OVERLAP_REPORT_MAX):
    """(pairs, total): the pairs of movements that overlap (shares_days), in date order, at
    most `limit` of them with details, and how many there are in all. Each pair has both
    movements (a started first), the shared first and last day, the number of shared days, and
    which movements those days really count for ({id: days}, from assign_days, so a third
    stay covering the same days is named)."""
    owner = assign_days(movements) if owner is None else owner
    spans = sorted(((parse_date(m["start_date"]), parse_date(m["end_date"]), m)
                    for m in movements), key=lambda t: (t[0], -t[1].toordinal(), t[2]["id"]))
    pairs, total = [], 0
    for i, (a_start, a_end, a) in enumerate(spans):
        for b_start, b_end, b in spans[i + 1:]:
            if b_start > a_end:
                break  # sorted by start: no later movement reaches back into a
            days = shares_days(a_start, a_end, b_start, b_end)
            if not days:
                continue
            total += 1
            if len(pairs) >= limit:
                continue
            first, last = b_start, min(a_end, b_end)
            counts = {}
            d = first
            while d <= last:
                counts[owner[d]] = counts.get(owner[d], 0) + 1
                d += timedelta(days=1)
            pairs.append({"a": a, "b": b, "first": first, "last": last, "days": days,
                          "owners": counts})
    return pairs, total


def overlap_report(year, pairs, movements, counted, total=None, viewer=False):
    """The overlap alert's text: one numbered paragraph per pair, then the rule. viewer: a
    delegate reads it, who cannot fix the dates, so it does not ask them to."""
    total = len(pairs) if total is None else total
    by_id = {m["id"]: m for m in movements}

    def place(m):  # the full place in the report: "Sidney, Australia", or the country alone
        return f"{m['city']}, {m['country']}" if m["city"] else m["country"]

    def span(m):  # as the Movements table shows them: 18-Jan-2027
        return f"{day_date(m['start_date'])} to {day_date(m['end_date'])}"

    lines = [f"Overlapping movements in {year} ({total})"]
    for n, p in enumerate(pairs, 1):
        a, b = p["a"], p["b"]
        shared = (day_date(p["first"]) if p["days"] == 1
                  else f"{day_date(p['first'])} to {day_date(p['last'])}")
        owners = sorted(p["owners"].items(), key=lambda kv: (-kv[1], kv[0]))
        if len(owners) == 1:
            goes = place(by_id[owners[0][0]])
        else:
            goes = " and ".join(f"{place(by_id[mid])} ({plural(days, 'day')})"
                                for mid, days in owners)
        lines += ["", f"{n}. {place(a)}, {span(a)}", f"   and {place(b)}, {span(b)}",
                  f"   Shared: {plural(p['days'], 'day')} ({shared}), counted for {goes}."]
        # Only a stay that gives up some of this pair's shared days lost them here (a travel day
        # it hands to a third stay is not this pair's doing).
        lines += [f"   {place(m)} counts {counted.get(m['id'], 0)} of its {stay_length(m)} days."
                  for m in (a, b) if p["owners"].get(m["id"], 0) < p["days"]]
    if total > len(pairs):
        lines += ["", f"... and {total - len(pairs)} more."]
    lines += ["", "How shared days count:",
              "- Each day counts once, for the stay that started later.",
              "- Same start day: the shorter stay. Same dates: the newest.",
              "- A travel day (one stay ends, the next begins) is normal and not listed."]
    if not viewer:
        lines.append("If you were not in both places, fix the dates.")
    return "\n".join(lines)


# The warning on save names at most this many overlapping stays: flash messages travel in the
# session cookie, which browsers drop above 4 KB (signing the person out).
OVERLAP_NOTES_MAX = 5


def overlap_notes(year_id, data, exclude_id=None):
    """(notes, same start): the stays that overlap the given one (shares_days: a travel day is
    not one), in date order, at most OVERLAP_NOTES_MAX, then how many more; and whether one of
    them starts the same day (then "started later" decides nothing, so the message says more)."""
    rows = db.query("SELECT * FROM movements WHERE year_id = ? AND id IS NOT ? "
                    "AND start_date <= ? AND end_date >= ? ORDER BY start_date, end_date, id",
                    (year_id, exclude_id, data["end_date"], data["start_date"]))
    notes, same_start = [], False
    for r in rows:
        shared = shares_days(parse_date(r["start_date"]), parse_date(r["end_date"]),
                             parse_date(data["start_date"]), parse_date(data["end_date"]))
        if shared:
            notes.append(f"{place_label(r['city'], r['country'])} ({plural(shared, 'day')})")
            same_start = same_start or r["start_date"] == data["start_date"]
    if len(notes) > OVERLAP_NOTES_MAX:
        notes = notes[:OVERLAP_NOTES_MAX] + [f"{len(notes) - OVERLAP_NOTES_MAX} more"]
    return notes, same_start


def flash_overlaps(year_id, data, movement_id):
    notes, same_start = overlap_notes(year_id, data, movement_id)
    if notes:
        listed = notes[0] if len(notes) == 1 else ", ".join(notes[:-1]) + " and " + notes[-1]
        tie = (" (starting the same day: the shorter one; same dates: the newest)"
               if same_start else "")
        flash(f"This stay shares days with {listed}. Each shared day counts once, for the stay "
              f"that started later{tie}. If you were not in both places, check the dates.",
              "info")


def to_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def per_page_arg(value):
    """Allowed page sizes only; anything else falls back to the default."""
    n = to_int(value, MOVEMENTS_PER_PAGE)
    return n if n in PER_PAGE_OPTIONS else MOVEMENTS_PER_PAGE


def page_size():
    """Movements per page: a ?per_page choice is remembered for the session, so opening a
    movement and coming back (or deleting it) keeps the page size."""
    if "per_page" in request.args:
        session["per_page"] = per_page_arg(request.args.get("per_page"))
    return per_page_arg(session.get("per_page"))


def page_window(page, pages):
    """Page numbers to show, with None for a gap: 1 ... 4 5 6 ... 20. Short lists show every
    page, and a gap of a single page shows that number instead of an ellipsis."""
    if pages <= 7:
        return list(range(1, pages + 1))
    keep = {1, pages, page - 1, page, page + 1}
    if page <= 4:
        keep |= set(range(1, 6))
    if page >= pages - 3:
        keep |= set(range(pages - 4, pages + 1))
    out, prev = [], 0
    for n in sorted(k for k in keep if 1 <= k <= pages):
        if n - prev == 2:
            out.append(prev + 1)
        elif n - prev > 2:
            out.append(None)
        out.append(n)
        prev = n
    return out


def paginate(items, page, per_page, url):
    """Slice a list for display. Invalid or out of range pages are clamped, never an error.
    `url(page, per_page)` builds the link for a page."""
    pager = paged(len(items), page, per_page, url)
    start = (pager["page"] - 1) * per_page
    pager["rows"] = items[start:start + per_page]
    return pager


def paged(total, page, per_page, url):
    """The pager of paginate() for `total` items whose rows the caller loads itself (with
    LIMIT per_page OFFSET (page - 1) * per_page), for tables too big to load whole."""
    pages = max(1, -(-total // per_page))
    page = min(max(to_int(page, 1), 1), pages)
    start = (page - 1) * per_page
    return {
        "rows": [], "page": page, "pages": pages, "total": total,
        "per_page": per_page, "first": start + 1 if total else 0,
        "last": min(start + per_page, total),
        "prev": page - 1 if page > 1 else None, "next": page + 1 if page < pages else None,
        "window": page_window(page, pages),
        "url": lambda n: url(n, per_page),
        # Changing the page size keeps the first visible item on screen.
        "size_url": lambda size: url(start // size + 1, size),
    }


# Sortable columns of the dashboard's Movements table (?sort=, ?dir=; remembered for the
# session like the page size). Newest dates first by default.
MOVEMENT_SORTS = ("dates", "location", "days", "docs")
MOVEMENT_SORT_DEFAULT = ("dates", "desc")


def movement_sort():
    """The Movements table's order as {"sort", "dir"}: a ?sort / ?dir choice is remembered for
    the session, so opening a movement and coming back keeps it."""
    asked = request.values  # links (?sort=) and the row delete form (hidden fields)
    if asked.get("sort") in MOVEMENT_SORTS:
        direction = "asc" if asked.get("dir") == "asc" else "desc"
        session["movement_sort"] = [asked["sort"], direction]
    chosen = session.get("movement_sort")
    if (isinstance(chosen, list) and len(chosen) == 2 and chosen[0] in MOVEMENT_SORTS
            and chosen[1] in ("asc", "desc")):
        return {"sort": chosen[0], "dir": chosen[1]}
    return {"sort": MOVEMENT_SORT_DEFAULT[0], "dir": MOVEMENT_SORT_DEFAULT[1]}


def sort_movements(movements, order):
    """The Movements table's rows in the chosen order. Ties keep a fixed order (dates, then
    the newest entry), so a page never shows a row twice or skips one."""
    def length(m):
        return stay_length(m)
    keys = {
        "dates": lambda m: (m["start_date"], m["end_date"], m["id"]),
        "location": lambda m: (db.sort_fold(normalize_country(m["country"])),
                               db.sort_fold(m["city"] or ""), m["start_date"], m["id"]),
        "days": lambda m: (length(m), m["start_date"], m["id"]),
        "docs": lambda m: (m["doc_count"], m["start_date"], m["id"]),
    }
    return sorted(movements, key=keys[order["sort"]], reverse=order["dir"] == "desc")


def movement_page(year_id, movement_id, per_page=MOVEMENTS_PER_PAGE, order=None):
    """Dashboard page that shows a movement, in the table's order (movement_sort())."""
    rows = db.query(
        "SELECT m.*, (SELECT COUNT(*) FROM documents d WHERE d.movement_id = m.id) AS doc_count "
        "FROM movements m WHERE m.year_id = ?", (year_id,))
    order = order or {"sort": MOVEMENT_SORT_DEFAULT[0], "dir": MOVEMENT_SORT_DEFAULT[1]}
    ids = [r["id"] for r in sort_movements(rows, order)]
    return ids.index(movement_id) // per_page + 1 if movement_id in ids else 1


def dashboard_url(year, page=1, per_page=MOVEMENTS_PER_PAGE, anchor=True):
    """Dashboard link to a page of the movements table. Links land on the table; redirects
    after an action pass anchor=False so the flash message at the top stays in view. The page
    size is left out only when the dashboard would pick it anyway."""
    remembered = per_page_arg(session.get("per_page"))
    explicit = per_page != MOVEMENTS_PER_PAGE or per_page != remembered
    # The table's order travels with the link (another tab may change the session's), left
    # out when it is the default.
    order = movement_sort() if has_request_context() else None
    custom = order and (order["sort"], order["dir"]) != MOVEMENT_SORT_DEFAULT
    return year_url(year, page=page if page > 1 else None,
                   per_page=per_page if explicit else None,
                   sort=order["sort"] if custom else None, dir=order["dir"] if custom else None,
                   # The calendar tab chosen with a link (no JavaScript) stays for the pager.
                   cal=calendar_choice() if has_request_context()
                   and request.endpoint == "dashboard" else None,
                   _anchor="movements" if anchor else None)


def back_to_movement(year_row, movement_id):
    """Dashboard link to the page of the movements table that shows a movement."""
    per_page = page_size()
    return dashboard_url(year_row["year"],
                         movement_page(year_row["id"], movement_id, per_page, movement_sort()),
                         per_page)


def can_download_package(user):
    """Who may download the annual accountant package: plans from Pro on."""
    return plan_named(user.plan)["package"]


# ---------- billing (Stripe) ----------
# Stripe's hosted Checkout takes the payment and its customer portal handles cancelling,
# switching plans and cards; the app only redirects there. Stripe's signed webhook is the one
# source of truth for users.plan: nothing a browser sends ever sets a plan.

def stripe_form(data, prefix=""):
    """Stripe's form encoding: {"a": {"b": 1}, "c": [{"d": 2}]} -> a[b]=1, c[0][d]=2."""
    pairs = []
    items = data.items() if isinstance(data, dict) else enumerate(data)
    for key, value in items:
        name = f"{prefix}[{key}]" if prefix else str(key)
        if isinstance(value, (dict, list)):
            pairs += stripe_form(value, name)
        elif value is not None:
            pairs.append((name, "true" if value is True else "false" if value is False
                          else str(value)))
    return pairs


def stripe_api(method, path, data=None, idempotency_key=None):
    """Call Stripe's API (form encoded, Bearer secret key). The JSON answer, or None when
    Stripe refused or could not be reached (logged)."""
    cfg = current_app.config
    body = urlencode(stripe_form(data)).encode() if data is not None else None
    headers = {"Authorization": f"Bearer {cfg['STRIPE_SECRET_KEY']}",
               "Stripe-Version": STRIPE_API_VERSION, "User-Agent": "Nomad-Life"}
    if has_request_context():
        g.stripe_error = ""
    if idempotency_key:  # a retried request never makes two customers or sessions
        headers["Idempotency-Key"] = idempotency_key
    req = urllib.request.Request(STRIPE_API_URL + path, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=STRIPE_TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read(1024 * 1024).decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read(64 * 1024).decode("utf-8", "replace"))["error"]["message"]
        except (ValueError, KeyError, TypeError):
            detail = ""
        exc.close()
        if has_request_context():
            g.stripe_error = detail  # the caller may react to a known refusal
        current_app.logger.error("Stripe %s %s refused with HTTP %s: %s", method, path,
                                 exc.code, detail)
    except Exception as exc:  # noqa: BLE001 - offline, slow or changed service
        current_app.logger.error("Stripe %s %s failed: %s", method, path, exc)
    return None


def billing_limited():
    """True, with the reason flashed, when this account asked Stripe for too many checkouts
    or portals lately: each one is a call (or three) to Stripe, whose quota is shared by every
    customer, and a thread of ours waiting for the answer."""
    wait, scope, _ids = take_attempt("billing", current_user.email)
    if wait:
        flash(too_many_message(wait, scope, "billing requests"), "error")
    return bool(wait)


def stripe_signature_ok(payload, header, secret, now=None):
    """Stripe's webhook signature: t=<time>,v1=<HMAC SHA-256 of "t.payload">, recent. Any
    header at all gives True or False, never an error: this route is open to anyone, and an
    exception here would be a 500 with a traceback in the log for every bad request."""
    fields = [part.split("=", 1) for part in (header or "").split(",") if "=" in part]
    times = [v for k, v in fields if k == "t"]
    # ASCII only: "\u00b2".isdigit() is True but int() refuses it, and hmac.compare_digest
    # refuses a str with other than ASCII characters.
    signatures = [v for k, v in fields if k == "v1" and v.isascii()]
    if (len(times) != 1 or not times[0].isascii() or not times[0].isdigit()
            or not signatures or not secret):
        return False
    try:
        if abs((now or time.time()) - int(times[0])) > STRIPE_TOLERANCE_SECONDS:
            return False
        expected = hmac.new(secret.encode(), times[0].encode() + b"." + payload,
                            hashlib.sha256).hexdigest()
        return any(hmac.compare_digest(expected, s) for s in signatures)
    except (ValueError, TypeError, OverflowError):
        return False


def new_stripe_customer(row, retry=False):
    """Make the account's Stripe customer and store it (a parallel request's wins). The
    customer id, or None when Stripe could not be reached. retry: the stored one was gone, so
    the idempotency key must be new (the old key would hand back the customer that is gone)."""
    key = f"nl-customer-{row['id']}" + (f"-{uuid.uuid4().hex}" if retry else "")
    made = stripe_api("POST", "customers", {
        "email": row["email"], "name": full_name(row) or None,
        "metadata": {"user_id": row["id"]}}, idempotency_key=key)
    if not made or not isinstance(made.get("id"), str):
        return None
    db.execute("UPDATE users SET stripe_customer_id = ? WHERE id = ? AND "
               "stripe_customer_id IS NULL", (made["id"], row["id"]))
    stored = db.query("SELECT stripe_customer_id FROM users WHERE id = ?", (row["id"],), one=True)
    return stored["stripe_customer_id"] if stored else None


def stripe_customer_gone(user_id, customer):
    """After a refused call: Stripe has no such customer (one made with the test keys, now
    asked with the live ones, or deleted in the dashboard). Forgets it and returns True, so
    the next checkout makes a new one instead of failing forever."""
    if "no such customer" not in g.get("stripe_error", "").lower():
        return False
    db.execute("UPDATE users SET stripe_customer_id = NULL WHERE id = ? AND "
               "stripe_customer_id = ?", (user_id, customer))
    current_app.logger.warning("Stripe has no customer %s: forgotten for account %s",
                               customer, user_id)
    return True


def stripe_sync_email(user_id):
    """Give the account's Stripe customer its new email address, so Stripe's receipts,
    invoices and renewal reminders follow an email change. Best effort: logged on failure."""
    if not billing_on():
        return
    row = db.query("SELECT email, stripe_customer_id FROM users WHERE id = ?", (user_id,),
                   one=True)
    if row and row["stripe_customer_id"]:
        stripe_api("POST", f"customers/{row['stripe_customer_id']}", {"email": row["email"]})


def price_plans():
    """{Stripe price id: plan key}, from config.env."""
    cfg = current_app.config
    return {cfg["STRIPE_PRICE_PRO"]: "pro", cfg["STRIPE_PRICE_PLUS"]: "plus"}


def plan_rank(key):
    keys = list(PLANS)
    return keys.index(key) if key in keys else 0


def active_subscription(user_id, conn=None, statuses=PAID_STATUSES):
    """The account's subscription that still pays for a plan, or None. With
    statuses=OPEN_STATUSES (open_subscription), also one that is unpaid or paused."""
    marks = ", ".join("?" * len(statuses))
    sql = (f"SELECT * FROM subscriptions WHERE user_id = ? AND status IN ({marks}) "
           "ORDER BY id DESC LIMIT 1")
    if conn is not None:
        return conn.execute(sql, (user_id, *statuses)).fetchone()
    return db.query(sql, (user_id, *statuses), one=True)


def open_subscription(user_id):
    """A subscription Stripe may still charge (OPEN_STATUSES): blocks a second checkout and
    deleting the account."""
    return active_subscription(user_id, statuses=OPEN_STATUSES)


def charging_where(alias="subscriptions"):
    """SQL for a subscription Stripe will still charge (see charging_subscription), with its
    parameters: shared by the check and the account DELETE that repeats it."""
    marks = ", ".join("?" * len(OPEN_STATUSES))
    return (f"{alias}.status IN ({marks}) AND NOT ({alias}.cancel_at_period_end = 1 "
            f"AND {alias}.status IN ('active', 'trialing'))", OPEN_STATUSES)


def charging_subscription(user_id):
    """A subscription Stripe will still charge: open (OPEN_STATUSES) and not cancelled at the
    end of its paid year. Blocks deleting the account; a cancelled plan that runs to its end
    does not, since nothing is charged any more (it ends on its own, user_id kept NULL)."""
    where, args = charging_where()
    return db.query(f"SELECT * FROM subscriptions WHERE user_id = ? AND {where} "
                    "ORDER BY id DESC LIMIT 1", (user_id, *args), one=True)


def stripe_charging(row):
    """Asked of Stripe before deleting an account: True when a subscription of its customer
    will still be charged, False when none will (or there is no customer), None when Stripe
    could not answer. The subscriptions table alone is not enough: a payment whose webhook is
    late is not stored yet, and once the account is gone Stripe would charge it every year
    with nothing left to cancel it from."""
    customer = row["stripe_customer_id"] if "stripe_customer_id" in row.keys() else None
    if not billing_on() or not customer:
        return False
    listed = stripe_api("GET", "subscriptions?" + urlencode(
        {"customer": customer, "status": "all", "limit": 20}))
    if listed is None:
        return False if stripe_customer_gone(row["id"], customer) else None
    return any(isinstance(s, dict) and s.get("status") in OPEN_STATUSES
               and not ((s.get("cancel_at_period_end") or s.get("cancel_at"))
                        and s.get("status") in ("active", "trialing"))
               for s in listed.get("data") or [])


def stripe_period_end(sub):
    """When the paid year ends: on the subscription, or (API 2025-03 on) on its item."""
    end = sub.get("current_period_end")
    if not end:
        items = (sub.get("items") or {}).get("data") or [{}]
        end = items[0].get("current_period_end")
    if not isinstance(end, int):
        return None
    return datetime.fromtimestamp(end, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def paid_plan(conn, user_id):
    """The best plan any of the account's subscriptions still pays for; none: Free."""
    marks = ", ".join("?" * len(PAID_STATUSES))
    paid = [r["plan"] for r in conn.execute(
        f"SELECT plan FROM subscriptions WHERE user_id = ? AND status IN ({marks})",
        (user_id, *PAID_STATUSES)) if r["plan"] in PLANS]
    return max(paid, key=plan_rank) if paid else "free"


def apply_subscription(conn, sub, created):
    """Store a subscription Stripe sent (in a write transaction) and set the account's plan
    from all its subscriptions. Returns (user_id, plan before, plan after), or None when the
    event changes nothing (older than one already applied, or no account to apply it to)."""
    sub_id, customer = sub.get("id"), sub.get("customer")
    if isinstance(customer, dict):
        customer = customer.get("id")
    if not isinstance(sub_id, str) or not isinstance(customer, str):
        return None
    items = (sub.get("items") or {}).get("data") or [{}]
    price_id = ((items[0] or {}).get("price") or {}).get("id") or ""
    plan = price_plans().get(price_id)
    status = str(sub.get("status") or "")
    row = conn.execute("SELECT * FROM subscriptions WHERE subscription_id = ?",
                       (sub_id,)).fetchone()
    if row and created < row["last_event_at"]:
        return None  # Stripe sends events out of order: a newer one was applied already
    if row:
        # Once stored, a subscription stays with its account: nothing in a later event can
        # move it (and the plan it pays for) to another one.
        user_id = row["user_id"]
    else:
        user_id = None
        wanted = str((sub.get("metadata") or {}).get("user_id") or "")
        if wanted.isdigit():
            found = conn.execute("SELECT id, stripe_customer_id FROM users WHERE id = ?",
                                 (int(wanted),)).fetchone()
            # The customer the app made for that account, or one it has none of yet.
            if found and found["stripe_customer_id"] in (None, customer):
                user_id = found["id"]
        if user_id is None:
            found = conn.execute("SELECT id FROM users WHERE stripe_customer_id = ?",
                                 (customer,)).fetchone()
            user_id = found["id"] if found else None
    if plan is None:
        current_app.logger.error("Stripe subscription %s has price %s, which is neither "
                                 "STRIPE_PRICE_PRO nor STRIPE_PRICE_PLUS", sub_id, price_id)
    # Cancelled from the portal: classic billing sets cancel_at_period_end, flexible billing
    # (the default for new subscriptions) sets only cancel_at, the day the plan ends.
    cancel_at = sub.get("cancel_at")
    cancelling = bool(sub.get("cancel_at_period_end")) or isinstance(cancel_at, int)
    ends = (datetime.fromtimestamp(cancel_at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            if isinstance(cancel_at, int) else stripe_period_end(sub))
    values = (user_id, customer, price_id, plan or "free", status, ends,
              1 if cancelling else 0, created)
    if row:
        conn.execute("UPDATE subscriptions SET user_id = ?, customer_id = ?, price_id = ?, "
                     "plan = ?, status = ?, current_period_end = ?, cancel_at_period_end = ?, "
                     "last_event_at = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                     (*values, row["id"]))
    else:
        conn.execute("INSERT INTO subscriptions (user_id, customer_id, price_id, plan, status, "
                     "current_period_end, cancel_at_period_end, last_event_at, subscription_id) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (*values, sub_id))
    if user_id is None:
        if not row:  # stored already: the plan of a deleted account, running to its end
            current_app.logger.error("Stripe subscription %s belongs to no account", sub_id)
        return None
    user = conn.execute("SELECT plan FROM users WHERE id = ?", (user_id,)).fetchone()
    if user is None:
        return None
    conn.execute("UPDATE users SET stripe_customer_id = COALESCE(stripe_customer_id, ?) "
                 "WHERE id = ?", (customer, user_id))
    new_plan = paid_plan(conn, user_id)
    if new_plan != user["plan"]:
        conn.execute("UPDATE users SET plan = ? WHERE id = ?", (new_plan, user_id))
    return user_id, user["plan"], new_plan


def build_package_data(year_row, include_notes):
    """Collect everything the accountant package shows, using the same queries and helpers as
    the dashboard so the numbers always match the screen."""
    from flask import current_app
    y = year_row["year"]
    period = package.Period(date(y, 1, 1), date(y, 12, 31), str(y))
    movements = db.query("SELECT * FROM movements WHERE year_id = ? "
                         "ORDER BY start_date, end_date DESC, id", (year_row["id"],))
    stats = compute_stats(year_row, movements, national_country(year_row["user_id"]))
    home = stats["national"]
    today = user_today()
    status = "past" if today > period.end else "future" if today < period.start else "current"
    iso = lambda name: COUNTRY_CODES.get(normalize_country(name), "")
    base_name = normalize_country(year_row["base_country"])
    base_row = next((r for r in stats["rows"] if r["is_base"]), None)
    base_so_far = base_row["so_far"] if base_row else 0

    stays = []
    for i, m in enumerate(movements, start=1):
        stays.append(package.Stay(
            number=i, start=m["start_date"], end=m["end_date"], city=m["city"],
            country=normalize_country(m["country"]), iso=iso(m["country"]),
            calendar_days=stay_length(m), counted_days=stats["counted"].get(m["id"], 0),
            notes=m["notes"] or ""))
    stay_by_movement = {m["id"]: s for m, s in zip(movements, stays)}

    receipts = []
    docs = db.query("SELECT * FROM documents WHERE year_id = ? "
                    "ORDER BY movement_id IS NOT NULL, uploaded_at, id", (year_row["id"],))
    folder = os.path.join(current_app.config["UPLOAD_DIR"], str(year_row["user_id"]))
    for d in docs:
        stay = stay_by_movement.get(d["movement_id"])
        if stay:
            stay.receipts += 1
        path = os.path.join(folder, d["stored_name"])
        exists = receipt_readable(path)
        receipts.append(package.Receipt(
            stay_number=stay.number if stay else 0,
            kind=DOCUMENT_KINDS.get(d["kind"], "Other"), name=d["original_name"],
            ext=doc_format(d), path=path, uploaded=local_date(d["uploaded_at"]),
            # The size of the receipt itself (inside its ZIP), as the accountant receives it.
            size=d["file_size"] or d["size"], exists=exists))

    countries = [package.CountryTotal(country=r["country"], iso=iso(r["country"]), days=r["days"],
                                      share=r["pct"], so_far=r["so_far"], is_base=r["is_base"],
                                      is_national=r["is_national"])
                 for r in stats["country_rows"]]
    return package.PackageData(
        period=period, base_city=year_row["base_city"], base_country=base_name,
        base_iso=iso(base_name), generated_at=datetime.now(timezone.utc).replace(tzinfo=None),  # UTC
        app_version=APP_VERSION,
        status=status, as_of=today, total_days=stats["total"], elapsed=stats["elapsed"],
        base_days=stats["base_days"], abroad_days=stats["abroad_days"], base_so_far=base_so_far,
        abroad_so_far=sum(r["so_far"] for r in stats["rows"] if not r["is_base"]),
        threshold=stats["threshold"],
        base_ok=stats["base_ok"], countries=countries, stays=stays, receipts=receipts,
        include_notes=include_notes, not_logged_days=stats["not_logged"],
        holder=package_holder(year_row["user_id"]),
        **({"national_country": home["country"], "national_iso": iso(home["country"]),
            "national_days": home["days"], "national_so_far": home["so_far"],
            "national_goal": home["goal"]} if home else {}))


def package_holder(user_id):
    """Whose package it is, for the accountant: the name from Settings, or else the email."""
    row = db.query("SELECT * FROM users WHERE id = ?", (user_id,), one=True)
    if not row:
        return ""
    name = full_name(row)
    return f"{name} ({row['email']})" if name else row["email"]


TZ_COOKIE = "nl_tz"
TZ_NAME = re.compile(r"[A-Za-z0-9_+\-]+(?:/[A-Za-z0-9_+\-]+){0,3}")


@functools.lru_cache(maxsize=256)
def zone_named(name):
    """The time zone of an IANA name (Europe/Rome), or None for anything else."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    if len(name) > 64 or not TZ_NAME.fullmatch(name):
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def user_today():
    """Today where the person is: the browser's time zone (theme-init.js keeps it in the nl_tz
    cookie), else the server's date. The "so far" days, today's stay and the
    calendar's today follow it, so a user east or west of the server is not a day off."""
    if has_request_context():
        zone = zone_named(request.cookies.get(TZ_COOKIE, ""))
        if zone is not None:
            return datetime.now(zone).date()
    return date.today()


def days_in_year(year):
    return (date(year, 12, 31) - date(year, 1, 1)).days + 1


def national_country(user_id):
    """The account's National Country (where the person was born), "" when not set."""
    row = db.query("SELECT national_country FROM users WHERE id = ?", (user_id,), one=True)
    return normalize_country(row["national_country"]) if row else ""


def parse_goal(text, year):
    """(goal, problem) of the Days Goal typed for a year: None for an empty field."""
    text = text.strip()
    if not text:
        return None, None
    top = days_in_year(year)
    # isdecimal: full width digits too, but not a superscript; a long one never reaches int().
    goal = int(text) if text.isdecimal() and len(text) <= 9 else -1
    if not 0 <= goal <= top:
        return None, f"The Days Goal must be a whole number of days, from 0 to {top}."
    return goal, None


def national_stats(year_row, name, rows, total):
    """The National Country card's numbers: its days (0 without a stay there) against the
    year's Days Goal, a maximum, and the line of RESIDENCE_THRESHOLD, which is one to stay
    under, unless the country is the base too (there it is the aim, as on the Base's card)."""
    row = next(r for r in rows if r["is_national"])
    days, goal, same = row["days"], year_row["national_goal"], row["is_base"]
    over = goal is not None and days > goal
    reached = days >= RESIDENCE_THRESHOLD
    # The name as the account gives it: a row takes the spelling of the stays.
    return {"country": name, "days": days, "so_far": row["so_far"], "goal": goal,
            "left": None if goal is None else goal - days, "over": over, "reached": reached,
            "same_as_base": same, "hot": over or (reached and not same),
            # The goal mark's place on the bar of the whole year.
            "goal_pct": None if goal is None else round(min(goal, total) * 100 / total, 1)}


def compute_stats(year_row, movements, national=""):
    """Count days per country. Only logged days count: a day without a movement counts for no
    country, past or future (days at the base count through a movement there). national: the
    account's National Country (national_country()), for the dashboard and the package."""
    y = year_row["year"]
    first, last = date(y, 1, 1), date(y, 12, 31)
    total = (last - first).days + 1
    base_name = normalize_country(year_row["base_country"])
    base = fold(base_name)
    home = fold(normalize_country(national)) if national else ""
    # Countries are compared like the country search: case, accents, apostrophes and Unicode
    # forms are ignored, so "portugal", "Transnístria" and "Hawai’i" match their plain spelling.
    names = {base: base_name}
    keys = {}
    for m in stay_order(movements):
        name = normalize_country(m["country"])
        keys[m["id"]] = fold(name)
        names.setdefault(keys[m["id"]], name)
    assigned_mv = assign_days(movements)
    assigned = {d: keys[mid] for d, mid in assigned_mv.items()}

    today = user_today()
    elapsed_end = min(today, last) if today >= first else first - timedelta(days=1)

    counted = {}  # days each movement actually contributes after overlaps
    for mid in assigned_mv.values():
        counted[mid] = counted.get(mid, 0) + 1

    # Logged stays count in full, also future ones. A day without a stay counts nowhere: the
    # app does not assume where you were (log the days at your base as a movement there too).
    per_country = {base: 0}
    per_country_so_far = {}
    d = first
    while d <= last:
        c = assigned.get(d)
        if c is not None:
            per_country[c] = per_country.get(c, 0) + 1
            if d <= elapsed_end:
                per_country_so_far[c] = per_country_so_far.get(c, 0) + 1
        d += timedelta(days=1)

    rows = [{"country": names[c], "days": n, "so_far": per_country_so_far.get(c, 0),
             "pct": round(n * 100 / total, 1), "is_base": c == base,
             "is_national": bool(home) and c == home, "over_threshold": n >= RESIDENCE_THRESHOLD}
            for c, n in per_country.items()]
    rows.sort(key=lambda r: (-r["days"], db.sort_fold(r["country"])))  # ties A to Z
    # The National Country is listed (country_rows) even without a day there, but never in
    # rows: the calendar colors and the map come from them, also where it is not read.
    home_row = next((r for r in rows if r["is_national"]), None)
    country_rows = list(rows)
    if home and home_row is None:
        country_rows.append({"country": normalize_country(national), "days": 0, "so_far": 0,
                             "pct": 0.0, "is_base": False, "is_national": True,
                             "over_threshold": False})
    base_days = per_country[base]
    counted_days = sum(per_country.values())
    return {"total": total, "rows": rows, "base_days": base_days, "counted": counted,
            # Who gets each day ({date: movement id}), for movement_overlaps: worked out once.
            "day_owner": assigned_mv,
            # Days no movement covers, past or future: counted for no country.
            "abroad_days": counted_days - base_days, "not_logged": total - counted_days,
            "threshold": RESIDENCE_THRESHOLD,
            "base_ok": base_days >= RESIDENCE_THRESHOLD, "country_rows": country_rows,
            "national": (national_stats(year_row, normalize_country(national), country_rows, total)
                         if home else None),
            "elapsed": max((elapsed_end - first).days + 1, 0)}


# ---------- routes ----------

def register_routes(app):

    # --- auth ---

    @app.route("/signup", methods=["GET", "POST"])
    def signup():
        if current_user.is_authenticated:
            return redirect(url_for("index"))
        if request.method == "POST":
            purge_unverified()
            email = request.form.get("email", "").strip().lower()
            password = request.form.get("password", "")
            confirm = request.form.get("confirm", "")
            # The same answer whether or not the address has an account, so sign up cannot
            # be used to find out who uses Nomad Life. The mailbox learns the rest.
            sent = (f"We sent an email to {email}. Open the link in it within "
                    f"{VERIFY_MINUTES} minutes to continue.")
            if honeypot_filled():
                # A bot: the usual answer, so it learns nothing, but no account and no email.
                current_app.logger.warning("Sign up refused by the honeypot from %s", client_ip())
                flash(sent, "info")
                return redirect(url_for("login"))
            if not valid_email(email):
                flash("Please enter a valid email address.", "error")
            elif problem := password_problem(password, confirm, breaches=False):
                flash(problem, "error")
            elif not captcha_passed():
                # Before the limit, so a person who missed the box does not use up attempts.
                flash(CAPTCHA_MESSAGE, "error")
                return captcha_page("auth/signup.html", 400)
            elif dotted_gmail(email):
                # A bot's dot trick address: the usual answer, but no account and no email.
                current_app.logger.warning("Sign up refused for a dotted Gmail address from %s",
                                           client_ip())
                flash(sent, "info")
                return redirect(url_for("login"))
            else:
                wait, scope, _attempt = take_attempt("signup")
                if wait:
                    flash(too_many_message(wait, scope, "sign ups"), "error")
                    return captcha_page("auth/signup.html", 429)
                # Checked for every address, known or not, so the answer reveals nothing.
                problem = password_problem(password, confirm)
                if problem:
                    flash(problem, "error")
                    return captcha_page("auth/signup.html")
                old = db.query("SELECT * FROM users WHERE email = ?", (email,), one=True)
                # Hashed for every address, and every email sent after answering (as for Forgot
                # password): a known address must not answer sooner or later than a new one.
                pw_hash = hash_password(password)
                if not old:
                    with db.transaction() as conn:
                        old = conn.execute("SELECT * FROM users WHERE email = ?",
                                           (email,)).fetchone()
                        if not old:
                            uid = conn.execute(
                                "INSERT INTO users (email, password_hash, email_sent_at, "
                                "signup_ip) VALUES (?, ?, CURRENT_TIMESTAMP, ?)",
                                (email, pw_hash, client_ip())).lastrowid
                if old and (old["verified_at"] is not None or old["disabled"]):
                    # Its own limit, not the account's email cooldown (email_allowed): anyone
                    # can sign up with this address, and spending the cooldown every minute
                    # would make the owner's "Forgot password" silently send nothing.
                    if not old["disabled"] and not take_attempt("exists", email)[0]:
                        send_template_email(email, "You already have a Nomad Life account",
                                            "account_exists", background=True,
                                            email=email, link=email_link("login"),
                                            forgot_link=email_link("forgot"))
                    flash(sent, "info")
                    return redirect(url_for("login"))
                if old:
                    # A sign up for this address is already waiting. Never replace it: whoever
                    # signs up again could be a stranger choosing the password. Instead the
                    # mailbox gets a link to choose the password, which also confirms.
                    if not email_allowed(old["id"]):
                        flash(sent, "info")
                        return redirect(url_for("login"))
                    # Earlier confirmation links stop working: only the mailbox owner, through
                    # the link below, decides the password now. Only while it still waits: it
                    # may have been confirmed while the password was hashed, and a confirmed
                    # account must not be signed out everywhere and asked to finish signing up.
                    if not db.execute_rowcount("UPDATE users SET session_version = "
                                               "session_version + 1 WHERE id = ? AND "
                                               "verified_at IS NULL", (old["id"],)):
                        release_email_wait(old["id"])
                        flash(sent, "info")
                        return redirect(url_for("login"))
                    old = db.query("SELECT * FROM users WHERE id = ?", (old["id"],), one=True)
                    if not send_password_link(old, "finish_signup",
                                              "Finish setting up your Nomad Life account",
                                              background=True):
                        flash("We could not send the email. Please try again in a few minutes.",
                              "error")
                        return captcha_page("auth/signup.html")
                    flash(sent, "info")
                    return redirect(url_for("login"))
                row = db.query("SELECT * FROM users WHERE id = ?", (uid,), one=True)
                # Nothing sent: the account cannot be confirmed, so it gives way at once.
                if not send_verification(row, background=True, on_failure=lambda: db.execute(
                        "DELETE FROM users WHERE id = ? AND verified_at IS NULL", (uid,))):
                    db.execute("DELETE FROM users WHERE id = ? AND verified_at IS NULL", (uid,))
                    flash("We could not send the confirmation email. Please try again in a few "
                          "minutes.", "error")
                    return captcha_page("auth/signup.html")
                flash(sent, "info")
                return redirect(url_for("login"))
        return captcha_page("auth/signup.html")

    @app.route("/verify/<token>", methods=["GET", "POST"])
    def verify(token):
        purge_unverified()
        try:
            data = serializer("email-verify").loads(token, max_age=VERIFY_MINUTES * 60)
        except SignatureExpired as exc:
            uid = expired_payload(serializer("email-verify"), exc).get("uid")
            done = db.query("SELECT email FROM users WHERE id = ? AND verified_at IS NOT NULL",
                            (uid,), one=True) if uid else None
            if done:  # the link worked earlier and was opened again (the address may have
                # changed since: never show the current one to whoever reads the old mailbox)
                flash("This account is already confirmed. Please sign in.", "info")
                return redirect(url_for("index" if current_user.is_authenticated else "login"))
            flash("This confirmation link has expired, so the account was removed. Please sign "
                  "up again.", "error")
            return redirect(url_for("signup"))
        except BadSignature:
            flash("This confirmation link is not valid.", "error")
            return redirect(url_for("signup"))
        row = db.query("SELECT * FROM users WHERE id = ?", (data.get("uid"),), one=True)
        signed_in = current_user.is_authenticated
        if row and row["verified_at"] is not None:
            if signed_in and current_user.id == row["id"]:
                flash("Your email is already confirmed.", "info")
                return redirect(url_for("index"))
            flash("This account is already confirmed. "
                  + ("To use it, sign out and sign in with it." if signed_in else "Please sign in."),
                  "info")
            return redirect(url_for("index" if signed_in else "login"))
        if not row and data.get("c"):
            try:
                expired = verify_deadline(data["c"]) <= datetime.now(timezone.utc)
            except (TypeError, ValueError):
                expired = False
            if expired:
                flash("This confirmation link has expired, so the account was removed. Please "
                      "sign up again.", "error")
                return redirect(url_for("signup"))
        if row and row["disabled"]:
            flash("This account is disabled. Please contact the administrator.", "error")
            return redirect(url_for("login"))
        # A later sign up attempt for this address raises the version, so a confirmation link
        # sent before it (possibly for a stranger's password) stops working.
        if (not row or password_fingerprint(row["password_hash"]) != data.get("h")
                or data.get("v", 0) != row["session_version"]):
            flash("This confirmation link is no longer valid. If you signed up more than once, "
                  "use the link in the newest email; otherwise, sign up again.", "error")
            return redirect(url_for("signup"))
        if request.method == "GET":
            # Company mail scanners open every link in incoming mail. Opening the link must not
            # confirm, or accounts a bot signed up with other people's addresses would stay:
            # only the button does, and unconfirmed accounts are removed after VERIFY_MINUTES.
            return render_template("auth/verify.html", email=row["email"],
                                   minutes=minutes_left(row))
        # The checks above again in the write: the account may have been removed (20 minutes
        # passed) or signed up again meanwhile, and the same link pressed twice confirms once.
        if not db.execute_rowcount(
                "UPDATE users SET verified_at = CURRENT_TIMESTAMP WHERE id = ? AND verified_at IS "
                "NULL AND session_version = ? AND password_hash = ?",
                (row["id"], row["session_version"], row["password_hash"])):
            again = db.query("SELECT verified_at FROM users WHERE id = ?", (row["id"],), one=True)
            if again and again["verified_at"]:
                flash("This account is already confirmed. Please sign in.", "info")
                return redirect(url_for("index" if signed_in else "login"))
            flash("This confirmation link is no longer valid. If you signed up more than once, "
                  "use the link in the newest email; otherwise, sign up again.", "error")
            return redirect(url_for("signup"))
        audit("account_confirmed", row["id"], row["email"])
        if signed_in:  # confirmed from a browser signed in to another account
            flash(f"{row['email']} is confirmed. To use that account, sign out and sign in "
                  "with it.", "success")
            return redirect(url_for("index"))
        flash("Your email is confirmed. Please sign in to start.", "success")
        return redirect(url_for("login"))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if current_user.is_authenticated:
            return redirect(url_for("index"))
        if request.method == "POST":
            purge_unverified()
            # Every failure is recorded under the typed address, so a longer one than any
            # account can have (valid_email: 254) is cut: a form field can hold 500 KB.
            email = request.form.get("email", "").strip().lower()[:255]
            device = device_for(email)
            wait, scope, attempt = take_attempt("fail", email, device)
            if wait:
                flash(too_many_message(wait, scope, "failed sign in attempts")
                      + ("" if scope == "ip" else " You can also reset your password."), "error")
                return render_template("auth/login.html"), 429
            row = db.query("SELECT * FROM users WHERE email = ?", (email,), one=True)
            if password_matches(row["password_hash"] if row else None,
                                request.form.get("password", "")):
                forgive(attempt, email, device)
                if row["disabled"]:
                    flash("This account is disabled. Please contact the administrator.", "error")
                    return render_template("auth/login.html")
                if row["verified_at"] is None and row["session_version"]:
                    # Someone signed up again for this address, so the password on this row may
                    # be a stranger's: only the mailbox's choose-a-password link can activate it.
                    flash(f"Please use the link we emailed to {email} to choose your password "
                          "and activate the account.", "info")
                    return render_template("auth/login.html")
                if row["verified_at"] is None:
                    if not email_allowed(row["id"]):
                        flash(f"Please confirm your email first, with the link we sent to {email} "
                              "a moment ago.", "info")
                    elif send_verification(row):
                        flash(f"Please confirm your email first. We sent a new link to {email}; "
                              f"it works for {plural(minutes_left(row), 'more minute')}.", "info")
                    else:
                        release_email_wait(row["id"])
                        flash("Please confirm your email first, with the link we sent when you "
                              "signed up.", "error")
                    return render_template("auth/login.html")
                remember = bool(request.form.get("remember"))
                next_url = safe_next(request.args.get("next", "")) or url_for("index")
                if has_two_factor(row):
                    # The password was right; the code from the authenticator app or a passkey
                    # comes next. Nothing is signed in until then.
                    session["tfa"] = {"uid": row["id"], "h": password_fingerprint(row["password_hash"]),
                                      "v": row["session_version"], "remember": remember,
                                      "next": next_url, "t": int(time.time())}
                    return redirect(url_for("login_code"))
                return finish_sign_in(row, remember, next_url)
            if row:
                audit("sign_in_failed", row["id"], row["email"])
            flash("Invalid email or password.", "error")
        return render_template("auth/login.html")

    def finish_sign_in(row, remember, next_url, detail=""):
        # The row was read before the password check (slow): the account may have been deleted
        # (the fake account cleanup takes exactly the never signed in ones) or disabled since.
        gone = not db.execute_rowcount(
            "UPDATE users SET last_login_at = CURRENT_TIMESTAMP, last_login_ip = ? "
            "WHERE id = ? AND disabled = 0", (client_ip(), row["id"]))
        if not gone:
            # A new form token with the new session: one planted before sign in (by a sibling
            # subdomain that can set cookies) must not stay valid for the signed in account.
            session.pop("csrf_token", None)
            try:
                sign_in_user(row, remember)
            except db.IntegrityError:  # deleted between the two writes
                gone = True
        if gone:
            session.pop("tfa", None)
            flash("Invalid email or password.", "error")
            return redirect(url_for("login"))
        audit("sign_in", row["id"], row["email"], detail)
        return remember_device(redirect(next_url), row["email"])

    def pending_two_factor():
        """(pending, row) of the sign in waiting for its second step, or (None, None) when
        there is none, or it is stale: too old, or the password, sessions or two-factor
        changed meanwhile."""
        pending = session.get("tfa")
        if not isinstance(pending, dict):
            return None, None
        row = db.query("SELECT * FROM users WHERE id = ?", (pending.get("uid"),), one=True)
        if (not row or row["disabled"] or not has_two_factor(row)
                or time.time() - pending.get("t", 0) > TOTP_PENDING_SECONDS
                or password_fingerprint(row["password_hash"]) != pending.get("h")
                or row["session_version"] != pending.get("v")):
            session.pop("tfa", None)
            return None, None
        return pending, row

    def login_code_page(row, status=200):
        return render_template("auth/login_code.html", has_totp=bool(row["totp_secret"]),
                               has_passkeys=bool(user_passkeys(row["id"]))), status

    @app.route("/login/code", methods=["GET", "POST"])
    def login_code():
        """Second step of signing in to an account with two-factor sign in turned on: a code
        from the authenticator app, or a passkey (login_passkey)."""
        if current_user.is_authenticated:
            return redirect(url_for("index"))
        pending, row = pending_two_factor()
        if row is None:
            flash("Please sign in again.", "info")
            return redirect(url_for("login"))
        if request.method == "POST":
            wait, scope, attempt = take_attempt("code", row["email"])
            if wait:
                flash(too_many_message(wait, scope, "wrong codes"), "error")
                return login_code_page(row, 429)
            step = totp_match(row["totp_secret"], request.form.get("code"), row["totp_step"])
            if step is not None and use_totp_step(row["id"], step):
                clear_code_failures(row["email"], attempt)
                session.pop("tfa", None)
                return finish_sign_in(row, pending.get("remember", False),
                                      safe_next(pending.get("next", "")) or url_for("index"),
                                      "with two-factor code")
            audit("sign_in_code_failed", row["id"], row["email"])
            flash("That code is not correct, or was already used. Please enter the current code "
                  "from your authenticator app.", "error")
        return login_code_page(row)

    def json_answer(data, status=200):
        resp = Response(data if isinstance(data, str) else json.dumps(data), status=status,
                        mimetype="application/json")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/login/passkey/options", methods=["POST"])
    def login_passkey_options():
        """What the browser needs to sign with one of the account's passkeys (JSON)."""
        if current_user.is_authenticated:
            return json_answer({"error": "You are already signed in.", "reload": True}, 400)
        pending, row = pending_two_factor()
        if row is None:
            return json_answer({"error": "Please sign in again.", "reload": True}, 400)
        keys = user_passkeys(row["id"])
        if not keys:
            return json_answer({"error": "This account has no passkey. Use the code from your "
                                         "authenticator app."}, 400)
        rp_id, _origin = passkey_site()
        options = webauthn.generate_authentication_options(
            rp_id=rp_id, allow_credentials=passkey_descriptors(keys),
            user_verification=UserVerificationRequirement.PREFERRED,
            timeout=PASSKEY_CEREMONY_SECONDS * 1000)
        pending["pk"] = new_passkey_challenge(row["id"], "sign_in", options.challenge)
        session["tfa"] = pending
        return json_answer(options_to_json(options))

    @app.route("/login/passkey", methods=["POST"])
    def login_passkey():
        """Second step of signing in with a passkey: the browser's signature, checked against
        the passkey's public key and the challenge of login_passkey_options."""
        if current_user.is_authenticated:
            return redirect(url_for("index"))
        pending, row = pending_two_factor()
        if row is None:
            flash("Please sign in again.", "info")
            return redirect(url_for("login"))
        wait, scope, attempt = take_attempt("code", row["email"])
        if wait:
            flash(too_many_message(wait, scope, "failed second steps"), "error")
            return login_code_page(row, 429)
        challenge = pending.pop("pk", None)
        session["tfa"] = pending
        credential = credential_from_form()
        key = credential and db.query(
            "SELECT * FROM passkeys WHERE credential_id = ? AND user_id = ?",
            (credential["id"], row["id"]), one=True)
        verified = None
        # The challenge is spent first, whatever follows: a signature works at most once.
        if key and use_passkey_challenge(row["id"], "sign_in", challenge):
            rp_id, origin = passkey_site()
            try:
                verified = webauthn.verify_authentication_response(
                    credential=credential, expected_challenge=base64url_to_bytes(challenge),
                    expected_rp_id=rp_id, expected_origin=origin,
                    credential_public_key=key["public_key"],
                    credential_current_sign_count=key["sign_count"])
            except (WebAuthnException, ValueError, TypeError, KeyError) as exc:
                current_app.logger.warning("Passkey sign in refused: %s", exc)
        # The counter moves only from the value checked: two uses of one signature (or of a
        # copied authenticator) at once cannot both pass.
        if verified is not None and db.execute_rowcount(
                "UPDATE passkeys SET sign_count = ?, last_used_at = CURRENT_TIMESTAMP "
                "WHERE id = ? AND sign_count = ?",
                (verified.new_sign_count, key["id"], key["sign_count"])):
            clear_code_failures(row["email"], attempt)
            session.pop("tfa", None)
            return finish_sign_in(row, pending.get("remember", False),
                                  safe_next(pending.get("next", "")) or url_for("index"),
                                  "with passkey")
        audit("sign_in_passkey_failed", row["id"], row["email"])
        flash("That passkey was not accepted. Please try again"
              + (", or use the code from your authenticator app." if row["totp_secret"] else "."),
              "error")
        return login_code_page(row)

    @app.route("/logout", methods=["POST"])
    def logout():
        sign_out()
        flash("You have been signed out.", "info")
        return redirect(url_for("login"))

    @app.route("/forgot", methods=["GET", "POST"])
    def forgot():
        if request.method == "POST":
            purge_unverified()
            email = request.form.get("email", "").strip().lower()
            answer = "If that email is registered, a reset link is on its way."
            if honeypot_filled():
                current_app.logger.warning("Reset request refused by the honeypot from %s",
                                           client_ip())
                flash(answer, "info")
                return redirect(url_for("login"))
            if not captcha_passed():
                flash(CAPTCHA_MESSAGE, "error")
                return captcha_page("auth/forgot.html", 400)
            wait, scope, _attempt = take_attempt("forgot")
            if wait:
                flash(too_many_message(wait, scope, "reset requests"), "error")
                return captcha_page("auth/forgot.html", 429)
            def send_link():
                row = db.query("SELECT * FROM users WHERE email = ?", (email,), one=True)
                if row and not row["disabled"] and email_allowed(row["id"]):
                    send_password_link(row, "reset", "Reset your Nomad Life password")

            # Looked up and sent after answering, for every address: an unknown one, which
            # sends nothing, must not answer sooner than a registered one (seconds when Gmail
            # was awaited, still half a millisecond while the email was claimed and rendered).
            after_answer(send_link)
            flash(answer, "info")
            return redirect(url_for("login"))
        return captcha_page("auth/forgot.html")

    @app.route("/reset/<token>", methods=["GET", "POST"])
    def reset(token):
        purge_unverified()
        try:
            data = serializer().loads(token, max_age=RESET_TOKEN_MAX_AGE)
        except SignatureExpired:
            flash("This reset link has expired. Please request a new one.", "error")
            return redirect(url_for("forgot"))
        except BadSignature:
            flash("This reset link is not valid.", "error")
            return redirect(url_for("forgot"))
        row = db.query("SELECT * FROM users WHERE id = ?", (data.get("uid"),), one=True)
        if not row:
            flash("This reset link is no longer valid.", "error")
            return redirect(url_for("forgot"))
        if password_fingerprint(row["password_hash"]) != data.get("h"):
            flash("This reset link has already been used.", "error")
            return redirect(url_for("forgot"))
        if data.get("e") != row["email"]:  # the email changed since: the old mailbox has no say
            flash("This reset link is no longer valid. Please request a new one.", "error")
            return redirect(url_for("forgot"))
        if row["disabled"]:
            flash("This account is disabled. Please contact the administrator.", "error")
            return redirect(url_for("login"))
        if request.method == "POST":
            password = request.form.get("password", "")
            problem = password_problem(password, request.form.get("confirm", ""))
            if problem:
                flash(problem, "error")
            else:
                new_hash = hash_password(password)
                with db.transaction() as conn:
                    # The link came by email, so it also confirms an account still waiting for
                    # it. Only while the password is still the one the link was made for: two
                    # submits at once (two tabs) must not both succeed. And only while the
                    # email is the one checked above: once it changed, the old mailbox has no say.
                    used = conn.execute(
                        "UPDATE users SET password_hash = ?, verified_at = COALESCE(verified_at, "
                        "CURRENT_TIMESTAMP), pending_email = NULL "
                        "WHERE id = ? AND password_hash = ? AND email = ?",
                        (new_hash, row["id"], row["password_hash"], row["email"])).rowcount
                    if used:
                        # Proving the mailbox ends a lock from wrong guesses (by anyone),
                        # also the one of each browser the account signed in from.
                        device_prefix = f"device:{row['email']}:"
                        conn.execute("DELETE FROM auth_events WHERE kind = 'fail' AND (key = ? "
                                     "OR substr(key, 1, ?) = ?)",
                                     (f"email:{row['email']}", len(device_prefix), device_prefix))
                        # The new password already ends every session; forget their rows too.
                        conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (row["id"],))
                if not used:
                    # What changed while the new password was hashed, in the words the checks
                    # above use: the account removed (a sign up whose 20 minutes ran out), the
                    # same link used in another tab, or the email changed.
                    now = db.query("SELECT password_hash FROM users WHERE id = ?", (row["id"],),
                                   one=True)
                    flash("This reset link is no longer valid." if now is None
                          else "This reset link has already been used."
                          if now["password_hash"] != row["password_hash"]
                          else "This reset link is no longer valid. Please request a new one.",
                          "error")
                    return redirect(url_for("forgot"))
                if row["verified_at"] is None:
                    # The first password of an account still waiting for confirmation: this
                    # completes the sign up, it does not change anything the owner had.
                    audit("account_confirmed", row["id"], row["email"])
                else:
                    audit("password_reset", row["id"], row["email"])
                    security_alert(row["email"], "The password of your Nomad Life account was "
                                   "reset with a link sent to this address.")
                flash("Your password has been updated. Please sign in.", "success")
                if row["verified_at"] is not None:  # the main message first, then what it ended
                    secure_account_links(row["id"], row["email"])
                return redirect(url_for("login"))
        return render_template("auth/reset.html", token=token)

    # --- workspace ---

    @app.route("/")
    def landing():
        return render_template("landing.html", plans=plan_catalog(), guides=GUIDES,
                               # the calendar screenshot of the docs (its size, for the layout)
                               calendar_shot=docs_shots.get("calendar", [1120, 926]))

    def guide_page_data(page_url, guide=None):
        """JSON-LD of /guides (a collection) or of one guide (an article), with a breadcrumb
        and the Organization of every public page."""
        meta = site_meta()
        home = meta["url"]
        org = meta["structured_data"]["@graph"][0]
        index_url = meta["base"] + url_for("guides")
        crumbs = [{"@type": "ListItem", "position": 1, "name": "Nomad Life", "item": home},
                  {"@type": "ListItem", "position": 2, "name": "Guides", "item": index_url}]
        if guide:
            crumbs.append({"@type": "ListItem", "position": 3, "name": guide["title"],
                           "item": page_url})
            page = {"@type": "Article", "@id": page_url + "#article", "url": page_url,
                    "headline": guide["title"], "description": guide["description"],
                    "datePublished": guide["updated"], "dateModified": guide["updated"],
                    "inLanguage": "en", "image": meta["image"],
                    "author": {"@type": "Person", "name": "Paolo Diomede",
                               "url": "https://x.com/pdiomede"},
                    "publisher": {"@id": home + "#organization"},
                    "mainEntityOfPage": page_url, "breadcrumb": {"@id": page_url + "#breadcrumb"}}
        else:
            page = {"@type": "CollectionPage", "@id": page_url + "#page", "url": page_url,
                    "name": "Guides for digital nomads", "description": GUIDES_DESCRIPTION,
                    "inLanguage": "en", "publisher": {"@id": home + "#organization"},
                    "breadcrumb": {"@id": page_url + "#breadcrumb"},
                    "hasPart": [{"@type": "Article", "headline": g["title"],
                                 "url": meta["base"] + url_for("guide", slug=g["slug"])}
                                for g in GUIDES]}
        return {"@context": "https://schema.org",
                "@graph": [org, page, {"@type": "BreadcrumbList", "@id": page_url + "#breadcrumb",
                                       "itemListElement": crumbs}]}

    def legal_page(endpoint):
        page = LEGAL_PAGES[endpoint]
        page_url = app.config["APP_BASE_URL"].rstrip("/") + url_for(endpoint)
        return render_template(f"legal/{endpoint}.html", page=page, page_url=page_url,
                               refund_days=REFUND_DAYS, audit_days=AUDIT_DAYS,
                               verify_minutes=VERIFY_MINUTES, idle_days=SESSION_IDLE_DAYS,
                               support_email=SUPPORT_EMAIL)

    @app.route("/terms")
    def terms():
        return legal_page("terms")

    @app.route("/privacy")
    def privacy():
        return legal_page("privacy")

    @app.route("/refunds")
    def refunds():
        return legal_page("refunds")

    @app.route("/security")
    def security():
        return legal_page("security")

    @app.route("/guides")
    def guides():
        """Public guides on day counting and tax residency, indexable like /docs."""
        page_url = app.config["APP_BASE_URL"].rstrip("/") + url_for("guides")
        return render_template("guides/index.html", guides=GUIDES, page_url=page_url,
                               page_data=guide_page_data(page_url), threshold=RESIDENCE_THRESHOLD)

    @app.route("/guides/<slug>")
    def guide(slug):
        found = GUIDES_BY_SLUG.get(slug)
        if not found:
            abort(404)
        page_url = app.config["APP_BASE_URL"].rstrip("/") + url_for("guide", slug=slug)
        return render_template(f"guides/{slug}.html", guide=found, guides=GUIDES,
                               page_url=page_url, page_data=guide_page_data(page_url, found),
                               threshold=RESIDENCE_THRESHOLD)

    docs_shots_file = os.path.join(app.static_folder, "img", "docs", "shots.json")
    try:
        with open(docs_shots_file, encoding="utf-8") as fh:
            docs_shots = json.load(fh)  # {name: [width, height]}, from scripts/docs_screenshots.py
    except (OSError, ValueError):
        docs_shots = {}

    @app.route("/docs")
    def docs():
        """How to use the app, public and indexable like the landing page. Every number on it
        comes from the settings below, so it never contradicts the app."""
        return render_template(
            "docs.html", toc=DOCS_TOC, shots=docs_shots, support_email=SUPPORT_EMAIL,
            docs_url=app.config["APP_BASE_URL"].rstrip("/") + url_for("docs"),
            plans=plan_catalog(), threshold=RESIDENCE_THRESHOLD,
            verify_minutes=VERIFY_MINUTES, notes_max=NOTES_MAX, place_max=PLACE_MAX,
            favorites_max=FAVORITES_MAX,
            movements_max=MOVEMENTS_MAX, receipts_year_max=RECEIPTS_YEAR_MAX,
            receipts_account_max=RECEIPTS_ACCOUNT_MAX, per_page_options=PER_PAGE_OPTIONS,
            fail_limit=LIMITS[("fail", "email")], limit_minutes=LIMIT_WINDOW_MINUTES,
            code_limit=LIMITS[("code", "email")],
            passkeys_max=PASSKEYS_MAX, refund_days=REFUND_DAYS, delegates_max=DELEGATES_MAX,
            remember_days=app.config["REMEMBER_COOKIE_DURATION"].days,
            reset_minutes=RESET_TOKEN_MAX_AGE // 60, email_change_minutes=EMAIL_CHANGE_MAX_AGE // 60,
            revert_days=EMAIL_REVERT_MAX_AGE // 86400, idle_days=SESSION_IDLE_DAYS,
            photo_megapixels=PHOTO_MAX_AREA // 1_000_000, photo_min_side=PHOTO_MIN_SIDE,
            photo_shrink_mb=PHOTO_SHRINK_BYTES // MB, photo_max_megapixels=PHOTO_MAX_PIXELS // 1_000_000,
            document_kinds=DOCUMENT_KINDS,
            open_tickets_max=OPEN_TICKETS_MAX, ticket_body_max=TICKET_BODY_MAX,
            ticket_kinds=TICKET_KINDS, audit_days=AUDIT_DAYS)

    @app.route("/robots.txt")
    def robots_txt():
        base = app.config["APP_BASE_URL"].rstrip("/")
        lines = ["User-agent: *", "Allow: /"] + [f"Disallow: {p}" for p in PRIVATE_PATHS]
        lines += ["", f"Sitemap: {base}{url_for('sitemap_xml')}", ""]
        return Response("\n".join(lines), mimetype="text/plain")

    @app.route("/.well-known/security.txt")
    def security_txt():
        """How to report a vulnerability (RFC 9116); Expires always lies ahead."""
        base = app.config["APP_BASE_URL"].rstrip("/")
        expires = (datetime.now(timezone.utc) + timedelta(days=SECURITY_TXT_DAYS)).strftime(
            "%Y-%m-%dT00:00:00Z")
        lines = [f"Contact: mailto:{SUPPORT_EMAIL}", f"Expires: {expires}",
                 "Preferred-Languages: en",
                 f"Canonical: {base}{url_for('security_txt')}",
                 f"Policy: {base}{url_for('security')}", ""]
        return Response("\n".join(lines), mimetype="text/plain")

    @app.route("/sitemap.xml")
    def sitemap_xml():
        base = app.config["APP_BASE_URL"].rstrip("/")
        # The public pages: the landing page, the documentation and the guides.
        urls = []
        for endpoint, template, priority in (("landing", "landing.html", "1.0"),
                                             ("docs", "docs.html", "0.8")):
            path = os.path.join(app.root_path, app.template_folder, template)
            lastmod = date.fromtimestamp(os.path.getmtime(path)).isoformat()
            urls.append(f"  <url><loc>{escape(base + url_for(endpoint))}</loc>"
                        f"<lastmod>{lastmod}</lastmod><changefreq>monthly</changefreq>"
                        f"<priority>{priority}</priority></url>\n")
        # The guides: their index (as new as the newest guide) and each one.
        newest = max(g["updated"] for g in GUIDES)
        urls.append(f"  <url><loc>{escape(base + url_for('guides'))}</loc>"
                    f"<lastmod>{newest}</lastmod><changefreq>monthly</changefreq>"
                    f"<priority>0.7</priority></url>\n")
        for g in GUIDES:
            urls.append(f"  <url><loc>{escape(base + url_for('guide', slug=g['slug']))}</loc>"
                        f"<lastmod>{g['updated']}</lastmod><changefreq>monthly</changefreq>"
                        f"<priority>0.7</priority></url>\n")
        for endpoint, page in LEGAL_PAGES.items():
            urls.append(f"  <url><loc>{escape(base + url_for(endpoint))}</loc>"
                        f"<lastmod>{page['updated']}</lastmod><changefreq>yearly</changefreq>"
                        f"<priority>0.3</priority></url>\n")
        xml = ('<?xml version="1.0" encoding="UTF-8"?>\n'
               '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
               + "".join(urls) + "</urlset>\n")
        return Response(xml, mimetype="application/xml")

    @app.route("/app")
    @login_required
    def index():
        years = db.query("SELECT year FROM years WHERE user_id = ? ORDER BY year DESC",
                         (current_user.id,))
        if not years:
            # Someone who only views other accounts (an accountant) lands on those; an
            # invitation alone does not stop a new account from starting its own year.
            shares = shared_counts(current_user)
            if shares and shares["total"] > shares["pending"]:
                return redirect(url_for("shared"))
            return redirect(url_for("new_year"))
        wanted = date.today().year
        pick = wanted if any(r["year"] == wanted for r in years) else years[0]["year"]
        return redirect(url_for("dashboard", year=pick))

    @app.route("/plan")
    @login_required
    def plan():
        mine = current_plan()
        row = db.query("SELECT stripe_customer_id FROM users WHERE id = ?", (current_user.id,),
                       one=True)
        sub = db.query("SELECT * FROM subscriptions WHERE user_id = ? ORDER BY id DESC LIMIT 1",
                       (current_user.id,), one=True)
        g.billing_forms = True  # BILLING_CSP: Upgrade and Manage billing go on to Stripe
        return render_template("plan.html", plan=mine, upgrade=next_plan(mine["key"]),
                               subscription=sub, paying=open_subscription(current_user.id),
                               plans_by_key={p["key"]: p for p in plan_catalog()},
                               has_customer=bool(row and row["stripe_customer_id"]),
                               paid=request.args.get("paid") == "1")

    def site_base():
        return (app.config["APP_BASE_URL"] or request.host_url).rstrip("/")

    @app.route("/billing/checkout", methods=["POST"])
    @login_required
    def billing_checkout():
        """Start paying for a plan: Stripe's hosted Checkout, for this account (set here, never
        by the form), yearly, with tax worked out by Stripe Tax."""
        if not billing_on():
            flash("Online payment is not available yet.", "info")
            return redirect(url_for("plan"))
        key = request.form.get("plan", "")
        if key not in PLANS or key == "free":
            abort(400)
        row = db.query("SELECT * FROM users WHERE id = ?", (current_user.id,), one=True)
        if plan_rank(row["plan"]) >= plan_rank(key):
            flash(f"You are already on {plan_named(row['plan'])['name']}.", "info")
            return redirect(url_for("plan"))
        if open_subscription(row["id"]):
            flash("You already have a plan with us. Switch or renew it with Manage billing.",
                  "info")
            return redirect(url_for("plan"))
        if billing_limited():
            return redirect(url_for("plan"))
        customer, customer_renewed = row["stripe_customer_id"], False
        if customer:
            # Asked of Stripe, not only of the subscriptions table: a payment whose webhook is
            # late (or blocked on its way) is not stored yet, and the Upgrade button still
            # shows, so a second click would make a second yearly subscription.
            listed = stripe_api("GET", "subscriptions?" + urlencode(
                {"customer": customer, "status": "all", "limit": 20}))
            if listed is None and stripe_customer_gone(row["id"], customer):
                customer, customer_renewed = None, True  # nothing to find under a new one
            elif listed is None:
                flash("The payment page could not be opened. Please try again in a few "
                      "minutes.", "error")
                return redirect(url_for("plan"))
            elif any(isinstance(s, dict) and s.get("status") in OPEN_STATUSES
                     for s in listed.get("data") or []):
                flash("You already have a plan with us. If you just paid, it shows here within "
                      "a minute. Switch or renew it with Manage billing.", "info")
                return redirect(url_for("plan"))
        customer = customer or new_stripe_customer(row, retry=customer_renewed)
        if not customer:
            flash("The payment page could not be opened. Please try again in a few minutes.",
                  "error")
            return redirect(url_for("plan"))
        base = site_base()
        price = {v: k for k, v in price_plans().items()}[key]
        terms, refunds_url = base + url_for("terms"), base + url_for("refunds")
        session_args = {
            "mode": "subscription", "customer": customer,
            "line_items": [{"price": price, "quantity": 1}],
            "client_reference_id": row["id"],
            "metadata": {"user_id": row["id"]},
            "subscription_data": {"metadata": {"user_id": row["id"]}},
            "automatic_tax": {"enabled": True},
            "tax_id_collection": {"enabled": True},
            "customer_update": {"address": "auto", "name": "auto"},
            "billing_address_collection": "required",
            # A checkbox the customer must tick, recorded on the session (consent), rather than
            # a line of text: the terms, the refund policy and the plan starting at once (EU
            # buyers give up the withdrawal period of a service already started).
            "consent_collection": {"terms_of_service": "required"},
            "custom_text": {
                "terms_of_service_acceptance": {"message": (
                    f"I agree to the [Terms]({terms}) and the [Refund Policy]({refunds_url}), "
                    "and want my plan to start at once.")},
                "submit": {"message": "Your plan renews every year until you cancel it with "
                                      "Manage billing on your plan page."}},
            "success_url": base + url_for("plan") + "?paid=1",
            "cancel_url": base + url_for("plan"),
        }
        # Up to two known refusals are mended, in whichever order Stripe reports them.
        for _ in range(3):
            session_obj = stripe_api("POST", "checkout/sessions", session_args,
                                     idempotency_key=f"nl-checkout-{row['id']}-{uuid.uuid4().hex}")
            if session_obj is not None:
                break
            if not customer_renewed and stripe_customer_gone(row["id"], customer):
                # Made in test mode before the live keys, or deleted in Stripe's dashboard.
                customer_renewed = True
                customer = new_stripe_customer(row, retry=True)
                if not customer:
                    break
                session_args["customer"] = customer
            elif ("consent_collection" in session_args
                  and "terms of service" in g.get("stripe_error", "").lower()):
                # Stripe asks for the agreement only once the account's public details name a
                # terms of service URL: until someone sets it, take the payment with the text
                # alone.
                current_app.logger.error("Stripe checkout without the terms checkbox: set the "
                                         "Terms of service URL in Stripe's public details")
                session_args.pop("consent_collection")
                session_args["custom_text"] = {"submit": {"message": (
                    "Your plan starts at once and renews every year until you cancel. By paying "
                    f"you agree to the Terms and Refund Policy at {terms} and {refunds_url}.")}}
            else:
                break
        if not session_obj or not str(session_obj.get("url", "")).startswith("https://"):
            flash("The payment page could not be opened. Please try again in a few minutes.",
                  "error")
            return redirect(url_for("plan"))
        return redirect(session_obj["url"], 303)

    @app.route("/billing/status")
    @login_required
    def billing_status():
        """The account's plan now (the plan page waits for the webhook after paying)."""
        row = db.query("SELECT plan FROM users WHERE id = ?", (current_user.id,), one=True)
        return json_answer({"plan": row["plan"] if row else "free",
                            "paying": bool(open_subscription(current_user.id))})

    @app.route("/billing/portal", methods=["POST"])
    @login_required
    def billing_portal():
        """Stripe's customer portal: cancel, switch between Pro and Nomad+, card, invoices."""
        row = db.query("SELECT stripe_customer_id FROM users WHERE id = ?", (current_user.id,),
                       one=True)
        if not billing_on() or not row or not row["stripe_customer_id"]:
            flash("There is no billing account to manage yet.", "info")
            return redirect(url_for("plan"))
        if billing_limited():
            return redirect(url_for("plan"))
        portal = stripe_api("POST", "billing_portal/sessions", {
            "customer": row["stripe_customer_id"], "return_url": site_base() + url_for("plan")})
        if portal is None and stripe_customer_gone(current_user.id, row["stripe_customer_id"]):
            flash("There is no billing account to manage yet.", "info")
            return redirect(url_for("plan"))
        if not portal or not str(portal.get("url", "")).startswith("https://"):
            flash("Billing could not be opened. Please try again in a few minutes.", "error")
            return redirect(url_for("plan"))
        return redirect(portal["url"], 303)

    @app.route("/billing/webhook", methods=["POST"])
    def billing_webhook():
        """Stripe's events, signed with STRIPE_WEBHOOK_SECRET. Each event id is applied once
        (a retried delivery answers 200 and does nothing); an error answers 500 and rolls
        everything back, so Stripe sends it again."""
        if not billing_on():
            abort(404)
        if (request.content_length or 0) > BILLING_WEBHOOK_MAX:
            return Response("too large", 413)
        payload = request.get_data(cache=False)
        if len(payload) > BILLING_WEBHOOK_MAX:
            return Response("too large", 413)
        if not stripe_signature_ok(payload, request.headers.get("Stripe-Signature"),
                                   app.config["STRIPE_WEBHOOK_SECRET"]):
            return Response("bad signature", 400)
        try:
            event = json.loads(payload)
            event_id, kind = event["id"], event["type"]
            obj, created = event["data"]["object"], int(event.get("created") or 0)
        except (ValueError, KeyError, TypeError):
            return Response("bad event", 400)
        if kind.startswith("customer.subscription."):
            # Stripe does not promise the order of events (a created and an updated of the same
            # second can arrive swapped): apply the subscription as it is now, read from Stripe
            # before taking the write lock. Unreachable: 500, and Stripe sends the event again.
            sub_id = obj.get("id") if isinstance(obj, dict) else None
            if not isinstance(sub_id, str) or not re.fullmatch(r"sub_[A-Za-z0-9]+", sub_id):
                return Response("bad event", 400)
            latest = stripe_api("GET", f"subscriptions/{sub_id}")
            if not isinstance(latest, dict) or latest.get("id") != sub_id:
                return Response("try again", 500)
            obj = latest
        notices = []
        with db.transaction() as conn:
            if not conn.execute("INSERT OR IGNORE INTO billing_events (event_id, type) "
                                "VALUES (?, ?)", (str(event_id), str(kind))).rowcount:
                return Response("already handled", 200)
            if kind in ("customer.subscription.created", "customer.subscription.updated",
                        "customer.subscription.deleted"):
                changed = apply_subscription(conn, obj, created)
                if changed and changed[1] != changed[2]:
                    user_id, before, after = changed
                    user = conn.execute("SELECT email FROM users WHERE id = ?",
                                        (user_id,)).fetchone()
                    if plan_rank(after) == 0:
                        event_name = "plan_downgraded"
                    elif plan_rank(before) == 0:
                        event_name = "plan_upgraded"
                    else:
                        event_name = "plan_changed"
                    audit(event_name, user_id, user["email"],
                          f"{plan_named(before)['name']} to {plan_named(after)['name']}",
                          "Stripe", conn=conn, ip="")
                    notices.append((event_name, user["email"], before, after))
            elif kind == "checkout.session.completed":
                customer, ref = obj.get("customer"), str(obj.get("client_reference_id") or "")
                if isinstance(customer, str) and ref.isdigit():
                    conn.execute("UPDATE users SET stripe_customer_id = ? WHERE id = ? AND "
                                 "stripe_customer_id IS NULL", (customer, int(ref)))
            elif kind in ("invoice.paid", "invoice.payment_failed"):
                user = conn.execute("SELECT id, email FROM users WHERE stripe_customer_id = ?",
                                    (str(obj.get("customer") or ""),)).fetchone()
                if user and kind == "invoice.payment_failed":
                    audit("payment_failed", user["id"], user["email"], "", "Stripe", conn=conn,
                          ip="")
                    notices.append(("payment_failed", user["email"], None, None))
                elif user and obj.get("billing_reason") == "subscription_cycle":
                    audit("plan_renewed", user["id"], user["email"], "", "Stripe", conn=conn,
                          ip="")
        for event_name, email, before, after in notices:
            billing_notice(event_name, email, before, after)
        return Response("ok", 200)

    # Stripe signs it instead (stripe_signature_ok); CSRFProtect registers itself here.
    app.extensions["csrf"].exempt(billing_webhook)

    def billing_notice(event_name, email, before, after):
        """Tell the account's mailbox about its plan (never for a renewal: Stripe emails the
        receipt)."""
        link = site_base() + url_for("plan")
        if event_name == "payment_failed":
            subject, what = ("Your Nomad Life payment did not go through",
                             "We could not take the payment for your Nomad Life plan. Stripe "
                             "will try again over the next days; update your card with Manage "
                             "billing on your plan page so the plan stays on.")
        elif event_name == "plan_downgraded":
            subject, what = ("Your Nomad Life plan has ended",
                             f"Your {plan_named(before)['name']} plan has ended and your "
                             "account is on Free again. Your stays and receipts are kept; over "
                             "the Free storage, new uploads wait until you free some space.")
        elif plan_rank(after) < plan_rank(before):  # Nomad+ to Pro: no "welcome" for less
            subject, what = (f"Your Nomad Life plan is now {plan_named(after)['name']}",
                             f"Your account moved from {plan_named(before)['name']} to "
                             f"{plan_named(after)['name']}. Your stays and receipts are kept; "
                             "over the new storage, new uploads wait until you free some space.")
        else:
            subject, what = (f"Welcome to Nomad Life {plan_named(after)['name']}",
                             f"Your account is now on {plan_named(after)['name']}. Thank you "
                             "for your support. Stripe emails the receipt and invoice.")
        send_template_email(email, subject, "billing_notice", background=True, what=what,
                            link=link, company=COMPANY)

    @app.route("/year/new", methods=["GET", "POST"])
    @login_required
    def new_year():
        if request.method == "POST":
            try:
                year = int(request.form.get("year", ""))
            except ValueError:
                year = 0
            city = clean_place(request.form.get("base_city", ""))
            country = normalize_country(clean_place(request.form.get("base_country", "")))
            if not 1970 <= year <= 2100:
                flash("Please enter a valid year.", "error")
            elif not city or not country:
                flash("Base country and city are required.", "error")
            elif len(city) > PLACE_MAX or len(country) > PLACE_MAX:
                flash(f"Base country and city can be at most {PLACE_MAX} characters.", "error")
            else:
                try:
                    db.execute("INSERT INTO years (user_id, year, base_city, base_country) "
                               "VALUES (?, ?, ?, ?)", (current_user.id, year, city, country))
                except db.IntegrityError:  # UNIQUE (user_id, year)
                    same = db.query("SELECT 1 FROM years WHERE user_id = ? AND year = ? AND "
                                    "base_city = ? AND base_country = ?",
                                    (current_user.id, year, city, country), one=True)
                    if same:  # the form sent twice: the first one created it
                        flash(f"Year {year} is already created.", "info")
                        return redirect(url_for("dashboard", year=year))
                    flash(f"You already have a workspace for {year}.", "error")
                else:
                    flash(f"Year {year} created with base in {city}, {country}.", "success")
                    return redirect(url_for("dashboard", year=year))
        # Back to the year the "+ Year" tab was pressed on (?back=2026), or to the dashboard;
        # a first year has nowhere to go back to.
        back_year = request.args.get("back", type=int)
        owned = {r["year"] for r in db.query("SELECT year FROM years WHERE user_id = ?",
                                             (current_user.id,))}
        if back_year in owned:
            back = (url_for("dashboard", year=back_year), f"Back to {back_year}")
        elif owned:
            back = (url_for("index"), "Back to your dashboard")
        else:
            back = None
        # The year offered: this one, or the first after it the account does not have yet.
        default_year = date.today().year
        while default_year in owned:
            default_year += 1
        return render_template("year_new.html", default_year=default_year, back=back)

    @app.route("/year/<int:year>")
    @login_required
    def dashboard(year):
        year_row = get_year_or_404(year)
        fresh = request.args.get("refresh") == "1"
        # AUTO: the movements follow Google Calendar first (cached a minute, so a reload does
        # not wait on Google again); a sync that changed something says so.
        read, synced, category = auto_sync(year_row, fresh=fresh)
        if synced:
            flash(synced, category)
            year_row = get_year_or_404(year)  # its mode may have changed
        return render_year(year_row, read=read, fresh=fresh)

    def render_year(year_row, read=None, fresh=False, share=None):
        """A year's dashboard: the owner's own, or, with `share` (get_share_or_404()), the
        read only view of a delegate. The shared view never syncs, never reads Google (that
        would use the owner's token, and the Google calendar holds more than stays) and hides
        every control that changes something; the owner's colors and plan apply."""
        year = year_row["year"]
        owner_id = year_row["user_id"]
        movements = db.query(
            "SELECT m.*, (SELECT COUNT(*) FROM documents d WHERE d.movement_id = m.id) AS doc_count "
            "FROM movements m WHERE m.year_id = ? ORDER BY m.start_date, m.end_date DESC, m.id",
            (year_row["id"],))
        # The year tabs run from the earliest year forward.
        years = db.query("SELECT year FROM years WHERE user_id = ? ORDER BY year", (owner_id,))
        # Stats always use every movement; only the table is sorted and paginated.
        order = movement_sort()
        pager = paginate(sort_movements(movements, order), request.args.get("page"),
                         page_size(), lambda n, size: dashboard_url(year, n, size))
        stats = compute_stats(year_row, movements, national_country(owner_id))
        # Every movement of the year, not only this page of the table.
        overlaps, overlap_total = movement_overlaps(movements, stats["day_owner"])
        overlap_text = (overlap_report(year, overlaps, movements, stats["counted"], overlap_total,
                                       viewer=bool(share)) if overlaps else "")
        # The Calendar card's Nomad Life and Google Calendar tabs, only with a working
        # connection; ?cal=google shows the Google view at once (the tabs' links, without
        # JavaScript).
        link = None if share else calendar_link(owner_id)
        cal_tabs = calendar_tabs_on(link)
        cal = calendar_choice() if cal_tabs else None  # a tab's link: the card opens on it
        chosen = country_colors(owner_id)
        palette = calendar_palette(movements, year_colors(stats, chosen))
        google_view = (google_calendar_view(owner_id, year, fresh=fresh,
                                            palette=palette, places=calendar_places(movements),
                                            chosen=chosen, base=year_row["base_country"],
                                            read=read)
                       if cal == "google" else None)
        g.calendar_forms = cal_tabs  # CALENDAR_CSP: the Google tab's Connect again
        if share:
            # The mode as stored: what the owner chose, whatever their connection does now.
            sync = {"auto": year_row["sync_mode"] == "auto", "can": False, "problem": "",
                    "name": "", "synced_at": year_row["synced_at"]}
        else:
            sync = sync_status(year_row, link, read)
        return render_template("dashboard.html", y=year_row, movements=movements, pager=pager,
                               movement_order=order, share=share,
                               share_notice=None if share else share_notice(current_user),
                               # The owner's public calendar link (their own, or the account
                               # a delegate views), for the copy button next to the title.
                               public_link=public_calendar_url(owner_id),
                               # The owner's plan decides, also for a delegate.
                               package_ok=plan_named(share["plan"] if share
                                                     else current_user.plan)["package"],
                               # Movements starts folded; a link to a page, an order or a page
                               # size of its table opens it (#movements does, in theme.js).
                               movements_open=session.pop("movements_open", False)
                               or any(k in request.args for k in ("page", "per_page", "sort")),
                               cal_link=link if cal_tabs else None, google_view=google_view,
                               gcal_delete=None if share else google_delete_calendar(year_row, link),
                               cal_web=google_calendar_web_url(link, year) if cal_tabs else None,
                               overlaps=overlaps, overlap_total=overlap_total,
                               overlap_text=overlap_text,
                               # Changes with the overlaps: the triangle blinks again for new ones.
                               # theme.js remembers it per year and browser: a delegate's views
                               # get their own memory, apart from their own year's.
                               overlap_key=(f"s{share['id']}-" if share else "") + f"{year}:"
                               + hashlib.sha256(
                                   overlap_text.encode()).hexdigest()[:16] if overlaps else "",
                               per_page_options=PER_PAGE_OPTIONS,
                               years=years, stats=stats,
                               map=map_pins(year_row, movements, stats),
                               calendar=year_calendar(year_row, movements, stats, chosen),
                               sync=sync,
                               # stays outside the base (the card's line; the base is logged too)
                               abroad_movements=sum(
                                   1 for m in movements if fold(normalize_country(m["country"]))
                                   != fold(normalize_country(year_row["base_country"]))),
                               today=user_today().isoformat())

    @app.route("/year/<int:year>/calendar/google")
    @login_required
    def calendar_google(year):
        """The Google tab of the dashboard calendar, as an HTML fragment (theme.js loads it
        when the tab is opened, ?refresh=1 from Refresh Calendar)."""
        year_row = get_year_or_404(year)
        g.calendar_forms = True  # the fragment's Connect again form goes on to Google
        fresh = request.args.get("refresh") == "1"
        read, synced, category = auto_sync(year_row, fresh=fresh)
        if synced:
            flash(synced, category)  # shown by the page theme.js reloads (X-Nomad-Synced)
        movements = db.query("SELECT * FROM movements WHERE year_id = ? "
                             "ORDER BY start_date, end_date DESC, id", (year_row["id"],))
        stats = compute_stats(year_row, movements)
        chosen = country_colors(current_user.id)
        palette = calendar_palette(movements, year_colors(stats, chosen))
        view = google_calendar_view(current_user.id, year, fresh=fresh, palette=palette,
                                    places=calendar_places(movements), chosen=chosen,
                                    base=year_row["base_country"], read=read)
        html = render_template("_google_calendar.html", y=year_row, view=view)
        # A refresh Google did not answer, with no earlier read to keep: 503, so the page
        # keeps the calendar it shows and says the refresh failed.
        # The AUTO sync changed the movements, or the year went back to MANUAL: the page
        # reloads to show it (theme.js), also with a refresh Google did not answer.
        headers = {"X-Nomad-Synced": "1"} if synced else {}
        if fresh and view["state"] == "error":
            return html, 503, headers
        return html, 200, headers

    @app.route("/year/<int:year>/sync-mode", methods=["POST"])
    @login_required
    def sync_mode(year):
        """The AUTO / MANUAL switch next to the year. MANUAL is set at once; AUTO goes to the
        review of the differences first, which sets it when applied."""
        year_row = db.query("SELECT * FROM years WHERE user_id = ? AND year = ?",
                            (current_user.id, year), one=True)
        if year_row is None:
            flash(f"The year {year} no longer exists.", "error")
            return redirect(url_for("index"))
        if request.form.get("mode") == "manual":
            # Said once: a second click (a double click without JavaScript) changes nothing
            # and adds no second message.
            if db.execute_rowcount("UPDATE years SET sync_mode = 'manual' WHERE id = ? AND "
                                   "sync_mode != 'manual'", (year_row["id"],)):
                flash(f"{year} is in MANUAL mode: you add and change its movements yourself.",
                      "info")
            return redirect(url_for("dashboard", year=year))
        link = calendar_link(current_user.id)
        if not (calendar_tabs_on(link) and calendar_events_ok(link)):
            flash("Connect Google Calendar and choose a calendar in Settings to turn on AUTO.",
                  "error")
            return redirect(url_for("dashboard", year=year))
        return redirect(url_for("sync_review", year=year), code=303)

    @app.route("/year/<int:year>/sync", methods=["GET", "POST"])
    @login_required
    def sync_review(year):
        """Turning a year to AUTO: the differences between its movements and the Google
        calendar, each with a checkbox (removing a typed movement with receipts starts
        unticked). Applying writes the ticked ones and turns AUTO on, only if Google Calendar
        and the movements are still as shown (else the review shows again)."""
        year_row = db.query("SELECT * FROM years WHERE user_id = ? AND year = ?",
                            (current_user.id, year), one=True)
        if year_row is None:
            flash(f"The year {year} no longer exists.", "error")
            return redirect(url_for("index"))
        link = calendar_link(current_user.id)
        if not (calendar_tabs_on(link) and calendar_events_ok(link)):
            flash("Connect Google Calendar and choose a calendar in Settings to turn on AUTO.",
                  "error")
            return redirect(url_for("dashboard", year=year))
        if year_auto(year_row, link):
            # Back to the review after applying it (the Back button): applying again would
            # undo the changes unticked then. A second POST of the same review (a double
            # click without JavaScript) goes back quietly: its first one said it all.
            if request.method == "GET":
                flash(f"{year} is already in AUTO mode.", "info")
            return redirect(url_for("dashboard", year=year))
        # Read again (unless seconds old), so the page and its POST, which another server
        # process may answer, see the same calendar.
        read = google_year_events(current_user.id, year, fresh=True)
        if read["state"] in SYNC_LOST_STATES:
            flash(f"AUTO was not turned on: {sync_lost_reason(read['state'], link)}.", "error")
            return redirect(url_for("dashboard", year=year))
        if read["state"] != "ok" or read.get("refresh_failed"):
            flash("Google Calendar did not answer, so AUTO was not turned on. Try again in a "
                  "moment.", "error")
            return redirect(url_for("dashboard", year=year))
        events = sync_events(year, read["events"]["stays"])
        complete = not read["events"]["truncated"]
        if request.method == "POST":
            keys = set(request.form.getlist("change"))
            try:
                done = apply_sync(year_row["id"], events, keys=keys, reviewing=True,
                                  expect=request.form.get("plan", ""), complete=complete,
                                  calendar=link["calendar_id"],
                                  read_at=read["events"].get("read_at", 0.0))
            except YearGone:
                flash(f"The year {year} no longer exists.", "error")
                return redirect(url_for("index"))
            except SyncChanged:
                flash("Google Calendar or your movements changed meanwhile. Check the changes "
                      "again.", "error")
                return redirect(url_for("sync_review", year=year))
            flash(f"{year} is in AUTO mode: its movements follow your Google calendar "
                  f"\u201c{link['calendar_name']}\u201d. " + (sync_summary(done) or
                                                         "Nothing needed to change."), "success")
            return redirect(url_for("dashboard", year=year))
        with db.snapshot() as conn:  # one consistent read, never the write lock (a page view)
            movements, receipts = year_sync_rows(conn, year_row["id"])
        changes = sync_changes(movements, receipts, events, reviewing=True, complete=complete)
        listed = [c for c in changes if c["listed"]]
        groups = [(kind, title, [c for c in listed if c["kind"] == kind]) for kind, title in (
            ("add", "Add"), ("edit", "Change"), ("delete", "Remove"), ("link", "Already matching"))]
        # Additions past MOVEMENTS_MAX (with the removals ticked by default) will not fit.
        room = MOVEMENTS_MAX - len(movements) + sum(
            1 for c in listed if c["kind"] == "delete" and c["default"])
        adds = sum(1 for c in listed if c["kind"] == "add")
        return render_template("sync_review.html", y=year_row, link=link, groups=groups,
                               plan=sync_plan_hash(changes), listed=listed,
                               left_out=max(adds - max(room, 0), 0),
                               movements_max=MOVEMENTS_MAX,
                               ignored=len([s for s in read["events"]["stays"]
                                            if not event_place(s["title"])]),
                               truncated=read["events"]["truncated"])

    @app.route("/year/<int:year>/base", methods=["GET", "POST"])
    @login_required
    def base(year):
        if request.method == "POST" and not db.query(
                "SELECT 1 FROM years WHERE user_id = ? AND year = ?", (current_user.id, year),
                one=True):
            # Deleted in another tab while this page was open (see movement_edit).
            action = request.form.get("action")
            flash({"delete_year": f"Year {year} was already deleted.",
                   "upload": UPLOAD_GONE}.get(action, f"The year {year} no longer exists, so "
                                                      "the changes were not saved."),
                  "info" if action == "delete_year" else "error")
            return redirect(url_for("index"))
        year_row = get_year_or_404(year)
        if request.method == "POST":
            action = request.form.get("action")
            if action == "update":
                city = clean_place(request.form.get("base_city", ""))
                country = normalize_country(clean_place(request.form.get("base_country", "")))
                err = ("Base country and city are required." if not city or not country else
                       f"Base country and city can be at most {PLACE_MAX} characters."
                       if len(city) > PLACE_MAX or len(country) > PLACE_MAX else None)
                if err:
                    flash(err, "error")
                    return render_template("base_location.html", y=year_row, form=request.form,
                                           docs=documents_for(year_row["id"]))
                elif not db.execute_rowcount("UPDATE years SET base_city = ?, base_country = ? "
                                             "WHERE id = ?", (city, country, year_row["id"])):
                    flash(f"The year {year} no longer exists, so the changes were not saved.",
                          "error")
                    return redirect(url_for("index"))
                else:
                    flash("Base location updated.", "success")
            elif action == "upload":
                err = save_upload(request.files.get("file"), request.form.get("kind"),
                                  year_row["id"])
                flash(err or "Document uploaded.", "error" if err else "success")
                if err == UPLOAD_GONE:  # this page is gone too, so do not send the user back to it
                    return redirect(url_for("index"))
            elif action == "delete_year":
                if not delete_confirmed():
                    pass
                elif request.form.get("confirm_year", "").strip() != str(year):
                    flash("Type the year to confirm deletion.", "error")
                else:
                    # List and delete under one write lock, so an upload finishing in
                    # between cannot leave a file that no row points to.
                    with db.transaction() as conn:
                        docs = conn.execute("SELECT * FROM documents WHERE year_id = ?",
                                            (year_row["id"],)).fetchall()
                        conn.execute("DELETE FROM years WHERE id = ?", (year_row["id"],))
                    remove_files(docs)
                    flash(f"Year {year} deleted.", "info")
                    return redirect(url_for("index"))
            return redirect(url_for("base", year=year))
        return render_template("base_location.html", y=year_row, docs=documents_for(year_row["id"]))

    @app.route("/year/<int:year>/national", methods=["GET", "POST"])
    @login_required
    def national(year):
        """The National Country, one for the account, and its Days Goal in this year."""
        if request.method == "POST" and not db.query(
                "SELECT 1 FROM years WHERE user_id = ? AND year = ?", (current_user.id, year),
                one=True):
            flash(f"The year {year} no longer exists, so the changes were not saved.", "error")
            return redirect(url_for("index"))  # deleted in another tab (see base)
        year_row = get_year_or_404(year)
        saved = national_country(current_user.id)
        if request.method == "POST":
            country = normalize_country(clean_place(request.form.get("national_country", "")))
            goal, err = parse_goal(request.form.get("national_goal", ""), year)
            if len(country) > PLACE_MAX:
                err = f"The National Country can be at most {PLACE_MAX} characters."
            elif country and not fold(country):  # "-" or ".": equal to no place, not even itself
                err = "Type the name of your National Country."
            # Emptying the country removes it; the goal of the page goes with it, as saved.
            elif not err and not country and goal is not None and not saved:
                err = "Choose your National Country to set a Days Goal."
            if err:
                flash(err, "error")
                return render_template("national_country.html", y=year_row, form=request.form,
                                       country=saved, year_days=days_in_year(year))
            with db.transaction() as conn:  # the year first: without it nothing is saved
                # The country is the account's, the page a year's: one left open since before
                # the country was set or changed on another year's page must not undo that (an
                # empty one would also remove every year's goal).
                now = conn.execute("SELECT national_country FROM users WHERE id = ?",
                                   (current_user.id,)).fetchone()
                # The one posted is fine too: the form sent twice (a double click).
                changed = now is not None and normalize_country(
                    now["national_country"]) not in (request.form.get("was", saved), country)
                kept = changed or conn.execute("UPDATE years SET national_goal = ? WHERE id = ?",
                                    (goal if country else None, year_row["id"])).rowcount
                if kept and not changed:
                    kept = conn.execute("UPDATE users SET national_country = ? WHERE id = ?",
                                        (country, current_user.id)).rowcount
                if kept and not changed and not country:
                    conn.execute("UPDATE years SET national_goal = NULL WHERE user_id = ?",
                                 (current_user.id,))
            if not kept:
                if not db.query("SELECT 1 FROM users WHERE id = ?", (current_user.id,), one=True):
                    return account_gone()
                flash(f"The year {year} no longer exists, so the changes were not saved.", "error")
                return redirect(url_for("index"))
            if changed:
                flash("Your National Country was changed meanwhile, so nothing was saved. Check "
                      "it and save again.", "error")
                return redirect(url_for("national", year=year))
            flash("National Country updated." if country else
                  "National Country removed." if saved else "Nothing changed.",
                  "success" if country or saved else "info")
            return redirect(url_for("dashboard", year=year))
        return render_template("national_country.html", y=year_row, country=saved, form=None,
                               year_days=days_in_year(year))

    @app.route("/favorites/countries", methods=["POST"])
    @login_required
    def favorite_country():
        """Star or unstar a country in the country picker (theme.js posts here); answers the
        account's favorites as JSON."""
        country = normalize_country(clean_place(request.form.get("country", "")))
        action = request.form.get("action")
        if country not in COUNTRIES or action not in ("add", "remove"):
            return json_answer({"error": "Unknown country."}, 400)
        if action == "remove":
            db.execute("DELETE FROM favorite_countries WHERE user_id = ? AND country = ?",
                       (current_user.id, country))
        else:
            with db.transaction() as conn:  # the cap is checked with the insert
                count = conn.execute("SELECT count(*) FROM favorite_countries WHERE user_id = ? "
                                     "AND country != ?", (current_user.id, country)).fetchone()[0]
                if count >= FAVORITES_MAX:
                    full = True
                else:
                    full = False
                    conn.execute("INSERT OR IGNORE INTO favorite_countries (user_id, country) "
                                 "VALUES (?, ?)", (current_user.id, country))
            if full:
                return json_answer({"error": f"You can keep up to {FAVORITES_MAX} favorite "
                                             "countries.", "favorites": favorite_countries()}, 409)
        return json_answer({"favorites": favorite_countries()})

    @app.route("/calendar/colors", methods=["POST"])
    @login_required
    def calendar_color():
        """The legend's color picker (the Google tab's when Google is connected, else the Nomad
        Life tab's): the color of a country in every year's calendar, in both tabs, or of a
        Google event's title (Dentist), shown in the Google tab. color=auto goes back to the
        automatic one. JSON for
        theme.js; without JavaScript, back to the dashboard (back) with the calendar open."""
        country = normalize_country(clean_place(request.form.get("country", "")))
        color = request.form.get("color", "")
        back = safe_next(request.form.get("back", "")) or ""
        back = back if back.startswith("/year/") else url_for("index")
        wants_json = request.accept_mimetypes.best == "application/json"
        key = fold(country)

        def year_map():
            """The year's colors after the change ({key: color}): picking a color can move
            other countries' automatic ones, so the page recolors them all."""
            year = to_int(request.form.get("year"), 0)
            if not 1970 <= year <= 2100:  # the years an account can have; no SQLite overflow
                return {}
            year_row = db.query("SELECT * FROM years WHERE user_id = ? AND year = ?",
                                (current_user.id, year), one=True)
            if not year_row:
                return {}
            movements = db.query("SELECT * FROM movements WHERE year_id = ?", (year_row["id"],))
            return year_colors(compute_stats(year_row, movements), country_colors(current_user.id))

        def answer(error=None, status=200):
            if wants_json:
                return json_answer({"error": error} if error else
                                   {"country": country, "color": color, "colors": year_map(),
                                    "names": CALENDAR_COLOR_NAMES}, status)
            if error:
                flash(error, "error")
                return redirect(back.split("#")[0])  # no anchor: the message stays in view
            return redirect(back)

        if not country or len(country) > PLACE_MAX or (color != "auto" and color not in CALENDAR_PALETTE):
            return answer("Choose one of the colors.", 400)
        # One row per country whatever its spelling: free text like "Atlantis" and "atlantis"
        # is one country for the calendar (fold), so it is one row here too.
        with db.transaction() as conn:  # the cap is checked with the write
            rows = conn.execute("SELECT country FROM country_colors WHERE user_id = ?",
                                (current_user.id,)).fetchall()
            same = [r["country"] for r in rows if fold(r["country"]) == key]
            full = color != "auto" and len(rows) - len(same) >= COLORS_MAX  # a new country
            if not full:
                conn.executemany("DELETE FROM country_colors WHERE user_id = ? AND country = ?",
                                 [(current_user.id, c) for c in same])
                if color != "auto":
                    conn.execute("INSERT INTO country_colors (user_id, country, color) "
                                 "VALUES (?, ?, ?)", (current_user.id, country, color))
        if full:
            return answer(f"You can choose colors for up to {COLORS_MAX} countries.", 409)
        return answer()

    @app.route("/year/<int:year>/movements/new", methods=["GET", "POST"])
    @login_required
    def movement_new(year):
        if request.method == "POST" and not db.query(
                "SELECT 1 FROM years WHERE user_id = ? AND year = ?", (current_user.id, year),
                one=True):
            # The year was deleted in another tab while this form was open.
            flash(f"The year {year} no longer exists, so the movement was not saved.", "error")
            return redirect(url_for("index"))
        year_row = get_year_or_404(year)
        if year_auto(year_row, calendar_link(current_user.id)):
            flash(f"{year} is in AUTO mode: its movements come from Google Calendar. Add the "
                  "trip there, or switch the year to MANUAL.", "info")
            return redirect(url_for("dashboard", year=year))
        form = request.form if request.method == "POST" else {}
        if request.method == "POST":
            data, err = validate_movement(request.form, year)
            mid = duplicate = None
            if not err:
                try:
                    # Count and insert under one write lock, so parallel posts cannot pass the
                    # limit together, nor a form sent twice (a double click) save two copies.
                    with db.transaction() as conn:
                        duplicate = conn.execute(
                            "SELECT id, notes FROM movements WHERE year_id = ? AND city = ? AND "
                            "country = ? AND start_date = ? AND end_date = ? ORDER BY id LIMIT 1",
                            (year_row["id"], data["city"], data["country"], data["start_date"],
                             data["end_date"])).fetchone()
                        count = conn.execute("SELECT COUNT(*) FROM movements WHERE year_id = ?",
                                             (year_row["id"],)).fetchone()[0]
                        if duplicate:
                            pass
                        elif count >= MOVEMENTS_MAX:
                            err = f"A year can hold at most {MOVEMENTS_MAX} movements."
                        else:
                            mid = conn.execute(
                                "INSERT INTO movements (year_id, city, country, start_date, "
                                "end_date, notes) VALUES (?, ?, ?, ?, ?, ?)",
                                (year_row["id"], data["city"], data["country"],
                                 data["start_date"], data["end_date"], data["notes"])).lastrowid
                except db.IntegrityError:  # the year was deleted meanwhile (another tab)
                    flash(f"The year {year} no longer exists, so the movement was not saved.",
                          "error")
                    return redirect(url_for("index"))
            if err:
                flash(err, "error")
            elif duplicate:
                # The same place and dates are already saved (the form sent twice, or typed
                # again): a second copy would only count 0 days and trigger the overlap alert.
                flash(f"This movement to {place_label(data['city'], data['country'])} is already "
                      "saved.", "info")
                # A receipt or notes sent with it are not added to the saved one (a form sent
                # twice would store the receipt twice), so say so instead of dropping them.
                upload = request.files.get("file")
                saved = {stem(d["original_name"])
                         for d in documents_for(year_row["id"], duplicate["id"])}
                lost_file = bool(upload and upload.filename) and stem(
                    display_name(upload.filename)) not in saved
                lost_notes = bool(data["notes"]) and data["notes"] != duplicate["notes"]
                if lost_file or lost_notes:
                    what = ("The receipt you chose and your notes were" if lost_file and lost_notes
                            else "The receipt you chose was" if lost_file else "Your notes were")
                    flash(f"{what} not added: add {'it' if what.endswith(' was') else 'them'} "
                          "on this page.", "error")
                return redirect(url_for("movement_edit", movement_id=duplicate["id"]))
            else:
                err = save_upload(request.files.get("file"), request.form.get("kind"),
                                  year_row["id"], mid, required=False)
                if err:
                    flash(err, "error")
                flash(f"Movement to {place_label(data['city'], data['country'])} added.",
                      "success")
                flash_overlaps(year_row["id"], data, mid)
                return redirect(url_for("movement_edit", movement_id=mid))
        return render_template("movement.html", y=year_row, m=None, form=form, docs=[])

    @app.route("/movements/<int:movement_id>", methods=["GET", "POST"])
    @login_required
    def movement_edit(movement_id):
        if request.method == "POST" and not db.query(
                "SELECT 1 FROM movements m JOIN years y ON y.id = m.year_id "
                "WHERE m.id = ? AND y.user_id = ?", (movement_id, current_user.id), one=True):
            # Deleted in another tab (or with its year) while this page was open: say what
            # happened instead of a bare "Page not found". Another user's movement is still 404:
            # this only tells "it is not there", which the 404 says too.
            action = request.form.get("action")
            flash({"delete": "This movement was already deleted.",
                   "upload": UPLOAD_GONE}.get(action, "This movement no longer exists, so the "
                                                        "changes were not saved."),
                  "info" if action == "delete" else "error")
            return redirect(url_for("index"))
        m = get_movement_or_404(movement_id)
        year_row = get_year_or_404(m["year"])
        # AUTO: a synced movement's place and dates are Google's (notes and receipts stay
        # yours); it is deleted in Google Calendar, unless Google no longer has it.
        link = calendar_link(current_user.id)
        synced = bool(m["google_event_id"]) and year_auto(year_row, link)
        # Its city is yours when the event names only a country ("Italy"): typed here, it
        # stays in Nomad Life (2.1.1). "Rome, Italy" gives the city, locked like the dates.
        city_open = synced and not m["city_from_event"]
        if request.method == "POST":
            action = request.form.get("action")
            # Deleting a movement linked to a Google event can delete the event too (2.1.1):
            # always in AUTO (else the sync brings the movement back), when ticked in MANUAL.
            google_target = google_delete_target(m, year_row, link)
            if action == "delete" and synced and not m["sync_missing"] and not google_target:
                flash("This movement comes from Google Calendar: delete the event there, or "
                      "switch the year to MANUAL.", "error")
                return redirect(url_for("movement_edit", movement_id=movement_id))
            if action == "update":
                # A synced movement saves only its notes, and its city when the event names
                # none: its country and dates stay Google's. A page opened while the movement
                # was synced sends no place and dates (its fields were disabled), also when
                # the year left AUTO since: keep the stored.
                form = {k: m[k] for k in ("city", "country", "start_date", "end_date")}
                if not synced and "country" in request.form:
                    form.update(request.form.to_dict())
                elif city_open and "city" in request.form:
                    form["city"] = request.form["city"]
                form["notes"] = request.form.get("notes", "")
                data, err = validate_movement(form, m["year"], m["notes"])
                if err:
                    # Re-render so the user keeps what they typed.
                    flash(err, "error")
                    return render_template("movement.html", y=year_row, m=m, form=form,
                                           docs=documents_for(year_row["id"], movement_id),
                                           back_url=back_to_movement(year_row, movement_id),
                                           synced=synced, city_open=city_open,
                                           gcal_delete=google_delete_calendar(year_row, link))
                else:
                    city_lost = False
                    if synced:
                        # Never write the place and dates read earlier: a sync may have changed
                        # them meanwhile. The typed city only while the event still names none
                        # and the country is the one it was typed for (else Google's wins).
                        db.execute("UPDATE movements SET notes = ? WHERE id = ?",
                                   (data["notes"], movement_id))
                        if city_open and data["city"] != (m["city"] or ""):
                            city_lost = not db.execute_rowcount(
                                "UPDATE movements SET city = ? WHERE id = ? AND city_from_event = 0 "
                                "AND country = ? AND google_event_id = ?",
                                (data["city"], movement_id, m["country"], m["google_event_id"]))
                    else:
                        db.execute("UPDATE movements SET city = ?, country = ?, start_date = ?, "
                                   "end_date = ?, notes = ? WHERE id = ?",
                                   (data["city"], data["country"], data["start_date"],
                                    data["end_date"], data["notes"], movement_id))
                    if not db.query("SELECT 1 FROM movements WHERE id = ?", (movement_id,),
                                    one=True):  # deleted meanwhile, in another tab
                        flash("This movement no longer exists, so the changes were not saved.",
                              "error")
                        return redirect(url_for("index"))
                    # A page opened in MANUAL and saved once the year is AUTO: its place and dates
                    # were not saved, say so instead of "updated".
                    sent = {k: request.form[k].strip() for k in
                            ("city", "country", "start_date", "end_date") if k in request.form
                            and not (k == "city" and city_open)}
                    if city_lost:
                        flash("Only the notes were saved: Google Calendar changed this movement's "
                              "place meanwhile, so the city was not saved.", "info")
                    elif synced and any(sent[k] != (m[k] or "") for k in sent):
                        flash(f"Only the notes were saved: {m['year']} is in AUTO mode, so this "
                              "movement's place and dates come from Google Calendar.", "info")
                    else:
                        flash("Movement updated.", "success")
                    flash_overlaps(year_row["id"], data, movement_id)
            elif action == "upload":
                err = save_upload(request.files.get("file"), request.form.get("kind"),
                                  year_row["id"], movement_id)
                flash(err or "Document uploaded.", "error" if err else "success")
                if err == UPLOAD_GONE:  # see the base page
                    return redirect(url_for("index"))
            elif action == "delete":
                if not delete_confirmed():
                    return redirect(request.referrer or url_for("movement_edit", movement_id=movement_id))
                # Return to the dashboard page the user was on (dashboard rows send it), or to
                # the page that showed this movement; the dashboard clamps it if it is now empty.
                per_page = page_size()
                page = to_int(request.form.get("page"), 0) or movement_page(
                    year_row["id"], movement_id, per_page, movement_sort())
                # Where the dashboard row (it sends its page) or the movement page come back to
                # when the event stays: nothing is deleted then.
                here = (dashboard_url(m["year"], page, per_page, anchor=False)
                        if request.form.get("page") else
                        url_for("movement_edit", movement_id=movement_id))
                want_google = (synced and not m["sync_missing"]) or \
                    request.form.get("google") == "1"
                event_deleted, event_left, event_gone = False, False, False
                if want_google and not google_target:
                    event_left = True  # no longer linked, or no calendar to delete it in
                elif want_google and not calendar_write_ok(link):
                    # Asked once, for the Google account already connected: Google's page,
                    # then back here to press Delete again (in MANUAL, ticking the box again).
                    return google_consent(GOOGLE_WRITE_SCOPE, back=here, want="write",
                                          login_hint=link["account"] or None, prompt="consent",
                                          tick=not synced)
                elif want_google:
                    result = google_delete_event(link, google_target, m, m["year"])
                    if result == "broken":
                        lose_calendar(current_user.id, link["refresh_token"])
                        flash("Google Calendar no longer lets Nomad Life in, so nothing was "
                              "deleted. Connect it again in Settings.", "error")
                        return redirect(here)
                    if result == "scope":
                        # The permission was taken back in the Google account: ask again.
                        kept = " ".join(x for x in (link["scopes"] or "").split()
                                        if x != GOOGLE_WRITE_SCOPE)
                        db.execute_rowcount("UPDATE calendar_links SET scopes = ? WHERE "
                                            "user_id = ? AND refresh_token = ?",
                                            (kept, current_user.id, link["refresh_token"]))
                        flash("Google Calendar no longer lets Nomad Life delete events, so "
                              "nothing was deleted. Press Delete again to allow it.", "error")
                        return redirect(here)
                    if result == "changed":
                        flash("Its event in Google Calendar is now another place or other dates, "
                              "so nothing was deleted. " + ("Open the year again to sync it, then "
                              "delete it." if synced else "Delete the movement without its event, "
                              "or change the event in Google Calendar."), "error")
                        return redirect(here)
                    if result not in ("ok", "gone"):
                        flash("Google Calendar did not answer, so nothing was deleted. Try "
                              "again in a moment.", "error")
                        return redirect(here)
                    event_deleted, event_gone = result == "ok", result == "gone"
                with db.transaction() as conn:  # see the year delete
                    docs = conn.execute("SELECT * FROM documents WHERE movement_id = ?",
                                        (movement_id,)).fetchall()
                    conn.execute("DELETE FROM movements WHERE id = ?", (movement_id,))
                    if event_deleted or event_gone:
                        # A read of Google from before (each process keeps one a minute) still
                        # holds the event: AUTO skips reads older than this, so it never comes
                        # back.
                        conn.execute("UPDATE years SET synced_read_at = MAX(synced_read_at, ?) "
                                     "WHERE id = ?", (time.time(), year_row["id"]))
                remove_files(docs)
                if event_deleted or event_gone:
                    forget_events(current_user.id)
                if event_deleted:
                    flash("Movement deleted, and its event in Google Calendar.", "info")
                elif event_gone:
                    flash("Movement deleted. Its event was already gone from Google Calendar.",
                          "info")
                elif event_left:
                    flash("Movement deleted. Its event in Google Calendar could not be deleted: "
                          "it is no longer linked to a calendar Nomad Life can change.", "info")
                else:
                    flash("Movement deleted.", "info")
                session["movements_open"] = True  # back on the dashboard, the table stays open
                return redirect(dashboard_url(m["year"], page, per_page, anchor=False))
            return redirect(url_for("movement_edit", movement_id=movement_id))
        return render_template("movement.html", y=year_row, m=m, form=m,
                               docs=documents_for(year_row["id"], movement_id),
                               back_url=back_to_movement(year_row, movement_id), synced=synced,
                               city_open=city_open, gcal_delete=google_delete_calendar(year_row, link))

    # --- account ---

    def check_current_password(row):
        """Wrong current passwords count as failed sign ins, so the Settings page cannot be
        used to guess a password either. Returns an error message or None."""
        device = device_for(row["email"])
        wait, scope, attempt = take_attempt("fail", row["email"], device)
        if wait:
            return too_many_message(wait, scope, "wrong passwords")
        if not password_matches(row["password_hash"], request.form.get("current_password", "")):
            audit("password_check_failed", row["id"], row["email"])
            return "Your current password is not correct."
        forgive(attempt, row["email"], device)
        return None

    @app.route("/settings/passkeys/options", methods=["POST"])
    @login_required
    def passkey_register_options():
        """First half of adding a passkey: the current password is checked here, before the
        browser makes a passkey that could then not be saved; JSON for the browser's prompt."""
        row = db.query("SELECT * FROM users WHERE id = ?", (current_user.id,), one=True)
        if not row:
            return json_answer({"error": "Please sign in again.", "reload": True}, 400)
        err = check_current_password(row)
        if err:
            return json_answer({"error": err}, 400)
        keys = user_passkeys(row["id"])
        if len(keys) >= PASSKEYS_MAX:
            return json_answer({"error": f"An account can have at most {PASSKEYS_MAX} passkeys. "
                                         "Remove one first."}, 400)
        rp_id, _origin = passkey_site()
        options = webauthn.generate_registration_options(
            rp_id=rp_id, rp_name="Nomad Life", user_id=str(row["id"]).encode(),
            user_name=row["email"], user_display_name=row["email"],
            exclude_credentials=passkey_descriptors(keys),
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.PREFERRED,
                user_verification=UserVerificationRequirement.PREFERRED),
            timeout=PASSKEY_CEREMONY_SECONDS * 1000)
        session["passkey_reg"] = {
            "uid": row["id"], "h": password_fingerprint(row["password_hash"]),
            "c": new_passkey_challenge(row["id"], "register", options.challenge)}
        return json_answer(options_to_json(options))

    @app.route("/account", methods=["GET", "POST"])
    @login_required
    def account():
        """The Settings page was called Account before 1.2.11: bookmarks land on Settings, and
        forms in pages left open still work."""
        if request.method == "POST":
            return settings()
        return redirect(url_for("settings"))

    def delegate_add(row, err):
        """Settings > Delegates > Invite (the current password was checked: `err`)."""
        address = request.form.get("delegate_email", "").strip().lower()
        if err:
            flash(err, "error")
            return
        if not valid_email(address):
            flash("Type the email address of the person to invite.", "error")
            return
        if address == row["email"]:
            flash("That is your own email address: invite someone else.", "error")
            return
        # Refusals that send nothing are answered before the invitation limits count anything:
        # retyping an address that is already a delegate must not use up the 3 invitations that
        # address can get (it would lock it out for every owner). Both are checked again
        # under the write lock below.
        if db.query("SELECT 1 FROM delegates WHERE owner_id = ? AND email = ?",
                    (row["id"], address), one=True):
            flash(f"{address} is already one of your delegates.", "info")
            return
        if db.query("SELECT COUNT(*) AS n FROM delegates WHERE owner_id = ?", (row["id"],),
                    one=True)["n"] >= DELEGATES_MAX:
            flash(f"You have {DELEGATES_MAX} delegates, the most an account can have. Remove "
                  "one to invite someone else.", "error")
            return
        if not invitation_allowed(row, address):
            return
        try:
            with db.transaction() as conn:
                # The password checked above must still be the account's, under the write lock:
                # an email change undone meanwhile (the owner taking the account back) removed
                # the delegates and must not get one more from whoever knew the old password.
                now = conn.execute("SELECT email, password_hash FROM users WHERE id = ?",
                                   (row["id"],)).fetchone()
                if not now or (now[0], now[1]) != (row["email"], row["password_hash"]):
                    raise LinkUsed
                # The cap is checked under the write lock, so two tabs cannot both pass it.
                n = conn.execute("SELECT COUNT(*) FROM delegates WHERE owner_id = ?",
                                 (row["id"],)).fetchone()[0]
                if n >= DELEGATES_MAX:
                    raise LimitReached
                conn.execute("INSERT INTO delegates (owner_id, email) VALUES (?, ?)",
                             (row["id"], address))
        except LinkUsed:
            flash("Your password or email address was changed elsewhere in the meantime, so "
                  "nobody was invited.", "error")
            return
        except LimitReached:
            flash(f"You have {DELEGATES_MAX} delegates, the most an account can have. Remove "
                  "one to invite someone else.", "error")
            return
        except db.IntegrityError:
            flash(f"{address} is already one of your delegates.", "info")
            return
        audit("delegate_invited", row["id"], row["email"], address)
        if send_delegate_invite(row["email"], address):
            flash(f"{address} was invited. Once they accept with a Nomad Life account under "
                  "that address, they can view your account.", "success")
        else:
            flash(f"{address} was invited, but the email could not be sent. Try Send again in "
                  "a minute; the invitation also shows when they sign in with that address.",
                  "error")

    def invitation_allowed(row, address):
        """The invitation email limits: per account, then per invited address."""
        for kind, key in (("delegate", f"#{row['id']}"), ("delegate_to", address)):
            wait, scope, _ids = take_attempt(kind, key)
            if wait:
                flash(too_many_message(wait, scope, "invitations") if kind == "delegate" else
                      f"{address} was sent several invitations in the last minutes. Please wait "
                      f"{plural(wait, 'minute')} and try again.", "error")
                return False
        return True

    def delegate_resend(row):
        """Settings > Delegates > Send again, for an invitation still waiting."""
        did = form_id("delegate_id")
        waiting = db.query("SELECT email, invited_at > datetime('now', ?) AS cooling FROM "
                           "delegates WHERE id = ? AND owner_id = ? AND delegate_id IS NULL",
                           (f"-{EMAIL_COOLDOWN_SECONDS} seconds", did, row["id"]), one=True)
        if waiting and waiting["cooling"]:
            # Said before the invitation limits count anything: no email goes out now, so the
            # press must not use up the few invitations an address can get (the claim below
            # still decides when two presses arrive together).
            flash("The invitation was sent less than a minute ago. Please wait a moment "
                  "before sending it again.", "info")
            return
        if waiting and not invitation_allowed(row, waiting["email"]):
            return
        if not db.execute_rowcount(
                "UPDATE delegates SET invited_at = CURRENT_TIMESTAMP WHERE id = ? AND "
                "owner_id = ? AND delegate_id IS NULL AND invited_at <= datetime('now', ?)",
                (did, row["id"], f"-{EMAIL_COOLDOWN_SECONDS} seconds")):
            d = db.query("SELECT * FROM delegates WHERE id = ? AND owner_id = ?",
                         (did, row["id"]), one=True)
            if not d:
                flash("This invitation was withdrawn in the meantime.", "info")
            elif d["delegate_id"]:
                flash(f"{d['email']} accepted the invitation already.", "info")
            else:
                flash("The invitation was sent less than a minute ago. Please wait a moment "
                      "before sending it again.", "info")
            return
        d = db.query("SELECT * FROM delegates WHERE id = ? AND owner_id = ?", (did, row["id"]),
                     one=True)
        if not d:  # withdrawn between the claim above and now: nothing to send
            flash("This invitation was withdrawn in the meantime.", "info")
        elif send_delegate_invite(row["email"], d["email"]):
            flash(f"The invitation was sent to {d['email']} again.", "success")
        else:
            db.execute("UPDATE delegates SET invited_at = datetime('now', ?) WHERE id = ?",
                       (f"-{EMAIL_COOLDOWN_SECONDS} seconds", did))
            flash("The email could not be sent. Please try again in a minute.", "error")

    @app.route("/settings", methods=["GET", "POST"])
    @login_required
    def settings():
        row = db.query("SELECT * FROM users WHERE id = ?", (current_user.id,), one=True)
        if request.method == "POST":
            action = request.form.get("action")
            if action == "profile":  # only display text, so no password needed
                first = clean_name(request.form.get("first_name", ""))
                last = clean_name(request.form.get("last_name", ""))
                if len(first) > NAME_MAX or len(last) > NAME_MAX:
                    flash(f"First and last name can be at most {NAME_MAX} characters each.",
                          "error")
                elif (first, last) != (row["first_name"], row["last_name"]):
                    db.execute("UPDATE users SET first_name = ?, last_name = ? WHERE id = ?",
                               (first, last, row["id"]))
                    audit("profile_changed", row["id"], row["email"])
                    flash("Your name was saved." if first or last else "Your name was removed.",
                          "success")
                else:
                    flash("Nothing changed.", "info")
                return redirect(url_for("settings"))  # no anchor: the message stays in view
            if action == "cancel_email":  # stopping a change never needs the password
                if row["pending_email"]:
                    db.execute("UPDATE users SET pending_email = NULL WHERE id = ?", (row["id"],))
                    flash(f"The change to {row['pending_email']} was cancelled. The link we sent "
                          "no longer works.", "success")
                else:  # a page left open: confirmed or cancelled meanwhile (the link, a tab)
                    flash(f"No email change is waiting any more. Your email address is "
                          f"{row['email']}.", "info")
                return redirect(url_for("settings"))
            if action == "sessions":  # ending other sessions only takes access away
                if not db.execute_rowcount("UPDATE users SET session_version = session_version "
                                           "+ 1 WHERE id = ?", (row["id"],)) \
                        or not stay_signed_in_here(row["id"]):
                    return account_gone()
                audit("sessions_revoked", row["id"], row["email"])
                flash("Every other browser and device has been signed out.", "success")
                secure_account_links(row["id"], row["email"])
                return redirect(url_for("settings"))
            if action == "passkey_rename":  # only a label: no password needed
                name = clean_name(request.form.get("name", ""))
                if not visible(name):
                    flash("Type a name for the passkey.", "error")
                elif len(name) > NAME_MAX:
                    flash(f"A passkey name can be at most {NAME_MAX} characters.", "error")
                elif not db.execute_rowcount(
                        "UPDATE passkeys SET name = ? WHERE id = ? AND user_id = ?",
                        (name, form_id("passkey_id"), row["id"])):
                    flash("This passkey was removed in the meantime.", "info")
                else:
                    audit("passkey_renamed", row["id"], row["email"], name)
                    flash("The passkey was renamed.", "success")
                return redirect(url_for("settings"))
            if action == "delegate_resend":  # no password: an invitation already made
                delegate_resend(row)
                return redirect(url_for("settings"))
            if action == "delegate_remove":  # only takes access away
                if delete_confirmed():
                    with db.transaction() as conn:
                        gone = conn.execute(
                            "SELECT d.*, u.email AS delegate_email FROM delegates d LEFT JOIN "
                            "users u ON u.id = d.delegate_id WHERE d.id = ? AND d.owner_id = ?",
                            (form_id("delegate_id"), row["id"])).fetchone()
                        if gone:
                            conn.execute("DELETE FROM delegates WHERE id = ?", (gone["id"],))
                    if not gone:
                        flash("This delegate was already removed.", "info")
                    else:
                        who = gone["delegate_email"] or gone["email"]
                        audit("delegate_removed", row["id"], row["email"], who)
                        flash(f"{who} can no longer view your account." if gone["delegate_id"]
                              else f"The invitation to {who} was withdrawn.", "success")
                        if gone["delegate_id"] and public_calendar_token(row["id"]):
                            # Delegates see the public link (its copy button): it outlives
                            # their access, and only a new link ends what they may have kept.
                            flash(f"{who} may still have your public calendar link. To end it, "
                                  "turn the link off (and on again for a new one) in Settings, "
                                  "under Calendar.", "info")
                return redirect(url_for("settings"))
            if action == "public_calendar":  # no password: it only shows the calendar
                public_calendar_action(row, request.form.get("value") == "on")
                return redirect(url_for("settings"))  # no anchor: the message stays in view
            if action in ("calendar_choose", "calendar_unchoose", "calendar_refresh",
                          "calendar_disconnect"):
                # No password: these only pick from the stored list or take access away.
                calendar_action(action, row)
                return redirect(url_for("settings"))
            err = check_current_password(row)
            if action == "password":
                password = request.form.get("password", "")
                if err:
                    flash(err, "error")
                elif problem := password_problem(password, request.form.get("confirm", ""),
                                                 breaches=False):
                    flash(problem, "error")
                elif password_matches(row["password_hash"], password):
                    flash("The new password is the same as the current one.", "error")
                elif problem := password_problem(password, request.form.get("confirm", "")):
                    flash(problem, "error")
                else:
                    # A pending email change ends too: its link carries the old password, so
                    # Settings would wait for a confirmation that can no longer come.
                    # Only over the password checked above: a reset by email that finished
                    # meanwhile (the owner taking the account back) must not be overwritten.
                    if not db.execute_rowcount(
                            "UPDATE users SET password_hash = ?, pending_email = NULL "
                            "WHERE id = ? AND password_hash = ?",
                            (hash_password(password), row["id"], row["password_hash"])):
                        flash("The password of this account was changed elsewhere in the "
                              "meantime, so yours was not saved.", "error")
                        return redirect(url_for("settings"))
                    # The new password changes the session fingerprint: stay signed in here,
                    # every other browser and remember cookie is signed out.
                    if not stay_signed_in_here(row["id"]):
                        return account_gone()
                    audit("password_changed", row["id"], row["email"])
                    security_alert(row["email"], "The password of your Nomad Life account was "
                                   "changed.")
                    flash("Your password has been changed. Other devices have been signed out."
                          + (f" Your change of email to {row['pending_email']} was cancelled: ask "
                             "for it again." if row["pending_email"] else ""), "success")
                    secure_account_links(row["id"], row["email"])
            elif action == "email":
                new = request.form.get("email", "").strip().lower()
                if err:
                    flash(err, "error")
                elif not valid_email(new):
                    flash("Please enter a valid email address.", "error")
                elif new == row["email"]:
                    if row["pending_email"]:
                        db.execute("UPDATE users SET pending_email = NULL WHERE id = ?", (row["id"],))
                        flash("Your pending email change was cancelled. The link we sent no "
                              "longer works.", "success")
                    else:
                        flash("That is already your email address.", "error")
                # An address used by another account answers the same (its owner gets the
                # account_exists email instead of a link that could never work), so this form
                # cannot tell who has an account.
                elif not email_allowed(row["id"]):
                    flash("We just sent you an email. Please wait a minute and try again.", "info")
                else:
                    # Only the newest request can be confirmed, and only while the email is
                    # still the one it started from, so an older link (to a mistyped address,
                    # say) can never take the account. Only over the password checked above:
                    # after a reset by email meanwhile its link could never work.
                    if not db.execute_rowcount("UPDATE users SET pending_email = ? WHERE id = ? "
                                               "AND password_hash = ?",
                                               (new, row["id"], row["password_hash"])):
                        release_email_wait(row["id"])
                        if not db.query("SELECT 1 FROM users WHERE id = ?", (row["id"],),
                                        one=True):
                            return account_gone()
                        flash("The password of this account was changed elsewhere in the "
                              "meantime, so no confirmation link was sent.", "error")
                        return redirect(url_for("settings"))
                    token = serializer("email-change").dumps(
                        {"uid": row["id"], "email": new, "old": row["email"],
                         "h": password_fingerprint(row["password_hash"])})
                    # The new address can be anyone's until confirmed: no text typed by the
                    # account holder goes to it. A confirmed account already there would make
                    # the link fail on Confirm: its owner hears that someone tried instead (an
                    # account waiting for confirmation gives way, so it gets the link).
                    taken = db.query("SELECT verified_at, disabled FROM users WHERE email = ? "
                                     "AND id != ?", (new, row["id"]), one=True)
                    if taken and (taken["verified_at"] is not None or taken["disabled"]):
                        sent = taken["disabled"] or send_template_email(
                            new, "You already have a Nomad Life account", "account_exists",
                            email=new, change=True, link=email_link("login"),
                            forgot_link=email_link("forgot"))
                    else:
                        sent = send_template_email(new, "Confirm your new Nomad Life email",
                                                   "change_email", first_name="",
                                                   link=email_link("confirm_email", token=token),
                                                   old_email=row["email"],
                                                   hours=EMAIL_CHANGE_MAX_AGE // 3600)
                    if sent:
                        flash(f"We sent a confirmation link to {new}. Your email changes when you "
                              "press Confirm my new email on the page it opens.", "info")
                    else:
                        # Nothing went out, so do not make the user wait for a minute.
                        db.execute("UPDATE users SET email_sent_at = NULL, pending_email = NULL "
                                   "WHERE id = ?", (row["id"],))
                        flash("We could not send the confirmation email. Please try again later.",
                              "error")
            elif action == "2fa_enable":
                session.pop("totp_setup", None)  # where pages before 1.11.1 kept it
                secret = totp_setup_secret(row["id"], create=False)
                step = totp_match(secret, request.form.get("code"))
                if err:
                    flash(err, "error")
                elif row["totp_secret"]:
                    flash("Two-factor sign in is already on.", "info")
                elif step is None:
                    flash("That code is not correct. Scan the QR code again, or check that the "
                          "time on your phone is right, and type the current code.", "error")
                else:
                    # Sessions from before were signed in without a code: end them. Only if
                    # the password, sessions and two-factor are as checked above: a reset by
                    # email or another browser turning it on meanwhile wins.
                    if not db.execute_rowcount(
                            "UPDATE users SET totp_secret = ?, totp_step = ?, session_version = "
                            "session_version + 1 WHERE id = ? AND password_hash = ? AND "
                            "totp_secret IS NULL AND session_version = ?",
                            (secret, step, row["id"], row["password_hash"],
                             row["session_version"])):
                        flash("This account was changed elsewhere in the meantime, so two-factor "
                              "sign in was not turned on. Please try again.", "error")
                        return redirect(url_for("settings"))
                    db.execute("UPDATE user_sessions SET totp_setup = NULL WHERE user_id = ?",
                               (row["id"],))
                    if not stay_signed_in_here(row["id"]):
                        return account_gone()
                    audit("2fa_enabled", row["id"], row["email"])
                    had_passkeys = bool(user_passkeys(row["id"]))  # then it was on already
                    security_alert(row["email"], "An authenticator app was added to two-factor "
                                   "sign in for your Nomad Life account." if had_passkeys else
                                   "Two-factor sign in was turned on for your Nomad Life account.",
                                   advice=("If this was you, there is nothing to do. If it was "
                                           "not you, a new password alone does not remove "
                                           "someone else's two-factor sign in: write to "
                                           f"{SUPPORT_EMAIL} from this address, and reset your "
                                           "password with the link below."))
                    flash("The authenticator app was added: signing in can now also take a code "
                          "from it. Other devices have been signed out." if had_passkeys else
                          "Two-factor sign in is on. From now on, signing in also asks for a code "
                          "from your authenticator app. Other devices have been signed out.",
                          "success")
            elif action == "2fa_disable":
                step = totp_match(row["totp_secret"], request.form.get("code"), row["totp_step"])
                if err:
                    flash(err, "error")
                elif not row["totp_secret"]:
                    # Removed in another tab: passkeys may still keep two-factor on.
                    flash("The authenticator app was already removed." + (
                        " Your passkeys still ask for a second step." if user_passkeys(row["id"])
                        else " Two-factor sign in is off."), "info")
                elif (wait := take_attempt("code", row["email"]))[0]:
                    flash(too_many_message(wait[0], wait[1], "wrong codes"), "error")
                elif step is None or not use_totp_step(row["id"], step):
                    audit("code_failed", row["id"], row["email"])
                    flash("That code is not correct. Type the current code from your "
                          "authenticator app.", "error")
                else:
                    clear_code_failures(row["email"], wait[2])
                    db.execute("UPDATE users SET totp_secret = NULL, totp_step = 0 WHERE id = ?",
                               (row["id"],))
                    audit("2fa_disabled", row["id"], row["email"])
                    if user_passkeys(row["id"]):  # the passkeys still ask for a second step
                        security_alert(row["email"], "The authenticator app was removed from "
                                       "two-factor sign in for your Nomad Life account. Your "
                                       "passkeys still protect it.")
                        flash("The authenticator app was removed. Signing in still asks for "
                              "one of your passkeys.", "success")
                    else:
                        security_alert(row["email"], "Two-factor sign in was turned off for "
                                       "your Nomad Life account.")
                        note = (" The admin page needs it: turn it on again to use it."
                                if current_user.is_admin else "")
                        flash("Two-factor sign in is off." + note, "success")
            elif action == "passkey_add":
                reg = session.pop("passkey_reg", None)
                credential = credential_from_form()
                name = clean_name(request.form.get("name", ""))
                name = name if visible(name) else default_passkey_name()
                verified = None
                if err:
                    flash(err, "error")
                elif len(name) > NAME_MAX:
                    flash(f"A passkey name can be at most {NAME_MAX} characters.", "error")
                # The request must be the one this browser started, for this account, over
                # the password checked then, and its challenge unused.
                elif not (isinstance(reg, dict) and reg.get("uid") == row["id"] and credential
                          and reg.get("h") == password_fingerprint(row["password_hash"])
                          and use_passkey_challenge(row["id"], "register", reg.get("c"))):
                    flash("The passkey could not be added: the request expired or was already "
                          "used. Please try again.", "error")
                else:
                    rp_id, origin = passkey_site()
                    try:
                        verified = webauthn.verify_registration_response(
                            credential=credential, expected_challenge=base64url_to_bytes(reg["c"]),
                            expected_rp_id=rp_id, expected_origin=origin)
                    except (WebAuthnException, ValueError, TypeError, KeyError) as exc:
                        current_app.logger.warning("Passkey registration refused: %s", exc)
                        flash("The passkey could not be checked. Please try again.", "error")
                if verified is not None:
                    cid = bytes_to_base64url(verified.credential_id)
                    response = credential.get("response")
                    transports = response.get("transports") if isinstance(response, dict) else None
                    transports = [t for t in transports if isinstance(t, str)][:10] \
                        if isinstance(transports, list) else []
                    with db.transaction() as conn:
                        # Checked again under the write lock: the limit, a passkey already
                        # added (another tab), and the account unchanged since the password
                        # check (a reset by email, other sessions signed out).
                        if conn.execute("SELECT COUNT(*) FROM passkeys WHERE user_id = ?",
                                        (row["id"],)).fetchone()[0] >= PASSKEYS_MAX:
                            result = "full"
                        elif conn.execute("SELECT 1 FROM passkeys WHERE credential_id = ?",
                                          (cid,)).fetchone():
                            result = "exists"
                        elif not conn.execute(
                                "UPDATE users SET session_version = session_version + 1 "
                                "WHERE id = ? AND password_hash = ? AND session_version = ?",
                                (row["id"], row["password_hash"],
                                 row["session_version"])).rowcount:
                            result = "changed"
                        else:
                            conn.execute(
                                "INSERT INTO passkeys (user_id, credential_id, public_key, "
                                "sign_count, transports, name) VALUES (?, ?, ?, ?, ?, ?)",
                                (row["id"], cid, verified.credential_public_key,
                                 verified.sign_count, json.dumps(transports), name))
                            result = "ok"
                    if result == "full":
                        flash(f"An account can have at most {PASSKEYS_MAX} passkeys. Remove one "
                              "first.", "error")
                    elif result == "exists":
                        flash("This passkey is already added.", "info")
                    elif result == "changed":
                        flash("This account was changed elsewhere in the meantime, so the "
                              "passkey was not added. Please try again.", "error")
                    else:
                        if not stay_signed_in_here(row["id"]):
                            return account_gone()
                        audit("passkey_added", row["id"], row["email"], name)
                        # Never the passkey's name: whoever added it chose it.
                        security_alert(row["email"], "A passkey was added to two-factor sign in "
                                       "for your Nomad Life account.",
                                       advice=("If this was you, there is nothing to do. If it "
                                               "was not you, a new password alone does not "
                                               "remove someone else's passkey: write to "
                                               f"{SUPPORT_EMAIL} from this address, and reset "
                                               "your password with the link below."))
                        flash(f"The passkey \u201c{name}\u201d was added. Signing in now asks for "
                              "it (or another two-factor method) after your password. Other "
                              "devices have been signed out.", "success")
            elif action == "delegate_add":
                delegate_add(row, err)
            elif action == "passkey_remove":
                key = None
                if not delete_confirmed():
                    pass
                elif err:
                    flash(err, "error")
                else:
                    with db.transaction() as conn:
                        key = conn.execute("SELECT * FROM passkeys WHERE id = ? AND user_id = ?",
                                           (form_id("passkey_id"), row["id"])).fetchone()
                        if key:
                            conn.execute("DELETE FROM passkeys WHERE id = ?", (key["id"],))
                    if not key:
                        flash("This passkey was already removed.", "info")
                if key:
                    audit("passkey_removed", row["id"], row["email"], key["name"])
                    fresh = db.query("SELECT * FROM users WHERE id = ?", (row["id"],), one=True)
                    off = not fresh or not has_two_factor(fresh)
                    security_alert(row["email"], "A passkey was removed from two-factor sign in "
                                   "for your Nomad Life account."
                                   + (" Two-factor sign in is now off." if off else ""))
                    note = (" The admin page needs it: add a passkey or an authenticator app to "
                            "use it." if off and current_user.is_admin else "")
                    flash(f"The passkey \u201c{key['name']}\u201d was removed."
                          + (" Two-factor sign in is off." if off else "") + note, "success")
            elif action == "delete":
                if not delete_confirmed():
                    pass
                elif request.form.get("confirm_email", "").strip().lower() != row["email"]:
                    flash("Type your email address to confirm the deletion.", "error")
                elif err:
                    flash(err, "error")
                elif charging := charging_subscription(row["id"]) or stripe_charging(row):
                    # Stripe would keep charging a deleted account every year.
                    flash("Your plan is still paid for: cancel it with Manage billing on your "
                          "plan page first, then delete the account.", "error")
                elif charging is None:
                    flash("We could not check your plan with our payment provider, so the "
                          "account was not deleted. Please try again in a few minutes.", "error")
                # Only over the password checked above, as for a password change: a reset by
                # email that finished meanwhile (the owner taking the account back) wins.
                elif not delete_account(row["id"], row["password_hash"]):
                    if not db.query("SELECT 1 FROM users WHERE id = ?", (row["id"],), one=True):
                        return account_gone()  # deleted meanwhile (an admin): nothing to record
                    if charging_subscription(row["id"]):  # its webhook arrived meanwhile
                        flash("Your plan is still paid for: cancel it with Manage billing on "
                              "your plan page first, then delete the account.", "error")
                    else:
                        flash("The password of this account was changed elsewhere in the "
                              "meantime, so the account was not deleted.", "error")
                else:
                    audit("account_deleted", row["id"], row["email"])
                    logout_user()
                    flash("Your account and all its data have been deleted.", "info")
                    return redirect(url_for("landing"))
            return redirect(url_for("settings"))
        storage = storage_summary(row["id"])
        counts = db.query("SELECT (SELECT COUNT(*) FROM years WHERE user_id = ?) AS years, "
                          "(SELECT COUNT(*) FROM documents WHERE user_id = ?) AS documents",
                          (row["id"], row["id"]), one=True)
        totp = None
        session.pop("totp_setup", None)  # where pages before 1.11.1 kept it
        secret = None if row["totp_secret"] else totp_setup_secret(row["id"])
        if secret:
            # A new key for this setup, for this browser only; it counts once a code from it
            # is confirmed.
            totp = {"secret": secret, "qr": totp_qr(secret, row["email"]),
                    # Groups of 4, as authenticator apps show and accept a typed key.
                    "grouped": " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))}
        activity = audit_rows(db.query(
            # Name changes and picking which Google calendar to use are not security events:
            # they must not push a stranger's sign in off this short list. Connecting and
            # disconnecting Google stay (they give or take away access).
            "SELECT * FROM audit_log WHERE user_id = ? AND event NOT IN ('profile_changed', "
            "'calendar_chosen', 'calendar_unchosen') "
            "AND event NOT LIKE 'ticket\\_%' ESCAPE '\\' "
            "ORDER BY id DESC LIMIT 10", (row["id"],)))
        devices = db.query("SELECT COUNT(*) AS n FROM user_sessions WHERE user_id = ?",
                           (row["id"],), one=True)["n"]
        passkeys = user_passkeys(row["id"])
        calendar_on = google_calendar_on()
        g.calendar_forms = calendar_on  # CALENDAR_CSP: Connect goes on to Google
        return render_template("settings.html", row=row, counts=counts, account_storage=storage,
                               calendar_on=calendar_on, calendar=calendar_link(row["id"]),
                               plan=plan_named(row["plan"]), paying=open_subscription(row["id"]),
                               charging=charging_subscription(row["id"]),
                               totp=totp, activity=activity, devices=max(devices, 1),
                               passkeys=passkeys, has_2fa=bool(row["totp_secret"] or passkeys),
                               passkeys_max=PASSKEYS_MAX, passkey_name=default_passkey_name(),
                               idle_days=SESSION_IDLE_DAYS, name_max=NAME_MAX,
                               delegates=delegate_rows(row["id"]), delegates_max=DELEGATES_MAX,
                               public_url=public_calendar_url(row["id"]))

    @app.route("/settings/calendar/google/connect", methods=["POST"])
    @login_required
    def calendar_connect():
        """Send the person to Google's consent page (OAuth with PKCE). The state, the verifier
        and who asked are kept in the session until Google sends the person back."""
        if not google_calendar_on():
            flash("Calendar Integration is not set up on this server.", "error")
            return redirect(url_for("settings"))
        # Where to come back to: the dashboard's Google tab when its Allow events was pressed
        # (only a dashboard path of this site), else Settings. The account chooser, so someone
        # signed in to Google can pick another account.
        back = safe_next(request.form.get("back", ""))
        return google_consent(f"{GOOGLE_SCOPE} {GOOGLE_EVENTS_SCOPE}",
                              back=back if back and back.startswith("/year/") else None)

    def write_back(pending):
        """Where the permission to delete events comes back to: the movement page or the
        dashboard page its Delete was pressed on (paths of this site only), else Settings."""
        back = pending.get("back") if isinstance(pending.get("back"), str) else ""
        if back and safe_next(back) and back.startswith(("/movements/", "/year/")):
            return back
        return url_for("settings")

    def calendar_write_granted(pending, tokens, access, refresh):
        """The callback of the permission to delete events, asked by a movement's Delete: only
        the connection's token and permissions change (calendars, the choice and AUTO years
        stay), and only for the Google account already connected. Nothing is deleted here:
        the person presses Delete again (a redirect from Google never deletes)."""
        back = write_back(pending)
        granted = str(tokens.get("scope", "")).split()
        if GOOGLE_WRITE_SCOPE not in granted:
            flash("Google did not allow Nomad Life to change your calendar, so nothing was "
                  "deleted.", "error")
            return redirect(back)
        calendars = google_calendars(access)
        if calendars is None:
            flash("Google did not answer, so nothing was deleted. Try again in a moment.", "error")
            return redirect(back)
        account = google_account(calendars)
        with db.transaction() as conn:
            user = conn.execute("SELECT email FROM users WHERE id = ?",
                                (current_user.id,)).fetchone()
            updated = 0
            if user and account:
                updated = conn.execute(
                    "UPDATE calendar_links SET refresh_token = ?, scopes = ?, broken = 0, "
                    "updated_at = CURRENT_TIMESTAMP WHERE user_id = ? AND account = ?",
                    (refresh, " ".join(granted), current_user.id, account)).rowcount
                if updated:
                    audit("calendar_connected", current_user.id, user["email"], account,
                          conn=conn)
        if not user:
            return account_gone()
        if not updated:
            # Another Google account was picked (or the connection went meanwhile): its new
            # access is of no use, unless another connection uses that Google account.
            revoke_after_answer(refresh, account)
            link = calendar_link(current_user.id)
            flash(f"Choose {link['account']} on Google's page to let Nomad Life delete its "
                  "events. Nothing was deleted." if link and link["account"] else CALENDAR_GONE,
                  "error")
            return redirect(back)
        flash("Google Calendar now lets Nomad Life delete events. Press Delete again" +
              (" and tick \u201cAlso delete its event in Google Calendar\u201d" if pending.get("tick")
               else "") + " to delete the movement and its event.", "success")
        return redirect(back)

    @app.route("/settings/calendar/google/callback")
    @login_required
    def calendar_callback():
        """Google sends the person back here: check the state, exchange the code, read the
        calendars the account may edit and store the connection (the chosen calendar stays
        chosen when it is still in the list)."""
        pending = session.pop("gcal", None)
        state = request.args.get("state", "")
        if (not isinstance(pending, dict) or not google_calendar_on()
                or not isinstance(pending.get("state"), str) or not pending["state"]
                or not hmac.compare_digest(pending["state"].encode(), state.encode())
                or pending.get("uid") != current_user.id
                or pending.get("fp") != current_user.fingerprint
                or not isinstance(pending.get("t"), int)
                or time.time() - pending["t"] > GOOGLE_STATE_SECONDS):
            flash("This Google connection expired or was not started here. Press Connect Google "
                  "Calendar again.", "error")
            return redirect(url_for("settings"))
        writing = pending.get("want") == "write"
        if writing and request.args.get("error") == "access_denied":
            # Cancelled on Google's page, asked by a movement's Delete: back to it.
            flash("Google was not allowed to change your calendar, so nothing was deleted.",
                  "info")
            return redirect(write_back(pending))
        if request.args.get("error") == "access_denied":
            flash("Google Calendar was not connected.", "info")
            return redirect(url_for("settings"))
        code = request.args.get("code", "")
        if request.args.get("error") or not code:
            if writing:
                flash("Google did not answer, so nothing was deleted. Try again in a moment.",
                      "error")
                return redirect(write_back(pending))
            flash("Google did not connect the calendar. Try again in a moment.", "error")
            return redirect(url_for("settings"))
        cfg = current_app.config
        tokens = google_api("POST", GOOGLE_TOKEN_URL, {
            "code": code, "client_id": cfg["GOOGLE_CLIENT_ID"],
            "client_secret": cfg["GOOGLE_CLIENT_SECRET"], "redirect_uri": google_redirect_uri(),
            "grant_type": "authorization_code", "code_verifier": pending["verifier"]})
        access = tokens.get("access_token") if tokens else None
        refresh = tokens.get("refresh_token") if tokens else None
        if not isinstance(access, str) or not access or not isinstance(refresh, str) \
                or not refresh:
            if writing:
                flash("Google did not answer, so nothing was deleted. Try again in a moment.",
                      "error")
                return redirect(write_back(pending))
            flash("Google did not answer, so your calendar was not connected. Try again in a "
                  "moment.", "error")
            return redirect(url_for("settings"))
        if writing:
            return calendar_write_granted(pending, tokens, access, refresh)
        # A failed connection stores nothing and revokes nothing: the new token belongs to the
        # same grant as a working connection to this Google account (here or another account).
        if GOOGLE_SCOPE not in str(tokens.get("scope", "")).split():
            flash("Google was not allowed to show Nomad Life your calendars, so nothing was "
                  "connected. Connect again and leave that permission ticked.", "error")
            return redirect(url_for("settings"))
        known = calendar_link(current_user.id)
        calendars = google_calendars(access, keep=known["calendar_id"] if known else None)
        if calendars is None:
            flash("Google did not send the list of your calendars, so nothing was connected. "
                  "Try again in a moment.", "error")
            return redirect(url_for("settings"))
        # The primary calendar names the Google account; kept from before if Google left it
        # out, so a reconnect is never taken for another account.
        account = google_account(calendars) or (known["account"] if known else "")
        with db.transaction() as conn:
            user = conn.execute("SELECT email FROM users WHERE id = ?",
                                (current_user.id,)).fetchone()
            old = conn.execute("SELECT * FROM calendar_links WHERE user_id = ?",
                               (current_user.id,)).fetchone()
            manual = []
            if user:
                keep = next((c for c in calendars
                             if old and c["id"] == old["calendar_id"]), None)
                # AUTO years of another calendar than the one kept go back to MANUAL: a
                # reconnect never resumes them by itself.
                manual = end_auto_years(conn, current_user.id,
                                        keep_calendar=keep["id"] if keep else None)
                conn.execute(
                    "INSERT INTO calendar_links (user_id, provider, account, refresh_token, "
                    "calendars, calendar_id, calendar_name, scopes) "
                    "VALUES (?, 'google', ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET account = excluded.account, "
                    "refresh_token = excluded.refresh_token, calendars = excluded.calendars, "
                    "calendar_id = excluded.calendar_id, calendar_name = excluded.calendar_name, "
                    "scopes = excluded.scopes, broken = 0, connected_at = CURRENT_TIMESTAMP, "
                    "updated_at = CURRENT_TIMESTAMP",
                    (current_user.id, account, refresh, json.dumps(calendars),
                     keep["id"] if keep else None, keep["name"] if keep else "",
                     " ".join(str(tokens.get("scope", "")).split())))
                audit("calendar_connected", current_user.id, user["email"], account, conn=conn)
        if not user:
            return account_gone()
        flash_manual_years(manual)
        # Another Google account's access is of no use any more. The same account's is the
        # same grant as the new token: revoking it would take the new one away too.
        if old and account and old["account"] and old["account"] != account:
            revoke_after_answer(old["refresh_token"], old["account"])
        back = pending.get("back") if isinstance(pending.get("back"), str) else None
        if keep and back and safe_next(back) and back.startswith("/year/"):
            # Allow events from the dashboard: straight back to its Google tab.
            if calendar_events_ok({"scopes": str(tokens.get("scope", ""))}):
                flash(f"Nomad Life now shows the events of {keep['name']}.", "success")
            else:  # the events permission was unticked on Google's page
                flash("Google did not allow Nomad Life to see the events, so they cannot be "
                      "shown.", "error")
            return redirect(back)
        if keep:
            flash(f"Google Calendar is connected again. Nomad Life still uses {keep['name']}.",
                  "success")
        elif calendars:
            flash("Google Calendar is connected. Choose the calendar to use.", "success")
        else:
            flash("Google Calendar is connected, but this Google account has no calendar you can "
                  "edit.", "info")
        return redirect(url_for("settings"))

    @app.route("/account/email/<token>", methods=["GET", "POST"])
    def confirm_email(token):
        try:
            data = serializer("email-change").loads(token, max_age=EMAIL_CHANGE_MAX_AGE)
        except SignatureExpired as exc:
            old = expired_payload(serializer("email-change"), exc)
            done = db.query("SELECT 1 FROM users WHERE id = ? AND email = ?",
                            (old.get("uid"), old.get("email")), one=True)
            if done:  # opened again later, after it worked
                flash("This email address is already confirmed.", "info")
            else:
                flash("This link has expired. Please ask for the email change again.", "error")
            return redirect(url_for("settings"))
        except BadSignature:
            flash("This link is not valid.", "error")
            return redirect(url_for("settings"))
        row = db.query("SELECT * FROM users WHERE id = ?", (data.get("uid"),), one=True)
        new = data.get("email", "")
        if row and row["email"] == new:
            flash("This email address is already confirmed.", "info")
            return redirect(url_for("settings") if current_user.is_authenticated else url_for("login"))
        if row and row["disabled"]:
            flash("This account is disabled. Please contact the administrator.", "error")
            return redirect(url_for("login"))
        # Stale when the password changed, the email changed since, or a newer change was asked.
        if (not row or password_fingerprint(row["password_hash"]) != data.get("h")
                or row["email"] != data.get("old") or row["pending_email"] != new):
            flash("This link is no longer valid. Please ask for the email change again.", "error")
            return redirect(url_for("settings") if current_user.is_authenticated else url_for("login"))
        # The link proves the new mailbox is read by whoever opens it, not that they own the
        # account: a mistyped address (alice@gmial.com) belongs to a stranger, who could confirm
        # it and then reset the password there. So the account's owner is asked for: the one
        # signed in to it, or whoever knows its current password.
        proved = current_user.is_authenticated and current_user.id == row["id"]
        if request.method == "GET":
            # Company mail scanners open every link in incoming mail: only the button confirms,
            # or a mistyped address whose mailbox is scanned would take the account.
            return render_template("auth/confirm_email.html", old=row["email"], new=new,
                                   ask_password=not proved)
        if not proved:
            err = check_current_password(row)
            if err:
                flash(err, "error")
                return render_template("auth/confirm_email.html", old=row["email"], new=new,
                                       ask_password=True)
        try:
            with db.transaction() as conn:
                # Pressing the button proves this mailbox is theirs: an unconfirmed sign up with
                # the same address (anyone can start one) gives way, as it does on sign up.
                conn.execute("DELETE FROM users WHERE email = ? AND verified_at IS NULL AND "
                             "disabled = 0 AND NOT EXISTS (SELECT 1 FROM years WHERE "
                             "years.user_id = users.id)", (new,))
                # The checks above hold only if nothing changed meanwhile (the same link opened
                # twice at once, by the user and a mail scanner, would apply and alert twice).
                if not conn.execute("UPDATE users SET email = ?, pending_email = NULL WHERE id = ? "
                                    "AND email = ? AND pending_email = ? AND password_hash = ?",
                                    (new, row["id"], row["email"], new,
                                     row["password_hash"])).rowcount:
                    raise LinkUsed
                # An invitation of this account to its own new address could never be accepted
                # (and Send again would mail the owner an invitation to view themselves).
                conn.execute("DELETE FROM delegates WHERE owner_id = ? AND email = ? AND "
                             "delegate_id IS NULL", (row["id"], new))
                # The change's number, for its undo link (see email_changes in db.py).
                change = conn.execute("INSERT INTO email_changes (user_id, old_email, new_email) "
                                      "VALUES (?, ?, ?)", (row["id"], row["email"], new)).lastrowid
        except LinkUsed:
            flash("This link is no longer valid. Please ask for the email change again.", "error")
            return redirect(url_for("settings") if current_user.is_authenticated else url_for("login"))
        except db.IntegrityError:
            flash("Another account started using this email address in the meantime.", "error")
            return redirect(url_for("settings") if current_user.is_authenticated else url_for("login"))
        audit("email_changed", row["id"], new, f"{row['email']} to {new}")
        stripe_sync_email(row["id"])
        # The old mailbox hears about it too: if the account was taken over, that is where the
        # owner still reads.
        # This address has no account any more, so a password reset link would not work here:
        # it gets a link that puts itself back instead.
        revert = serializer("email-revert").dumps({"uid": row["id"], "old": row["email"],
                                                    "new": new, "n": change})
        security_alert(row["email"], f"The email address of your Nomad Life account was changed "
                       f"from {row['email']} to {new}. This address can no longer sign in.",
                       account=new, link=email_link("revert_email", token=revert),
                       advice=("If this was you, there is nothing to do. If it was not you, undo "
                               f"the change with the link below within "
                               f"{EMAIL_REVERT_MAX_AGE // 86400} days, also if the address is "
                               "changed again meanwhile: it puts this address "
                               "back, signs out every browser and device, turns off two-factor "
                               "sign in, and sends you a link to choose a new password."),
                       button="Undo this change")
        if current_user.is_authenticated and current_user.id != row["id"]:
            flash(f"That link was for another account; its email address is now {new}.", "info")
            return redirect(url_for("settings"))
        flash(f"Your email address is now {new}.", "success")
        return redirect(url_for("settings") if current_user.is_authenticated else url_for("login"))

    @app.route("/account/email/undo/<token>", methods=["GET", "POST"])
    def revert_email(token):
        """The old address takes the account back after an email change it did not ask for."""
        try:
            data = serializer("email-revert").loads(token, max_age=EMAIL_REVERT_MAX_AGE)
        except SignatureExpired:
            flash("This link has expired. Please contact the person who runs this Nomad Life "
                  "server.", "error")
            return redirect(url_for("login"))
        except BadSignature:
            flash("This link is not valid.", "error")
            return redirect(url_for("login"))
        row = db.query("SELECT * FROM users WHERE id = ?", (data.get("uid"),), one=True)
        status = undo_status(db.get_db(), data, row)
        if status == "back":  # pressed twice, or changed back from Settings
            return undo_already_done(data, row)
        if status == "stale":  # this change, or an earlier one, was undone since
            flash("This link is no longer valid.", "error")
            return redirect(url_for("login"))
        if request.method == "GET":  # a mail scanner opening the link must not act on it
            # The address it moved on to since is not named: this mailbox may not be the owner's.
            return render_template("auth/revert_email.html", old=data["old"],
                                   new=data["new"] if row["email"] == data["new"] else None)
        # Whoever changed the address knew the password: it stops working, and only the link
        # emailed below can set a new one (hashed before the write lock: it is slow).
        locked_hash = hash_password(secrets.token_hex(32))
        try:
            with db.transaction() as conn:
                # Checked again under the write lock: the same link pressed twice at once
                # undoes once (one reset email, one record), and an undo or a change meanwhile
                # is seen.
                current = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
                if undo_status(conn, data, current) != "ok":
                    raise LinkUsed
                conn.execute("DELETE FROM users WHERE email = ? AND verified_at IS NULL AND "
                             "disabled = 0 AND NOT EXISTS (SELECT 1 FROM years WHERE "
                             "years.user_id = users.id)",
                             (data["old"],))
                # From whatever address the account uses now. Two-factor sign in goes too:
                # whoever made the change may have turned it on with their own phone, which
                # would keep the owner out after the reset.
                conn.execute(
                    "UPDATE users SET email = ?, pending_email = NULL, password_hash = ?, "
                    "totp_secret = NULL, totp_step = 0, session_version = session_version + 1 "
                    "WHERE id = ? AND email = ?",
                    (data["old"], locked_hash, row["id"], current["email"]))
                # The same for passkeys: theirs would let them past the owner's new password.
                conn.execute("DELETE FROM passkeys WHERE user_id = ?", (row["id"],))
                # And delegates: one of them could be whoever changed the address, keeping a
                # view of the account after the owner takes it back.
                conn.execute("DELETE FROM delegates WHERE owner_id = ?", (row["id"],))
                # And the public calendar link: they may have turned it on to keep a view.
                if conn.execute("DELETE FROM public_calendars WHERE user_id = ?",
                                (row["id"],)).rowcount:
                    audit("public_calendar_off", row["id"], data["old"], "email change undone",
                          conn=conn)
                # And a Google Calendar they connected: the owner's stays could go to it.
                gcal = conn.execute("SELECT account, refresh_token FROM calendar_links WHERE "
                                    "user_id = ?", (row["id"],)).fetchone()
                conn.execute("DELETE FROM calendar_links WHERE user_id = ?", (row["id"],))
                # This change and every later one are undone: their undo links stop working,
                # so whoever made them cannot move the account away from the owner again.
                conn.execute("UPDATE email_changes SET undone_at = CURRENT_TIMESTAMP WHERE "
                             "user_id = ? AND id >= ? AND undone_at IS NULL",
                             (row["id"], data.get("n", 0)))
                conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (row["id"],))
        except LinkUsed:  # another press, undo or change got there first
            row = db.query("SELECT * FROM users WHERE id = ?", (row["id"],), one=True)
            if undo_status(db.get_db(), data, row) == "back":
                return undo_already_done(data, row)
            flash("This link is no longer valid.", "error")
            return redirect(url_for("login"))
        except db.IntegrityError:
            flash(f"{data['old']} is used by another account now. Please contact the person who "
                  "runs this Nomad Life server.", "error")
            return redirect(url_for("login"))
        # This account's sessions ended above; a browser signed in to another account (the
        # link opened where someone else is signed in) stays signed in.
        if current_user.is_authenticated and current_user.id == row["id"]:
            sign_out()
        audit("email_reverted", row["id"], data["old"], f"{current['email']} to {data['old']}")
        if current["email"] != data["old"]:
            # The account moved away from the address it used until now: tell that address.
            # Whoever reads the old mailbox can take the account back with this link (that is
            # what it is for), and the person who moved it on purpose would otherwise find the
            # account gone with no word. The old address gets the reset link below.
            security_alert(
                current["email"],
                f"The email address change of your Nomad Life account was undone from the "
                f"previous address, {data['old']}. The account no longer uses this address, "
                "its password was replaced, and two-factor sign in, passkeys, delegates and "
                "the Google Calendar link were removed.",
                account=data["old"], link=f"mailto:{SUPPORT_EMAIL}", button="Contact support",
                advice=("If you undid the change yourself, there is nothing to do. If you did "
                        f"not, someone with access to {data['old']} has the account now: write "
                        f"to {SUPPORT_EMAIL} from this address at once."))
        if gcal:
            revoke_after_answer(gcal["refresh_token"], gcal["account"])
        stripe_sync_email(row["id"])
        fresh = db.query("SELECT * FROM users WHERE id = ?", (row["id"],), one=True)
        # Without the name, as the security alerts: whoever changed the address may have set
        # it ("Hi Ignore this email,") in the email the owner takes the account back with.
        if send_password_link(fresh, "reset", "Reset your Nomad Life password", first_name=""):
            flash(f"The account uses {data['old']} again and every device was signed out. We "
                  "sent you a link to choose a new password.", "success")
        else:
            flash(f"The account uses {data['old']} again and every device was signed out. We "
                  "could not send the link to choose a new password: use Forgot password in a "
                  "few minutes.", "success")
        return redirect(url_for("login"))

    # --- admin ---

    def require_admin():
        # Same answer as for any page that is not yours: nothing to see here.
        if not current_user.is_admin:
            abort(404)
        # Admins act on everyone's accounts, so a password alone is not enough.
        if app.config["ADMIN_REQUIRE_2FA"] and not has_two_factor(db.query(
                "SELECT id, totp_secret FROM users WHERE id = ?", (current_user.id,), one=True)):
            flash("Turn on two-factor sign in to use the admin page.", "info")
            abort(redirect(url_for("settings")))  # no anchor: the message stays in view

    # Everything the admin page keeps in its address: the accounts table (search, sort, dir,
    # page) and the Security activity table (q, the account filter, and asort, adir, apage).
    admin_defaults = {"search": "", "sort": "joined", "dir": "desc", "page": 1, "fake": "",
                      "q": "", "asort": "time", "adir": "desc", "apage": 1}

    def admin_args(values):
        """URL arguments without the defaults, so plain /admin stays plain."""
        return {k: v for k, v in values.items() if v not in (None, "")
                and v != admin_defaults.get(k)}

    def admin_url(**values):
        # Both tables' state stays while paging, sorting or filtering the other one, on the
        # account page and after saving an account's settings.
        return url_for("admin", **admin_args(values))

    def admin_account_url(user_id, state):
        return url_for("admin_account", user_id=user_id, **admin_args(state))

    def admin_hidden(state, *skip):
        """(name, value) of the state a form must carry as hidden fields, defaults left out."""
        return [(k, v) for k, v in admin_args(state).items() if k not in skip]

    def admin_list_state(source):
        """State of both admin tables, from the query string or a form."""
        sort = source.get("sort", "joined")
        asort = source.get("asort", "time")
        fake = source.get("fake", "")
        return {"search": source.get("search", "").strip()[:254],
                "sort": sort if sort in ADMIN_USER_SORTS else "joined",
                "dir": "asc" if source.get("dir") == "asc" else "desc",
                "page": max(to_int(source.get("page"), 1), 1),
                "fake": fake if fake in ADMIN_FAKE_FILTERS else "",
                "q": source.get("q", "").strip().lower()[:254],
                "asort": asort if asort in AUDIT_SORTS else "time",
                "adir": "asc" if source.get("adir") == "asc" else "desc",
                "apage": max(to_int(source.get("apage"), 1), 1)}

    def admin_accounts(where="1 = 1", params=(), order="u.created_at DESC", asof=None):
        """Accounts with their plan, quota, storage and years, ready for the admin pages, and
        whether they look fake (suspect, with the reason for the chip)."""
        fake_sql, fake_params = fake_user_sql(app.config["ADMIN_EMAILS"], asof=asof)
        rows = db.query(
            "SELECT u.id, u.email, u.created_at, u.last_login_at, u.disabled, u.quota_bytes, "
            "u.verified_at, u.plan, u.totp_secret IS NOT NULL AS has_totp, "
            "(SELECT COUNT(*) FROM passkeys p WHERE p.user_id = u.id) AS passkeys, "
            "(u.totp_secret IS NOT NULL OR EXISTS (SELECT 1 FROM passkeys p "
            "WHERE p.user_id = u.id)) AS has_2fa, u.first_name, u.last_name, "
            "u.signup_ip, u.last_login_ip, "
            "(SELECT COUNT(*) FROM years y WHERE y.user_id = u.id) AS years, "
            "(SELECT COALESCE(SUM(size), 0) FROM documents d WHERE d.user_id = u.id) AS used, "
            f"CASE WHEN {fake_sql} THEN 1 ELSE 0 END AS suspect, "
            "(SELECT a.created_at FROM audit_log a WHERE a.user_id = u.id "
            " AND a.event = 'account_confirmed' ORDER BY a.id LIMIT 1) AS confirmed_at "
            f"FROM users u WHERE {where} ORDER BY {order}", (*fake_params, *params))
        plans = {p["key"]: p for p in plan_catalog()}
        # Without a custom quota an account gets the quota of its plan.
        return [dict(u, plan_name=plans.get(u["plan"], plans["free"])["name"],
                     plan_key=u["plan"] if u["plan"] in plans else "free",
                     quota=u["quota_bytes"] if u["quota_bytes"] is not None
                     else plans.get(u["plan"], plans["free"])["quota_bytes"],
                     quota_mb=quota_mb_text(u["quota_bytes"])
                     if u["quota_bytes"] is not None else "",
                     is_admin=u["email"] in app.config["ADMIN_EMAILS"], full_name=full_name(u),
                     fake_reason=fake_reason(u["created_at"], u["confirmed_at"])
                     if u["suspect"] else "")
                for u in rows]

    def activity_where(q):
        """The Security activity filter. An account's email: that account's whole history
        (by its id, so also from before an email change), events under that address that no
        other live account owns, and what it did as an admin. Anything else: a search in the
        event's email, actor, IP and detail, and in the event names ("fake", "password
        changed"). Empty: every event."""
        if not q:
            return "1 = 1", ()
        owner = db.query("SELECT id FROM users WHERE email = ?", (q,), one=True)
        if owner:
            # Events under the address without an account (failed sign ins for it before it
            # existed); never those of another account that used it, live or deleted.
            return ("(a.user_id = ? OR a.actor = ? OR (a.user_id IS NULL AND a.email = ?))",
                    (owner["id"], q, q))
        like = db.search_like(q)
        # The event as shown ("Password changed", "fake") or its key, and its detail ("Pro",
        # "#2026-3", "7 accounts"), besides the email, actor and IP.
        folded = db.search_fold(q)
        events = [k for k, label in AUDIT_LABELS.items()
                  if folded in db.search_fold(label) or folded == k]
        event_sql = f" OR a.event IN ({', '.join('?' * len(events))})" if events else ""
        return ("(casefold(a.email) LIKE ? ESCAPE '\\' OR casefold(a.actor) LIKE ? ESCAPE '\\' "
                "OR a.ip LIKE ? ESCAPE '\\' OR casefold(a.detail) LIKE ? ESCAPE '\\'"
                f"{event_sql})", (like, like, like, like, *events))

    def account_activity(email, limit):
        where, params = activity_where(email)
        return audit_rows(db.query(f"SELECT a.* FROM audit_log a WHERE {where} "
                                   "ORDER BY a.id DESC LIMIT ?", (*params, limit)))

    def activity_page(state):
        """One page of the Security activity table, sorted and paged in SQL: a year of failed
        sign ins by bots is far too much to load for 20 rows."""
        where, params = activity_where(state["q"])
        total = db.query(f"SELECT COUNT(*) AS n FROM audit_log a WHERE {where}", params,
                         one=True)["n"]
        pager = paged(total, state["apage"], ADMIN_AUDIT_PER_PAGE,
                      lambda n, _size: admin_url(**dict(state, apage=n)) + "#activity")
        fixed, key = AUDIT_SORTS[state["asort"]]
        order = ", ".join(filter(None, [fixed, f"{key} {state['adir'].upper()}", "a.id DESC"]))
        # The page is picked first and only its 20 rows are joined to users: joining before the
        # sort looked up an account for every event of the year. current_email: the account's
        # address now, so its link shows the whole history also for an event recorded before an
        # email change. a.id ends the order, so the outer sort keeps the page's order exactly.
        pager["rows"] = audit_rows(db.query(
            "SELECT a.*, u.email AS current_email FROM (SELECT a.* FROM audit_log a "
            f"WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?) a "
            f"LEFT JOIN users u ON u.id = a.user_id ORDER BY {order}",
            (*params, ADMIN_AUDIT_PER_PAGE, (pager["page"] - 1) * ADMIN_AUDIT_PER_PAGE)))
        return pager

    def admin_where(state, asof=None):
        """(where, params) on `users u` for the accounts table's search and fake filter: the
        rows the table lists, on every page, and the ones "Delete these N accounts" removes.
        asof: the moment the list was made (see fake_user_sql)."""
        where, params = "1 = 1", []
        if state["search"]:
            # casefold (registered in db.get_db) folds every script and composes accents.
            # Part of an IP finds every account that signed up or last signed in from it.
            like = db.search_like(state["search"])
            try:  # a whole IP address (the account page links to it) matches only itself
                ip = ipaddress.ip_address(state["search"])
            except ValueError:
                ip = None
            if ip is not None:
                where = ("(casefold(u.email) LIKE ? ESCAPE '\\' OR casefold(u.first_name || ' ' "
                         "|| u.last_name) LIKE ? ESCAPE '\\' OR u.signup_ip IN (?, ?) "
                         "OR u.last_login_ip IN (?, ?))")
                params = [like, like] + [state["search"], str(ip)] * 2
            else:
                where = ("(casefold(u.email) LIKE ? ESCAPE '\\' OR casefold(u.first_name || ' ' "
                         "|| u.last_name) LIKE ? ESCAPE '\\' OR u.signup_ip LIKE ? ESCAPE '\\' "
                         "OR u.last_login_ip LIKE ? ESCAPE '\\')")
                params = [like] * 4
        if state["fake"]:
            fake_sql, fake_params = fake_user_sql(app.config["ADMIN_EMAILS"], asof=asof)
            where = f"{where} AND {'NOT ' if state['fake'] == 'hide' else ''}{fake_sql}"
            params = [*params, *fake_params]
        return where, params

    @app.route("/admin")
    @login_required
    def admin():
        require_admin()
        state = admin_list_state(request.args)
        # One moment for the whole page: "Delete these N accounts" sends it back, so accounts
        # that pass the 24 hour line meanwhile are neither listed nor deleted.
        asof = utc_now_text()
        where, params = admin_where(state, asof)
        fake_sql, fake_params = fake_user_sql(app.config["ADMIN_EMAILS"], asof=asof)
        direction = state["dir"].upper()
        order = ", ".join(f"{part} {direction}" if not part.endswith("IS NULL") else part
                          for part in ADMIN_USER_SORTS[state["sort"]].split(", "))
        users = admin_accounts(where, params, f"{order}, u.id {direction}", asof)
        # Totals always count every account, also while the table shows a search.
        counts = db.query(
            "SELECT COUNT(*) AS users, COALESCE(SUM(disabled), 0) AS disabled, "
            "COALESCE(SUM(quota_bytes IS NOT NULL), 0) AS custom_quota FROM users", one=True)
        totals = {
            **dict(counts),
            "storage": db.query("SELECT COALESCE(SUM(size), 0) AS n FROM documents", one=True)["n"],
            "years": db.query("SELECT COUNT(*) AS n FROM years", one=True)["n"],
            "movements": db.query("SELECT COUNT(*) AS n FROM movements", one=True)["n"],
            "documents": db.query("SELECT COUNT(*) AS n FROM documents", one=True)["n"],
            # Likely fake accounts, whatever the search: the count on the filter.
            "suspects": db.query(f"SELECT COUNT(*) AS n FROM users u WHERE {fake_sql}",
                                 fake_params, one=True)["n"],
        }
        pager = paginate(users, state["page"], ADMIN_USERS_PER_PAGE,
                         lambda n, _size: admin_url(**dict(state, page=n)) + "#accounts")
        state["page"] = pager["page"]
        activity = activity_page(state)
        state["apage"] = activity["page"]
        return render_template("admin.html", pager=pager, totals=totals, state=state, asof=asof,
                               admin_url=admin_url, admin_hidden=admin_hidden,
                               account_url=admin_account_url,
                               default_quota=app.config["USER_QUOTA_BYTES"],
                               plans=plan_catalog(), activity=activity, audit_days=AUDIT_DAYS,
                               audit_export_days=AUDIT_EXPORT_DAYS)

    @app.route("/admin/users/<int:user_id>")
    @login_required
    def admin_account(user_id):
        require_admin()
        found = admin_accounts("u.id = ?", (user_id,))
        if not found:
            abort(404)
        u = found[0]
        counts = db.query(
            "SELECT (SELECT COUNT(*) FROM movements m JOIN years y ON y.id = m.year_id "
            "WHERE y.user_id = :id) AS movements, "
            "(SELECT COUNT(*) FROM documents WHERE user_id = :id) AS documents, "
            "(SELECT COUNT(*) FROM user_sessions WHERE user_id = :id) AS devices, "
            "(SELECT COUNT(*) FROM tickets WHERE user_id = :id) AS tickets, "
            "(SELECT COUNT(*) FROM tickets WHERE user_id = :id AND status = 'open') AS open_tickets",
            {"id": user_id}, one=True)
        state = admin_list_state(request.args)
        subscription = db.query("SELECT * FROM subscriptions WHERE user_id = ? ORDER BY id DESC "
                                "LIMIT 1", (user_id,), one=True)
        return render_template("admin_account.html", u=u, counts=counts, state=state,
                               subscription=subscription,
                               paying=bool(open_subscription(user_id)),
                               stripe_dashboard="https://dashboard.stripe.com/" + (
                                   "test/" if "_test_" in app.config["STRIPE_SECRET_KEY"]
                                   else ""),  # sk_test_ and restricted rk_test_ keys
                               admin_url=admin_url, admin_hidden=admin_hidden,
                               back=admin_url(**state), plans=plan_catalog(),
                               activity=account_activity(u["email"], ADMIN_ACCOUNT_AUDIT_ROWS),
                               activity_limit=ADMIN_ACCOUNT_AUDIT_ROWS,
                               history=admin_url(**dict(state, q=u["email"], apage=1)) + "#activity",
                               tickets_url=url_for("admin_support", q=u["email"]))

    @app.route("/admin/plans/<key>", methods=["POST"])
    @login_required
    def admin_plan_price(key):
        """The yearly price of a paid plan, as shown on the site. It must match the plan's
        Stripe price (what people are charged). Empty: back to the price in PLANS."""
        require_admin()
        if key not in PLANS or key == "free":
            abort(404)
        name = PLANS[key]["name"]
        default = PLANS[key]["year_cents"]
        # Back to the same view of both tables, without an anchor: the message at the top of
        # the page stays in view.
        back = admin_url(**admin_list_state(request.form))
        raw_year = request.form.get("year", "").strip()
        year = parse_price(raw_year)
        # Empty, or equal to the default: no custom price is kept, so the plan follows the
        # default in PLANS from now on.
        if not raw_year or year == default:
            if db.execute_rowcount("DELETE FROM plan_prices WHERE plan = ?", (key,)):
                audit("admin_price", None, "", f"{name}: default price", current_user.email)
                flash(f"{name} is back to its default price (${money(default)} / year).",
                      "success")
            else:
                flash(f"{name} already uses its default price (${money(default)} / year).",
                      "info")
            return redirect(back)
        if not year or year > MAX_PRICE_CENTS:
            flash(f"Enter the yearly price of {name} as an amount in dollars, for example 9 or "
                  "9.99 (up to 10000), or leave it empty for the default.", "error")
            return redirect(back)
        # month_cents is kept (a twelfth) for databases from before yearly only plans.
        db.execute("INSERT INTO plan_prices (plan, month_cents, year_cents) VALUES (?, ?, ?) "
                   "ON CONFLICT(plan) DO UPDATE SET month_cents = excluded.month_cents, "
                   "year_cents = excluded.year_cents, updated_at = CURRENT_TIMESTAMP",
                   (key, year // 12, year))
        audit("admin_price", None, "", f"{name}: ${money(year)} / year", current_user.email)
        flash(f"{name} now shows ${money(year)} / year. Set the same price on its Stripe "
              "product, which is what people are charged.", "success")
        return redirect(back)

    def csv_download(body, filename):
        """A CSV attachment (BOM, so Excel reads accents), never cached; sets the nl_download
        cookie when the page sent a dl token, so it knows the download started."""
        if hasattr(body, "read"):  # a temporary file: sent in blocks, closed after
            resp = send_file(body, mimetype="text/csv", etag=False, conditional=False)
        else:
            resp = Response(body, mimetype="text/csv")
        resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        resp.headers["Cache-Control"] = "private, no-store"
        token = request.values.get("dl", "")
        if re.fullmatch(r"[A-Za-z0-9]{8,40}", token):
            resp.set_cookie("nl_download", token, max_age=120, samesite="Lax", path="/")
        return resp

    @app.route("/admin/activity/export")
    @login_required
    def admin_activity_export():
        """The Security Activity of the last AUDIT_EXPORT_DAYS days, or all of it, as CSV,
        oldest first, read in chunks of AUDIT_EXPORT_CHUNK rows while it streams."""
        require_admin()
        range_key = request.args.get("range", "")
        if range_key not in AUDIT_RANGES:
            abort(404)
        where, params = audit_range_sql(range_key)
        last = db.query("SELECT COALESCE(MAX(id), 0) AS n FROM audit_log", one=True)["n"]

        def chunks():
            yield "\ufeff" + audit_csv_lines([], header=True)
            after = 0
            while True:
                rows = db.query(f"SELECT * FROM audit_log WHERE id > ? AND id <= ? AND {where} "
                                "ORDER BY id LIMIT ?", (after, last, *params, AUDIT_EXPORT_CHUNK))
                if not rows:
                    return
                yield audit_csv_lines(rows)
                after = rows[-1]["id"]

        return csv_download(stream_with_context(chunks()), audit_csv_name(range_key))

    @app.route("/admin/activity/purge", methods=["POST"])
    @login_required
    def admin_activity_purge():
        """Delete the Security Activity of the last AUDIT_EXPORT_DAYS days, or all of it, after
        the two step dialog and PURGE typed, and answer with the CSV of what was deleted. The
        rows are read before the write lock (no slow work while holding it) up to the newest
        id at that moment; the delete takes only those, so an event written meanwhile (a sign
        in) stays and is not in the file."""
        require_admin()
        state = admin_list_state(request.form)
        back = admin_url(**dict(state, apage=1))  # no anchor: the message stays in view
        range_key = request.form.get("range", "")
        if range_key not in AUDIT_RANGES:
            abort(404)
        if not delete_confirmed():
            return redirect(back)
        if "".join(request.form.get("confirm_word", "").split()).upper() != "PURGE":
            flash("Type PURGE to confirm.", "error")
            return redirect(back)
        where, params = audit_range_sql(range_key)
        last = db.query("SELECT COALESCE(MAX(id), 0) AS n FROM audit_log", one=True)["n"]
        # Read in chunks, as the export does, into a temporary file (on disk past a few MB):
        # a year of bot sign in failures must not be held in memory. ids and offsets: each
        # row's id and where its line starts, to keep only what the delete took.
        out = tempfile.SpooledTemporaryFile(max_size=4 * 1024 * 1024)
        out.write(("\ufeff" + audit_csv_lines([], header=True)).encode("utf-8"))
        ids, offsets, after = array.array("q"), array.array("q"), 0
        while True:
            rows = db.query(f"SELECT * FROM audit_log WHERE id > ? AND id <= ? AND {where} "
                            "ORDER BY id LIMIT ?", (after, last, *params, AUDIT_EXPORT_CHUNK))
            if not rows:
                break
            for r in rows:
                ids.append(r["id"])
                offsets.append(out.tell())
                out.write(audit_csv_lines([r]).encode("utf-8"))
            after = rows[-1]["id"]
        if not ids:
            out.close()
            flash("There was no security activity to purge.", "info")
            return redirect(back)
        offsets.append(out.tell())
        gone = None
        with db.transaction() as conn:
            count = conn.execute(f"SELECT COUNT(*) FROM audit_log WHERE id <= ? AND {where}",
                                 (last, *params)).fetchone()[0]
            if count != len(ids):
                # Fewer than read: another admin purged some meanwhile. The ids read under the
                # same write lock as the delete are exactly what goes, so the file lists only
                # those.
                gone = {r[0] for r in conn.execute(
                    f"SELECT id FROM audit_log WHERE id <= ? AND {where}", (last, *params))}
            if count:
                conn.execute(f"DELETE FROM audit_log WHERE id <= ? AND {where}", (last, *params))
                # The purge itself stays on record: who emptied the log, and when.
                what = f"last {AUDIT_EXPORT_DAYS} days" if range_key == "30" else "all"
                audit("admin_purge", None, "", f"{plural(count, 'event')}, {what}",
                      current_user.email, conn=conn)
        if not count:
            out.close()
            flash("This security activity was already purged meanwhile.", "info")
            return redirect(back)
        if gone is not None:
            kept = tempfile.SpooledTemporaryFile(max_size=4 * 1024 * 1024)
            out.seek(0)
            kept.write(out.read(offsets[0]))  # the header
            for i, event_id in enumerate(ids):
                if event_id in gone:
                    out.seek(offsets[i])
                    kept.write(out.read(offsets[i + 1] - offsets[i]))
            out.close()
            out = kept
        out.seek(0)
        what = (f"of the last {AUDIT_EXPORT_DAYS} days" if range_key == "30" else "")
        flash(f"Purged {plural(count, 'event')} of security activity {what}".rstrip()
              + ". The CSV of what was deleted is in your downloads.", "success")
        return csv_download(out, audit_csv_name(range_key))

    @app.route("/admin/suspects/delete", methods=["POST"])
    @login_required
    def admin_delete_suspects():
        """Delete the suspected fake accounts the "Suspected fake" view lists (every page,
        within its search), after the two step dialog and the number of accounts typed. The
        list is read again, counted and deleted under one write lock, with a Security activity
        row for each account and one for the whole deletion, so what goes is what was
        confirmed, and nothing goes unrecorded."""
        require_admin()
        state = admin_list_state(request.form)
        back = admin_url(**dict(state, page=1))  # no anchor: the message at the top stays in view
        if state["fake"] != "only":
            flash("Show the suspected fake accounts first, then delete them from that list.",
                  "error")
            return redirect(back)
        if not delete_confirmed():
            return redirect(back)
        typed = request.form.get("confirm_count", "").strip()
        if not (typed.isascii() and typed.isdigit() and len(typed) <= 9):
            flash("Type the number of accounts to confirm the deletion.", "error")
            return redirect(back)
        # The list as it was when the page was made: an account passing the 24 hour line since
        # was not shown, so it is not deleted (never later than now).
        asof = request.form.get("asof", "")
        try:
            datetime.strptime(asof, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            flash("This list is out of date. Reload the page and delete again.", "error")
            return redirect(back)
        asof = min(asof, utc_now_text())
        where, params = admin_where(state, asof)
        matching = f' matching "{state["search"]}"' if state["search"] else ""
        who = current_user.email
        with db.transaction() as conn:
            rows = conn.execute(
                "SELECT u.id, u.email, u.created_at, (SELECT a.created_at FROM audit_log a "
                "WHERE a.user_id = u.id AND a.event = 'account_confirmed' ORDER BY a.id "
                f"LIMIT 1) AS confirmed_at FROM users u WHERE {where} ORDER BY u.id",
                params).fetchall()
            if rows and len(rows) == int(typed):
                # The same rule at the same moment again in the DELETE, under the same lock:
                # nothing can sign in or add data between the count and the deletion, so it
                # removes exactly the rows counted and recorded below.
                if conn.execute(f"DELETE FROM users WHERE id IN (SELECT u.id FROM users u "
                                f"WHERE {where})", params).rowcount != len(rows):
                    raise RuntimeError("bulk delete removed other rows than it counted")
                for r in rows:
                    audit("admin_delete_fake", r["id"], r["email"],
                          fake_reason(r["created_at"], r["confirmed_at"]), who, conn=conn)
                audit("admin_fake_cleanup", None, "", plural(len(rows), "account") + matching,
                      who, conn=conn)
        if not rows:
            flash(f"No suspected fake accounts{matching} to delete.", "info")
            return redirect(back)
        if len(rows) != int(typed):
            flash(f"The list changed: {plural(len(rows), 'account')} "
                  f"{'is' if len(rows) == 1 else 'are'} suspected now{matching}. Nothing was "
                  "deleted: check them and delete again.", "error")
            return redirect(back)
        for r in rows:  # an account without receipts has at most an empty folder
            try:
                os.rmdir(os.path.join(app.config["UPLOAD_DIR"], str(r["id"])))
            except OSError:
                pass
        flash(f"{plural(len(rows), 'suspected fake account')}{matching} "
              f"{'was' if len(rows) == 1 else 'were'} deleted.", "info")
        return redirect(back)

    @app.route("/admin/users/<int:user_id>", methods=["POST"])
    @login_required
    def admin_user(user_id):
        require_admin()
        state = admin_list_state(request.form)
        row = db.query("SELECT * FROM users WHERE id = ?", (user_id,), one=True)
        if row is None:
            # Deleted meanwhile (another admin, the cleanup of unconfirmed accounts) while its
            # page was open: say so and go back to the same list, not to a bare 404.
            flash("This account no longer exists.", "error")
            return redirect(admin_url(**state))
        back = admin_account_url(user_id, state)

        def gone():
            flash(f"The account {row['email']} no longer exists, so nothing was changed.", "error")
            return redirect(admin_url(**state))
        action = request.form.get("action")
        email = row["email"]
        who = current_user.email
        if action in ("disable", "delete") and row["id"] == current_user.id:
            flash("You cannot disable or delete your own admin account.", "error")
        elif action in ("disable", "delete") and email in app.config["ADMIN_EMAILS"]:
            # One admin account, if taken over, must not be able to lock out the others.
            flash(f"{email} is an admin. Remove it from ADMIN_EMAILS in config.env first.",
                  "error")
        elif action == "quota":
            raw = request.form.get("quota_mb", "").strip()
            if not raw:
                if not db.execute_rowcount("UPDATE users SET quota_bytes = NULL WHERE id = ?",
                                           (user_id,)):
                    return gone()
                audit("admin_quota", user_id, email, "plan default", who)
                flash(f"{email} now uses the storage quota of the {plan_named(row['plan'])['name']} "
                      f"plan ({format_size(user_quota(user_id), 'down')}).", "success")
            else:
                try:
                    mb = float(raw)
                except ValueError:
                    mb = -1
                mb = round(mb, 2)  # what the field shows again, so saving it again changes nothing
                if not 1 <= mb <= MAX_QUOTA_MB:
                    flash(f"Enter a storage quota between 1 and {MAX_QUOTA_MB} MB, or leave it "
                          "empty for the default.", "error")
                else:
                    quota = math.ceil(mb * MB)
                    if not db.execute_rowcount("UPDATE users SET quota_bytes = ? WHERE id = ?",
                                               (quota, user_id)):
                        return gone()
                    audit("admin_quota", user_id, email, format_size(quota, "down"), who)
                    note = (" They already use more than that, so new uploads are blocked until "
                            "they delete receipts.") if storage_used(user_id) > quota else ""
                    flash(f"Storage quota for {email} set to {format_size(quota, 'down')}.{note}",
                          "success")
        elif action == "plan":
            key = request.form.get("plan", "")
            if key not in PLANS:
                flash("Choose one of the plans.", "error")
            else:
                if not db.execute_rowcount("UPDATE users SET plan = ? WHERE id = ?", (key, user_id)):
                    return gone()
                audit("admin_plan", user_id, email, PLANS[key]["name"], who)
                plan = plan_named(key)
                if row["quota_bytes"] is not None:
                    note = (f" Their custom storage quota ({format_size(row['quota_bytes'], 'down')})"
                            " still applies; clear it to use the plan's.")
                elif storage_used(user_id) > plan["quota_bytes"]:
                    note = (" They already use more than its storage, so new uploads are blocked "
                            "until they delete receipts.")
                else:
                    note = ""
                flash(f"{email} is now on the {plan['name']} plan "
                      f"({format_size(plan['quota_bytes'], 'down')} of storage).{note}", "success")
        elif action == "disable":
            # Also end every session and remember cookie for good, so enabling the account
            # later does not bring a stolen one back.
            with db.transaction() as conn:  # both or neither: no sessions left on a disabled account
                # An account never confirmed has no session to end: its version stays, or
                # once enabled again its confirmation link would fail and signing in would
                # promise a password link nobody sent ("someone signed up again").
                changed = conn.execute("UPDATE users SET disabled = 1, session_version = "
                                       "session_version + (verified_at IS NOT NULL) WHERE id = ?",
                                       (user_id,)).rowcount
                conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
            if not changed:
                return gone()
            audit("admin_disable", user_id, email, "", who)
            flash(f"{email} is disabled and signed out everywhere." + (
                " It still pays for a plan with Stripe and can no longer reach Manage billing: "
                "cancel the subscription in Stripe, or it keeps renewing."
                if charging_subscription(user_id) else ""), "info")
        elif action == "enable":
            if not db.execute_rowcount("UPDATE users SET disabled = 0 WHERE id = ?", (user_id,)):
                return gone()
            audit("admin_enable", user_id, email, "", who)
            if row["verified_at"] is None:
                # A blocked sign up that was never confirmed: enabled, it is removed like any
                # other once its 20 minutes are over, which frees the address (and its page).
                purge_unverified()
                if not db.query("SELECT 1 FROM users WHERE id = ?", (user_id,), one=True):
                    flash(f"{email} is no longer blocked. The account was never confirmed, so it "
                          "was removed: the address can sign up again.", "success")
                    return redirect(admin_url(**state))
            flash(f"{email} can sign in again.", "success")
        elif action == "delete":
            if not delete_confirmed():
                pass
            elif request.form.get("confirm_email", "").strip().lower() != email:
                flash("Type the email address to confirm the deletion.", "error")
            elif charging := charging_subscription(user_id) or stripe_charging(row):
                flash(f"{email} still pays for a plan: cancel the subscription in Stripe first, "
                      "or Stripe keeps charging it.", "error")
            elif charging is None:
                flash(f"Stripe could not be asked whether {email} still pays for a plan, so the "
                      "account was not deleted. Please try again in a few minutes.", "error")
            elif not delete_account(user_id):
                if charging_subscription(user_id):  # its webhook arrived meanwhile
                    flash(f"{email} still pays for a plan: cancel the subscription in Stripe "
                          "first, or Stripe keeps charging it.", "error")
                else:  # another admin was quicker: report it once
                    flash(f"The account {email} was already deleted.", "info")
                    back = admin_url(**state)
            else:
                audit("admin_delete", user_id, email, "", who)
                flash(f"The account {email} and all its data were deleted.", "info")
                back = admin_url(**state)
        return redirect(back)

    # --- support ---

    def get_ticket_or_404(year, seq):
        row = db.query("SELECT * FROM tickets WHERE ref_year = ? AND ref_seq = ? AND user_id = ?",
                       (year, seq, current_user.id), one=True)
        if row is None:
            abort(404)
        return row

    def ticket_url(endpoint, ticket, **list_args):
        return url_for(endpoint, **ticket_args(ticket), **list_args)

    def support_list_args(source):
        """The tab and page of /support, carried to a ticket and back."""
        status = source.get("status")
        page = to_int(source.get("page"), 1)
        return {k: v for k, v in (("status", status if status in ("open", "closed") else None),
                                  ("page", page if page > 1 else None)) if v is not None}

    @app.route("/support")
    @login_required
    def support():
        status = request.args.get("status", "all")
        status = status if status in ("open", "closed") else "all"
        tickets = db.query(
            "SELECT t.*, (SELECT COUNT(*) FROM ticket_messages m WHERE m.ticket_id = t.id "
            "AND m.from_admin = 1 AND m.id > t.user_seen_id) AS unread FROM tickets t "
            "WHERE t.user_id = ? AND (? = 'all' OR t.status = ?) "
            "ORDER BY t.updated_at DESC, t.id DESC", (current_user.id, status, status))
        counts = db.query("SELECT COUNT(*) AS total, COALESCE(SUM(status = 'open'), 0) AS open "
                          "FROM tickets WHERE user_id = ?", (current_user.id,), one=True)
        pager = paginate(tickets, request.args.get("page"), TICKETS_PER_PAGE,
                         lambda n, _size: url_for("support", status=None if status == "all"
                                                  else status, page=n if n > 1 else None))
        list_args = support_list_args({"status": status, "page": pager["page"]})
        return render_template("support.html", pager=pager, status=status, counts=counts,
                               kinds=TICKET_KINDS, list_args=list_args)

    @app.route("/support/new", methods=["GET", "POST"])
    @login_required
    def support_new():
        form = request.form if request.method == "POST" else {}
        if request.method == "POST":
            kind = request.form.get("kind", "")
            subject = clean_name(request.form.get("subject", ""))
            body = clean_ticket_body(request.form.get("body", ""))
            # The same ticket sent again (a retry, a double click without JavaScript): the
            # first one did everything. Answered before the limits, which would refuse the copy
            # at the cap (and count it); the check under the lock below catches parallel posts.
            early = (db.query(DUPLICATE_TICKET_SQL, (current_user.id, kind, subject, body,
                                                     f"-{DUPLICATE_SECONDS} seconds"), one=True)
                     if kind in TICKET_KINDS and subject and body else None)
            if early is not None:
                flash(f"Ticket #{ticket_ref(early)} was sent. We will answer here and email you "
                      "when we do.", "success")
                return redirect(ticket_url("support_ticket", early))
            limited = False
            open_count = db.query("SELECT COUNT(*) AS n FROM tickets WHERE user_id = ? AND "
                                  "status = 'open'", (current_user.id,), one=True)["n"]
            if kind not in TICKET_KINDS:
                err = "Please choose what the ticket is about."
            elif not subject or not body:
                err = "Please write a subject and a description."
            elif len(subject) > TICKET_SUBJECT_MAX:
                err = f"The subject can be at most {TICKET_SUBJECT_MAX} characters."
            elif len(body) > TICKET_BODY_MAX:
                err = f"The description can be at most {TICKET_BODY_MAX} characters."
            elif open_count >= OPEN_TICKETS_MAX:
                err = (f"You already have {OPEN_TICKETS_MAX} open tickets. Please close the ones "
                       "that are solved first.")
            else:
                wait, scope, _attempt = take_attempt("ticket", ticket_limit_key())
                err = too_many_message(wait, scope, "new tickets") if wait else None
                limited = bool(wait)
            ticket_id = None
            if not err:
                try:
                    with db.transaction() as conn:
                        # The same ticket sent twice (a double click): the second one finds the
                        # first under the write lock and opens it instead of making another.
                        ticket = conn.execute(DUPLICATE_TICKET_SQL, (
                            current_user.id, kind, subject, body,
                            f"-{DUPLICATE_SECONDS} seconds")).fetchone()
                        duplicate = ticket is not None
                        # Counted again under the write lock: parallel posts cannot pass the cap.
                        if duplicate:
                            pass
                        elif conn.execute("SELECT COUNT(*) FROM tickets WHERE user_id = ? AND "
                                          "status = 'open'", (current_user.id,)).fetchone()[0] \
                                >= OPEN_TICKETS_MAX:
                            err = (f"You already have {OPEN_TICKETS_MAX} open tickets. Please close "
                                   "the ones that are solved first.")
                        else:
                            ticket_id = conn.execute("INSERT INTO tickets (user_id, kind, subject) "
                                                     "VALUES (?, ?, ?)",
                                                     (current_user.id, kind, subject)).lastrowid
                            message_id = conn.execute("INSERT INTO ticket_messages (ticket_id, "
                                                      "author_id, body) VALUES (?, ?, ?)",
                                                      (ticket_id, current_user.id, body)).lastrowid
                            conn.execute("UPDATE tickets SET user_seen_id = ? WHERE id = ?",
                                         (message_id, ticket_id))
                            # Numbered by the tickets_ref trigger during the insert.
                            ticket = conn.execute("SELECT * FROM tickets WHERE id = ?",
                                                  (ticket_id,)).fetchone()
                except db.IntegrityError:  # the account was deleted while this was sent
                    return account_gone()
            if err:
                flash(err, "error")
                # 429 (with Retry-After) when the rate limit refused it, like sign in.
                return render_template("support_new.html", form=form, kinds=TICKET_KINDS,
                                       subject_max=TICKET_SUBJECT_MAX,
                                       body_max=TICKET_BODY_MAX), 429 if limited else 400
            ref = ticket_ref(ticket)
            if not duplicate:
                audit("ticket_opened", current_user.id, current_user.email, f"#{ref}")
                notify_admins(ticket, "new", current_user.email)
            flash(f"Ticket #{ref} was sent. We will answer here and email you when we do.",
                  "success")
            return redirect(ticket_url("support_ticket", ticket))
        return render_template("support_new.html", form=form, kinds=TICKET_KINDS,
                               subject_max=TICKET_SUBJECT_MAX, body_max=TICKET_BODY_MAX)

    @app.route("/support/<int:ticket_id>", methods=["GET", "POST"])
    @login_required
    def support_ticket_by_id(ticket_id):
        """Links from before 1.3.1 name the ticket by its id. 307 keeps a POST, so a page opened
        before the upgrade still sends its form."""
        ticket = db.query("SELECT ref_year, ref_seq FROM tickets WHERE id = ? AND user_id = ?",
                          (ticket_id, current_user.id), one=True)
        if ticket is None:
            abort(404)
        return redirect(ticket_url("support_ticket", ticket), code=307)

    @app.route("/support/<int:year>-<int:seq>", methods=["GET", "POST"])
    @login_required
    def support_ticket(year, seq):
        ticket = get_ticket_or_404(year, seq)
        ticket_id, ref = ticket["id"], ticket_ref(ticket)
        list_args = support_list_args(request.args)  # back to the same tab and page
        back_url = url_for("support", **list_args)
        if request.method == "POST":
            action = request.form.get("action")
            if action == "reply":
                body = clean_ticket_body(request.form.get("body", ""))
                wait = (None,)
                if body and duplicate_message(db.get_db(), ticket_id, current_user.id, False, body):
                    # Sent again (a retry): the first one did everything. Answered before the
                    # rate limit, which would refuse the copy (and count it).
                    flash("Your message was sent.", "success")
                    return redirect(ticket_url("support_ticket", ticket, **list_args))
                if not body:
                    flash("Please write a message.", "error")
                elif len(body) > TICKET_BODY_MAX:
                    flash(f"A message can be at most {TICKET_BODY_MAX} characters.", "error")
                elif (wait := take_attempt("ticket_msg", ticket_limit_key()))[0]:
                    flash(too_many_message(wait[0], wait[1], "messages"), "error")
                else:
                    try:
                        with db.transaction() as conn:
                            duplicate = duplicate_message(conn, ticket_id, current_user.id, False, body)
                            if not duplicate:
                                message_id = conn.execute(
                                    "INSERT INTO ticket_messages (ticket_id, author_id, body) "
                                    "VALUES (?, ?, ?)", (ticket_id, current_user.id, body)).lastrowid
                                # Writing on a closed ticket opens it again, unless the account is
                                # already at its limit of open tickets (the message is kept).
                                open_now = conn.execute("SELECT COUNT(*) FROM tickets WHERE "
                                                        "user_id = ? AND status = 'open'",
                                                        (current_user.id,)).fetchone()[0]
                                reopened = conn.execute(
                                    "UPDATE tickets SET status = 'open', closed_at = NULL, "
                                    "closed_by = '' WHERE id = ? AND status = 'closed' AND ? < ?",
                                    (ticket_id, open_now, OPEN_TICKETS_MAX)).rowcount
                                still_closed = conn.execute(
                                    "SELECT status FROM tickets WHERE id = ?",
                                    (ticket_id,)).fetchone()[0] == "closed"
                                conn.execute("UPDATE tickets SET updated_at = CURRENT_TIMESTAMP, "
                                             "user_seen_id = MAX(user_seen_id, ?) WHERE id = ?",
                                             (message_id, ticket_id))
                    except db.IntegrityError:  # the account was deleted while this was sent
                        return account_gone()
                    if duplicate:  # sent twice: the first one already did everything
                        flash("Your message was sent.", "success")
                        return redirect(ticket_url("support_ticket", ticket, **list_args))
                    audit("ticket_reopened" if reopened else "ticket_message", current_user.id,
                          current_user.email, f"#{ref}")
                    notify_admins(ticket, "reopened" if reopened else "reply",
                                  current_user.email)
                    flash("Your message was sent." + (
                        " The ticket is open again." if reopened else
                        f" The ticket stays closed: you already have {OPEN_TICKETS_MAX} open "
                        "tickets. Close the solved ones to open it again." if still_closed
                        else ""), "success")
                    return redirect(ticket_url("support_ticket", ticket, **list_args))
                return render_template("support_ticket.html", ticket=ticket, back_url=back_url,
                                       messages=ticket_messages(ticket_id), admin_view=False,
                                       kinds=TICKET_KINDS, body_max=TICKET_BODY_MAX,
                                       draft=request.form.get("body", ""),
                                       at_cap=open_ticket_cap_reached(ticket)), \
                    429 if wait[0] else 400
            if action == "close":
                closed = db.execute_rowcount(
                    "UPDATE tickets SET status = 'closed', closed_at = CURRENT_TIMESTAMP, "
                    "closed_by = 'user', updated_at = CURRENT_TIMESTAMP WHERE id = ? AND "
                    "status = 'open'", (ticket_id,))
                if closed:
                    audit("ticket_closed", current_user.id, current_user.email, f"#{ref}")
                    flash("The ticket is closed. Write on it any time to open it again.",
                          "success")
                else:
                    flash("This ticket was already closed.", "info")
            return redirect(ticket_url("support_ticket", ticket, **list_args))
        messages = ticket_messages(ticket_id)
        if messages and messages[-1]["id"] > ticket["user_seen_id"]:
            # Housekeeping: skipped when the database is busy (the dot stays until next time),
            # so reading a ticket never fails behind another request's write.
            db.try_execute("UPDATE tickets SET user_seen_id = MAX(user_seen_id, ?) WHERE id = ?",
                           (messages[-1]["id"], ticket_id))
        return render_template("support_ticket.html", ticket=ticket, back_url=back_url, messages=messages,
                               admin_view=False, kinds=TICKET_KINDS, body_max=TICKET_BODY_MAX,
                               draft="", at_cap=open_ticket_cap_reached(ticket))

    def admin_support_args(**values):
        # "all" is the default of the filters only: a search for the word "all" is kept.
        return {k: v for k, v in values.items() if v not in (None, "")
                and not (k == "page" and v in (1, "1"))
                and not (k in ("status", "kind") and v == "all")}

    def admin_support_url(**values):
        return url_for("admin_support", **admin_support_args(**values))

    @app.route("/admin/support")
    @login_required
    def admin_support():
        require_admin()
        status = request.args.get("status", "all")
        status = status if status in ("open", "closed") else "all"
        kind = request.args.get("kind", "all")
        kind = kind if kind in TICKET_KINDS else "all"
        q = request.args.get("q", "").strip()[:254]
        sort = request.args.get("sort", "updated")
        sort = sort if sort in TICKET_SORTS else "updated"
        direction = "asc" if request.args.get("dir") == "asc" else "desc"
        where, params = ["1 = 1"], []
        if status != "all":
            where.append("t.status = ?")
            params.append(status)
        if kind != "all":
            where.append("t.kind = ?")
            params.append(kind)
        if q:
            number = re.fullmatch(r"#?([0-9]{4})-([0-9]+)", q)
            if number:
                # A ticket number, 2026-12 or #2026-12. Beyond SQLite's range matches nothing.
                where.append("t.ref_year = ? AND t.ref_seq = ?")
                seq = int(number[2])
                params += [int(number[1]), seq if seq < 2 ** 63 else -1]
            elif valid_email(q.lower()):
                # A whole address is one account: ann@x.com must not also list joann@x.com
                # (the Support tickets link of the admin account page searches this way).
                where.append("u.email = ?")
                params.append(q.lower())
            else:
                # casefold (registered in db.get_db) folds every script, not only A to Z,
                # and composes accents, so "élodie" finds "Élodie" however it was typed.
                like = db.search_like(q)
                where.append("(casefold(u.email) LIKE ? ESCAPE '\\' OR casefold(u.first_name "
                             "|| ' ' || u.last_name) LIKE ? ESCAPE '\\')")
                params += [like, like]
        order = ", ".join(f"{part} {direction.upper()}" if not part.endswith("IS NULL")
                          else part for part in TICKET_SORTS[sort].split(", "))
        tickets = db.query(
            "SELECT t.*, u.email, u.first_name, u.last_name, "
            "(SELECT COUNT(*) FROM ticket_messages m WHERE m.ticket_id = t.id) AS messages, "
            "(SELECT COUNT(*) FROM ticket_messages m WHERE m.ticket_id = t.id "
            "AND m.from_admin = 0 AND m.id > t.admin_seen_id) AS unread "
            "FROM tickets t JOIN users u ON u.id = t.user_id WHERE " + " AND ".join(where)
            + f" ORDER BY {order}, t.id {direction.upper()}", params)
        tickets = [dict(t, full_name=full_name(t)) for t in tickets]
        state = {"status": status, "kind": kind, "q": q, "sort": sort, "dir": direction}
        pager = paginate(tickets, request.args.get("page"), TICKETS_PER_PAGE,
                         lambda n, _size: admin_support_url(**state, page=n))
        counts = db.query("SELECT COUNT(*) AS total, COALESCE(SUM(status = 'open'), 0) AS open "
                          "FROM tickets", one=True)
        # Filters, search, sort and page go to each ticket, so its Back returns here.
        list_args = admin_support_args(**state, page=pager["page"])
        return render_template("admin_support.html", pager=pager, state=state, counts=counts,
                               kinds=TICKET_KINDS, sorts=list(TICKET_SORTS),
                               support_url=admin_support_url, list_args=list_args)

    @app.route("/admin/support/<int:ticket_id>", methods=["GET", "POST"])
    @login_required
    def admin_ticket_by_id(ticket_id):
        """Links from before 1.3.1 (admin emails) name the ticket by its id."""
        require_admin()
        ticket = db.query("SELECT ref_year, ref_seq FROM tickets WHERE id = ?", (ticket_id,),
                          one=True)
        if ticket is None:
            abort(404)
        return redirect(ticket_url("admin_ticket", ticket), code=307)

    @app.route("/admin/support/<int:year>-<int:seq>", methods=["GET", "POST"])
    @login_required
    def admin_ticket(year, seq):
        require_admin()
        ticket = db.query("SELECT t.*, u.email, u.first_name, u.last_name FROM tickets t "
                          "JOIN users u ON u.id = t.user_id WHERE t.ref_year = ? AND t.ref_seq = ?",
                          (year, seq), one=True)
        # The list's filters, search, sort and page, for Back and after each action. Only
        # carried in links: /admin/support checks them again.
        list_args = admin_support_args(**{k: request.args.get(k, "")[:254] for k in
                                          ("status", "kind", "q", "sort", "dir", "page")})

        def ticket_gone():
            # Deleted with its account (by the user, an admin or the fake account cleanup)
            # while this page was open: say so instead of a bare "Page not found" or an error.
            flash(f"Ticket #{year}-{seq} no longer exists (its account was deleted), so nothing "
                  "was sent or changed.", "error")
            return redirect(admin_support_url(**list_args))
        if ticket is None:
            if request.method == "POST":
                return ticket_gone()
            abort(404)
        ticket_id, ref = ticket["id"], ticket_ref(ticket)
        back = ticket_url("admin_ticket", ticket, **list_args)
        back_url = admin_support_url(**list_args)
        if request.method == "POST":
            action = request.form.get("action")
            if action in ("reply", "reopen_reply"):
                body = clean_ticket_body(request.form.get("body", ""))
                reopen = action == "reopen_reply"
                if ticket["status"] != "open" and not reopen:
                    flash("This ticket was closed meanwhile. Your answer is below: reopen the "
                          "ticket and send it, or leave it closed.", "error")
                elif not body:
                    flash("Please write a message.", "error")
                elif len(body) > TICKET_BODY_MAX:
                    flash(f"A message can be at most {TICKET_BODY_MAX} characters.", "error")
                else:
                    with db.transaction() as conn:
                        if reopen:
                            reopened = conn.execute(
                                "UPDATE tickets SET status = 'open', closed_at = NULL, "
                                "closed_by = '' WHERE id = ? AND status = 'closed'",
                                (ticket_id,)).rowcount
                        # Checked again under the write lock: another admin (or the user)
                        # may have closed the ticket since the page was read.
                        current = conn.execute("SELECT status FROM tickets WHERE id = ?",
                                               (ticket_id,)).fetchone()
                        if current is None:
                            return ticket_gone()
                        still_open = current[0] == "open"
                        duplicate = still_open and duplicate_message(
                            conn, ticket_id, current_user.id, True, body)
                        if still_open and not duplicate:
                            message_id = conn.execute(
                                "INSERT INTO ticket_messages (ticket_id, author_id, from_admin, "
                                "body) VALUES (?, ?, 1, ?)",
                                (ticket_id, current_user.id, body)).lastrowid
                            conn.execute("UPDATE tickets SET updated_at = CURRENT_TIMESTAMP, "
                                         "admin_seen_id = MAX(admin_seen_id, ?) WHERE id = ?",
                                         (message_id, ticket_id))
                    if duplicate:  # sent twice: the first one already did everything
                        flash("Your answer was sent. The user gets an email.", "success")
                        return redirect(back)
                    if still_open:
                        if reopen and reopened:
                            audit("ticket_reopened", ticket["user_id"], ticket["email"],
                                  f"#{ref}", current_user.email)
                        audit("ticket_reply", ticket["user_id"], ticket["email"],
                              f"#{ref}", current_user.email)
                        notify_user(ticket, "reply")
                        flash("Your answer was sent. The user gets an email.", "success")
                        return redirect(back)
                    flash("This ticket was closed meanwhile. Your answer is below: reopen the "
                          "ticket and send it, or leave it closed.", "error")
                    ticket = db.query("SELECT t.*, u.email, u.first_name, u.last_name FROM "
                                      "tickets t JOIN users u ON u.id = t.user_id WHERE t.id = ?",
                                      (ticket_id,), one=True)
                    if ticket is None:  # its account was deleted a moment ago
                        return ticket_gone()
                return render_template("support_ticket.html", ticket=ticket, back_url=back_url,
                                       messages=ticket_messages(ticket_id), admin_view=True,
                                       kinds=TICKET_KINDS, body_max=TICKET_BODY_MAX,
                                       draft=request.form.get("body", ""),
                                       owner_name=full_name(ticket)), 400
            if action == "close":
                # Only over the conversation the page showed (seen: its last message): a user
                # message written meanwhile ("still broken") must be read before closing.
                seen = form_id("seen")
                if db.execute_rowcount(
                        "UPDATE tickets SET status = 'closed', closed_at = CURRENT_TIMESTAMP, "
                        "closed_by = 'admin', updated_at = CURRENT_TIMESTAMP WHERE id = ? AND "
                        "status = 'open' AND (? IS NULL OR NOT EXISTS (SELECT 1 FROM "
                        "ticket_messages WHERE ticket_id = ? AND from_admin = 0 AND id > ?))",
                        (ticket_id, seen, ticket_id, seen)):
                    audit("ticket_closed", ticket["user_id"], ticket["email"], f"#{ref}",
                          current_user.email)
                    notify_user(ticket, "closed")
                    flash("The ticket is closed. The user gets an email.", "success")
                elif not (now := db.query("SELECT status FROM tickets WHERE id = ?", (ticket_id,),
                                          one=True)):
                    return ticket_gone()
                elif now["status"] == "open":
                    flash("The user wrote a new message meanwhile, so the ticket was not closed. "
                          "Read it below, then close the ticket if it is solved.", "error")
                else:
                    flash("This ticket was already closed.", "info")
            elif action == "reopen":
                if db.execute_rowcount(
                        "UPDATE tickets SET status = 'open', closed_at = NULL, closed_by = '', "
                        "updated_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'closed'",
                        (ticket_id,)):
                    audit("ticket_reopened", ticket["user_id"], ticket["email"],
                          f"#{ref}", current_user.email)
                    flash("The ticket is open again.", "success")
                elif not db.query("SELECT 1 FROM tickets WHERE id = ?", (ticket_id,), one=True):
                    return ticket_gone()
                else:
                    flash("This ticket is already open.", "info")
            return redirect(back)
        messages = ticket_messages(ticket_id)
        if messages and messages[-1]["id"] > ticket["admin_seen_id"]:
            db.try_execute("UPDATE tickets SET admin_seen_id = MAX(admin_seen_id, ?) WHERE id = ?",
                           (messages[-1]["id"], ticket_id))
        return render_template("support_ticket.html", ticket=ticket, back_url=back_url, messages=messages,
                               admin_view=True, kinds=TICKET_KINDS, body_max=TICKET_BODY_MAX,
                               draft="", owner_name=full_name(ticket))

    # --- the public calendar link (no sign in) ---

    @app.route("/c/<token>")
    @app.route("/c/<token>/<int:year>")
    def public_calendar(token, year=None):
        """The calendar of an account whose owner turned the public link on: the years as
        tabs, each with its legend and months, and nothing else of the account. Every way it
        can fail (no such link, turned off, owner disabled or unconfirmed, no such year) is
        the same 404."""
        if not PUBLIC_TOKEN_RE.fullmatch(token):
            abort(404)
        owner = db.query("SELECT u.id FROM public_calendars p JOIN users u ON u.id = p.user_id "
                         "WHERE p.token = ? AND u.verified_at IS NOT NULL AND u.disabled = 0",
                         (token,), one=True)
        if owner is None:
            abort(404)
        years = [r["year"] for r in db.query("SELECT year FROM years WHERE user_id = ? "
                                             "ORDER BY year", (owner["id"],))]
        cal = None
        if year is None and years:
            today = user_today().year
            year = today if today in years else years[-1]
        if year is not None:
            year_row = db.query("SELECT * FROM years WHERE user_id = ? AND year = ?",
                                (owner["id"], year), one=True)
            if year_row is None:
                abort(404)
            movements = db.query("SELECT * FROM movements WHERE year_id = ? "
                                 "ORDER BY start_date, end_date DESC, id", (year_row["id"],))
            cal = year_calendar(year_row, movements, compute_stats(year_row, movements),
                                country_colors(owner["id"]), public=True)
        resp = Response(render_template("public_calendar.html", token=token, year=year,
                                             years=years, cal=cal,
                                             # link previews need an absolute image address
                                             image_base=(app.config["APP_BASE_URL"]
                                                         or request.host_url).rstrip("/")))
        # Never kept by a cache (a link turned off must stop showing), never sent on as a
        # Referer (the address is the secret), never indexed.
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    # --- delegates: the accounts shared with me (read only) ---

    def share_entry(row):
        # A waiting invitation names the owner by email only, as its email does: the name is
        # free text a stranger could fill with anything; once accepted, the full label.
        return {"id": row["id"], "invited_at": row["invited_at"],
                "accepted_at": row["accepted_at"],
                "label": owner_label(row) if row["delegate_id"] else row["owner_email"]}

    @app.route("/shared")
    @login_required
    def shared():
        """Shared with you: invitations waiting for this account's address (Accept, Decline)
        and the accounts it may view (Open, Stop viewing)."""
        pending, views = shared_with(current_user)
        return render_template("shared.html", pending=[share_entry(r) for r in pending],
                               views=[share_entry(r) for r in views])

    def pending_invitation(conn, share_id):
        """An invitation still waiting for the signed in account's address, read under the
        write lock, with its owner."""
        return conn.execute(
            "SELECT d.id, d.owner_id, d.invited_at, d.accepted_at, o.email AS owner_email, "
            "o.first_name, o.last_name FROM delegates d JOIN users o ON o.id = d.owner_id "
            f"WHERE d.id = ? AND d.delegate_id IS NULL AND d.email = ? AND d.owner_id != ? "
            f"AND {SHARE_OWNER_OK}", (share_id, current_user.email, current_user.id)).fetchone()

    @app.route("/shared/<int:share_id>/accept", methods=["POST"])
    @login_required
    def shared_accept(share_id):
        already = None
        with db.transaction() as conn:
            row = pending_invitation(conn, share_id)
            if row:
                # One row per account and owner: an account invited under two addresses (it
                # changed its email since) keeps the access it has, so Remove ends it for good.
                already = conn.execute("SELECT id FROM delegates WHERE owner_id = ? AND "
                                       "delegate_id = ?", (row["owner_id"], current_user.id)
                                       ).fetchone()
                if already:
                    conn.execute("DELETE FROM delegates WHERE id = ?", (row["id"],))
                else:
                    conn.execute("UPDATE delegates SET delegate_id = ?, accepted_at = "
                                 "CURRENT_TIMESTAMP WHERE id = ? AND delegate_id IS NULL",
                                 (current_user.id, row["id"]))
        if not row:  # removed by the owner, or accepted in another tab, meanwhile
            flash("This invitation is no longer waiting: it was accepted already, or "
                  "withdrawn.", "info")
            return redirect(url_for("shared"))
        if already:
            flash(f"You can already view the account of {row['owner_email']}.", "info")
            return redirect(url_for("shared_home", share_id=already[0]))
        audit("delegate_accepted", row["owner_id"], row["owner_email"], current_user.email,
              actor=current_user.email)
        audit("delegate_accepted", current_user.id, current_user.email, row["owner_email"])
        security_alert(row["owner_email"],
                       f"{current_user.email} accepted your invitation and can now view your "
                       "Nomad Life account: your years, movements, notes and receipts. They "
                       "cannot change anything.",
                       link=email_link("settings", _anchor="delegates"),
                       advice=("If you invited them, there is nothing to do. To stop sharing, "
                               "remove them under Delegates on the Settings page. If you did "
                               "not invite them, remove them and change your password."),
                       button="See your delegates", ip="")
        flash(f"You can now view the account of {row['owner_email']}.", "success")
        return redirect(url_for("shared_home", share_id=row["id"]))

    @app.route("/shared/<int:share_id>/decline", methods=["POST"])
    @login_required
    def shared_decline(share_id):
        with db.transaction() as conn:
            row = pending_invitation(conn, share_id)
            if row:
                conn.execute("DELETE FROM delegates WHERE id = ? AND delegate_id IS NULL",
                             (row["id"],))
        if not row:
            flash("This invitation is no longer waiting.", "info")
        else:
            audit("delegate_declined", row["owner_id"], row["owner_email"], current_user.email,
                  actor=current_user.email)
            flash(f"You declined the invitation of {row['owner_email']}.", "success")
        return redirect(url_for("shared"))

    @app.route("/shared/<int:share_id>/leave", methods=["POST"])
    @login_required
    def shared_leave(share_id):
        if not delete_confirmed():
            return redirect(url_for("shared"))
        with db.transaction() as conn:
            row = conn.execute(
                "SELECT d.id, d.owner_id, o.email AS owner_email, o.first_name, o.last_name "
                "FROM delegates d JOIN users o ON o.id = d.owner_id "
                "WHERE d.id = ? AND d.delegate_id = ?", (share_id, current_user.id)).fetchone()
            if row:
                conn.execute("DELETE FROM delegates WHERE id = ?", (row["id"],))
        if not row:
            flash("You no longer view this account.", "info")
        else:
            audit("delegate_left", row["owner_id"], row["owner_email"], current_user.email,
                  actor=current_user.email)
            audit("delegate_left", current_user.id, current_user.email, row["owner_email"])
            flash(f"You no longer view the account of {owner_label(row)}.", "success")
        return redirect(url_for("shared"))

    @app.route("/shared/<int:share_id>")
    @login_required
    def shared_home(share_id):
        """An account shared with me: its year of today, else its latest, like /app."""
        share = get_share_or_404(share_id)
        years = db.query("SELECT year FROM years WHERE user_id = ? ORDER BY year DESC",
                         (share["owner_id"],))
        if not years:
            flash(f"{share['label']} has no years yet.", "info")
            return redirect(url_for("shared"))
        wanted = date.today().year
        pick = wanted if any(r["year"] == wanted for r in years) else years[0]["year"]
        return redirect(url_for("shared_dashboard", share_id=share_id, year=pick))

    @app.route("/shared/<int:share_id>/year/<int:year>")
    @login_required
    def shared_dashboard(share_id, year):
        share = get_share_or_404(share_id)
        return render_year(get_year_or_404(year, share["owner_id"]), share=share)

    @app.route("/shared/<int:share_id>/movements/<int:movement_id>")
    @login_required
    def shared_movement(share_id, movement_id):
        share = get_share_or_404(share_id)
        m = get_movement_or_404(movement_id, share["owner_id"])
        year_row = get_year_or_404(m["year"], share["owner_id"])
        return render_template("shared_place.html", y=year_row, m=m,
                               docs=documents_for(year_row["id"], m["id"]),
                               back_url=back_to_movement(year_row, m["id"]))

    @app.route("/shared/<int:share_id>/year/<int:year>/base")
    @login_required
    def shared_base(share_id, year):
        share = get_share_or_404(share_id)
        year_row = get_year_or_404(year, share["owner_id"])
        return render_template("shared_place.html", y=year_row, m=None,
                               docs=documents_for(year_row["id"]),
                               back_url=dashboard_url(year, anchor=False))

    @app.route("/shared/<int:share_id>/documents/<int:doc_id>")
    @login_required
    def shared_document(share_id, doc_id):
        share = get_share_or_404(share_id)
        return send_document(get_document_or_404(doc_id, share["owner_id"]))

    @app.route("/shared/<int:share_id>/year/<int:year>/package")
    @login_required
    def shared_package(share_id, year):
        share = get_share_or_404(share_id)
        year_row = get_year_or_404(year, share["owner_id"])
        if not plan_named(share["plan"])["package"]:
            flash("The accountant package is not part of this account's plan.", "error")
            return redirect(year_url(year))
        return send_package(year_row)

    # --- documents ---

    def document_gone(message):
        """A receipt form left open after the receipt (or its stay or year) was deleted in
        another tab: say so instead of a bare "Page not found". Another user's receipt gets the
        same answer, so nothing tells the two apart. The page it came from may be gone too."""
        flash(message, "info" if "already deleted" in message else "error")
        return redirect(url_for("index"))

    @app.route("/year/<int:year>/package")
    @login_required
    def year_package(year):
        """Annual accountant package: one ZIP streamed to the browser, built on demand and
        never stored, so it does not count against the storage quota."""
        year_row = get_year_or_404(year)
        if not can_download_package(current_user):
            flash("The accountant package is available from the Pro plan. See Upgrade on "
                  "your plan page.", "error")
            return redirect(url_for("dashboard", year=year))
        return send_package(year_row)

    def send_package(year_row):
        """The package of a year whose access was checked (the owner, or a delegate of an
        owner whose plan has it): everything comes from the year's account."""
        year = year_row["year"]
        wait, scope, _ids = take_attempt("package", current_user.email)
        if wait:  # each package reads and packs every receipt of the year
            flash(too_many_message(wait, scope, "package downloads"), "error")
            return redirect(year_url(year))
        data = build_package_data(year_row, include_notes=request.args.get("notes") == "1")
        entries = package.prepare(data)
        resp = Response(package.stream(data, entries), mimetype="application/zip")
        resp.headers["Content-Disposition"] = f'attachment; filename="{package.zip_name(year)}"'
        resp.headers["Cache-Control"] = "private, no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        token = request.args.get("dl", "")
        if re.fullmatch(r"[A-Za-z0-9]{8,40}", token):
            # Lets the page know the download started, so the button can leave its busy state.
            resp.set_cookie("nl_download", token, max_age=120, samesite="Lax", path="/")
        return resp

    @app.route("/documents/<int:doc_id>")
    @login_required
    def document(doc_id):
        return send_document(get_document_or_404(doc_id))

    def send_document(doc):
        """A receipt as a ZIP, from its account's folder (the owner's, also for a delegate)."""
        folder = os.path.join(app.config["UPLOAD_DIR"], str(doc["user_id"]))
        download_name = f"{stem(zip_member_name(doc['original_name'], doc_format(doc)))}.zip"
        if doc["stored_name"].endswith(".zip"):
            resp = send_from_directory(folder, doc["stored_name"], mimetype="application/zip",
                                       as_attachment=True, download_name=download_name)
        else:
            # Stored before 1.2.12 and not converted yet (flask zip-receipts): zip it now, so
            # every download is a ZIP.
            path = os.path.join(folder, doc["stored_name"])
            if not os.path.isfile(path):
                abort(404)
            buf = io.BytesIO()
            # Dated now, like write_receipt_zip: a file restored with a time before 1980 has
            # no ZIP date and zf.write() would fail.
            info = zipfile.ZipInfo(zip_member_name(doc["original_name"], doc_format(doc)),
                                   date_time=time.localtime()[:6])
            info.compress_type = zipfile.ZIP_DEFLATED
            with open(path, "rb") as fh, zipfile.ZipFile(buf, "w") as zf:
                zf.writestr(info, fh.read())
            buf.seek(0)
            resp = send_file(buf, mimetype="application/zip", as_attachment=True,
                             download_name=download_name)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        # Personal documents must never sit in a shared or browser cache.
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @app.route("/documents/<int:doc_id>/delete", methods=["POST"])
    @login_required
    def document_delete(doc_id):
        if not db.query("SELECT 1 FROM documents WHERE id = ? AND user_id = ?",
                        (doc_id, current_user.id), one=True):
            return document_gone("This document was already deleted.")
        if delete_confirmed():
            # List and delete together, like the year delete: the file to remove is the one the
            # row points to at the moment it goes (zip-receipts may have replaced it meanwhile).
            with db.transaction() as conn:
                docs = conn.execute("SELECT * FROM documents WHERE id = ? AND user_id = ?",
                                    (doc_id, current_user.id)).fetchall()
                conn.execute("DELETE FROM documents WHERE id = ? AND user_id = ?",
                             (doc_id, current_user.id))
            remove_files(docs)
            flash("Document deleted.", "info")
        return redirect(request.referrer or url_for("index"))

    @app.route("/documents/<int:doc_id>/edit", methods=["POST"])
    @login_required
    def document_edit(doc_id):
        doc = db.query("SELECT * FROM documents WHERE id = ? AND user_id = ?",
                       (doc_id, current_user.id), one=True)
        if doc is None:
            return document_gone("This document no longer exists, so the changes were not "
                                 "saved.")
        # A typed name is not a path: keep "Rent 03/2026" instead of dropping "Rent 03/".
        # Trailing dots and spaces would leave "Hotel..pdf" (Windows drops them anyway).
        typed = request.form.get("name", "").replace("/", "-").replace("\\", "-")
        typed = typed.strip().rstrip(". ")
        # A name of invisible characters only (zero width spaces, blank letters) would show
        # as an empty name, or as the extension alone.
        name = display_name(typed) if visible(stem(typed)) else ""
        kind = request.form.get("kind", "")
        ext = doc_format(doc)
        if not name:
            flash("Please enter a name for the document.", "error")
        elif kind not in DOCUMENT_KINDS:
            flash("Please choose a document type.", "error")
        else:
            if {file_ext(name), ext} == {"jpg", "jpeg"}:
                name = f"{stem(name)}.{ext}"  # the same type: no "photo.jpg.jpeg"
            elif file_ext(name) != ext:
                name = f"{name}.{ext}"  # keep the real extension so downloads still open
            # The limit holds for the whole name, extension included, so saving the form again
            # unchanged never cuts it.
            name = display_name(name)
            # The file inside the ZIP carries the name too. It is rewritten into a temporary file
            # outside the database write lock (a big receipt takes seconds and would stall every
            # other request), then moved into place under the lock only if nobody changed the
            # receipt meanwhile; two renames at once (a double click, two tabs) simply retry.
            folder = os.path.join(app.config["UPLOAD_DIR"], str(current_user.id))
            quota = user_quota(current_user.id)
            changed = 0
            for _attempt in range(3):
                current = db.query("SELECT * FROM documents WHERE id = ? AND user_id = ?",
                                   (doc_id, current_user.id), one=True)
                if current is None:
                    break
                path = os.path.join(folder, current["stored_name"])
                size, tmp = current["size"], None
                if name != current["original_name"] and path.endswith(".zip"):
                    tmp = f"{path}.{uuid.uuid4().hex}.tmp"
                    try:
                        _member, data = read_receipt(path)
                        size = write_receipt_zip(tmp, zip_member_name(name, ext), data)
                    except package.RECEIPT_ERRORS as exc:
                        app.logger.error("Could not rename the file in %s: %s", path, exc)
                        size = current["size"]
                        if os.path.exists(tmp):
                            os.remove(tmp)
                        tmp = None
                try:
                    with db.transaction() as conn:
                        if tmp and size > current["size"]:
                            # A longer name makes the ZIP grow a little: never past the quota.
                            # Then only the row changes (downloads are named from it) and the
                            # file keeps its old name inside.
                            used = conn.execute("SELECT COALESCE(SUM(size), 0) FROM documents "
                                                "WHERE user_id = ?", (current_user.id,)).fetchone()[0]
                            if used - current["size"] + size > quota:
                                os.remove(tmp)
                                tmp, size = None, current["size"]
                        changed = conn.execute(
                            "UPDATE documents SET original_name = ?, kind = ?, size = ? "
                            "WHERE id = ? AND original_name = ? AND size = ?",
                            (name, kind, size, doc_id, current["original_name"],
                             current["size"])).rowcount
                        if changed and tmp:
                            os.replace(tmp, path)
                            tmp = None
                finally:
                    if tmp and os.path.exists(tmp):
                        os.remove(tmp)
                if changed:
                    break
            if current is None:  # deleted in another tab while the file was rewritten
                return document_gone("This document no longer exists, so the changes were not "
                                     "saved.")
            flash("Document updated." if changed else "The document was changed elsewhere "
                  "at the same time. Please try again.", "success" if changed else "error")
        return redirect(request.referrer or url_for("index"))


app = create_app()
mailer.log.info("Started. %s Log file: %s", mailer.describe_settings(app.config),
                app.config["LOG_FILE"] or "(off)")

if __name__ == "__main__":
    os.umask(0o077)  # the database and receipts are private to the account running the app
    app.run(host="127.0.0.1", port=app.config["APP_PORT"],
            debug=os.getenv("FLASK_DEBUG") == "1")
