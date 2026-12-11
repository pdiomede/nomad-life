# Changelog

What changed in each version, in short. Upgrade steps are in `setup_vps.md`, section 14. Entries up to 2.1.8 were shortened on 2026-11-30; their full text is in git: `git show 8459a26:CHANGELOG.md`.

## [2.1.9] - 2026-12-11

### Added

- The app can run under its own server account while backups run under another: new receipts, folders and the database stay readable to the backup account through a read only ACL, never to a group, and the session key stays private (setup_vps.md, "A dedicated service account").
- `scripts/backup.py --check` says whether the backup account can read the database and every receipt, and cannot read the session key.

### Changed

- Every backup checks the database copy before archiving it; a damaged copy writes no archive and removes no older one.

### Fixed

- Backups made by another account than the app's: no longer broken after each restart, for new receipts or after a rename, and they now work while the app is stopped. An unreadable receipt or session key gives a clear error instead of a crash.
- Backups by another account than the app's: the database copy is made by the app's own account with the database's locks (a small unit the backup account may start, setup_vps.md), so it always holds every saved change, also between requests; a damaged database gives a clear message instead of a crash. The restore guide sets the backup account's access again for receipts restored on a new server.

## [2.1.8] - 2026-11-30

### Added

- **National Country:** the country where you were born and may be expected to pay taxes, set once for your account, with its own card, day counter and 183 day line on the dashboard, and a **Days Goal** (a maximum) per year.
- It is also in Days per Country, the accountant package (PDF, `ReadMe.md`, and a new last column `is_national` in `country-totals.csv`) and the delegates' view, never on the public calendar link.

### Changed

- **One calendar on the dashboard:** the Nomad Life one in MANUAL, your Google calendar in AUTO, only with the stays that count. The two tabs are gone.
- Larger fonts on the National Country and Base pages; the Base card is titled **Base (for Nomad Life)**.

### Removed

- The Year elapsed card.

### Fixed

National Country:

- A page left open could undo what another year's page had saved, and remove every year's goal.
- Over 183 days with a higher goal, a red bar said days were left; without a goal, only the color said it.
- The country's spelling, right to left names, the goal's triangle, the numbers' line in old browsers, and what Settings and the invitation email tell about delegates.

Calendar integration:

- A movement deleted while Google was being read could come back.
- Connecting again, or choosing another calendar, during a failed read put AUTO years back to MANUAL.
- A permission taken back at Google was never asked again, and connecting without it said all was well: Settings now offers **Allow events**.
- A calendar deleted at Google still showed as Connected, with a working AUTO switch: it is **Not available**, with **Check again**.
- When a calendar is lost, every AUTO year put back to MANUAL is named.
- A rate limit while deleting an event dropped the permission to delete.
- The AUTO switch's hint, a "did not answer" message that stayed, and long event titles widening phones.
- Colors chosen for events that no calendar shows any more no longer count toward the limit.
- Settings, the docs and the privacy policy now say what is kept of your events and when one can be deleted.

Server guide:

- The version check after an upgrade only found 1.x versions.

## [2.1.7] - 2026-11-09

### Fixed

- **Turning the public calendar link on was slow:** the request waited for the security alert email to be delivered.

## [2.1.6] - 2026-11-09

### Changed

- **The delegate banners' links are buttons, each with an icon and a tooltip:** Shared with you, Switch back and Start your own year while viewing a shared account; View shared calendar(s) and Review invitation(s) on your own dashboard.
- **Settings titles are bold and larger**, and so are the Public calendar link, Passkeys and Authenticator app titles.
- **The public calendar page:** the Nomad Life logo links to the home page, and the "Day-by-day calendar" line above the title is gone.

### Added

- **A link preview for the public calendar link.**

### Fixed

- The copy icon's tooltip, hidden only by being transparent, widened 320 px phones by 21 px (a sideways scroll on the dashboard).
- Two places typed as free text both showed as "Other place" in the public legend, with two colors and no way to tell them apart.
- Undoing an email change turned the link off without a line in the security activity.
- Without `APP_BASE_URL` (a local server), the preview image's address was relative, which link previews cannot load: it is always absolute now.

## [2.1.5] - 2026-11-09

### Added

- **Public calendar link.** Settings > Calendar has a **Generate public calendar URL** switch, off by default.
- **Copy the link from the calendar.**
- The public link is turned off by a password reset or change, "Sign out everywhere else" and undoing an email change.

### Fixed

- After the switch, the page jumped to the Calendar card, below the message saying what happened.
- A copy button whose clipboard access the browser refused said "Copy failed" without trying the older way of copying, which works there.
- The new messages after a password change or reset came before the main one ("Your password has been changed").
- "Link copied" was not read out by screen readers on the icon button: it is now said in a live region.
- The space kept for the calendar's icons in its head was a few pixels wider than the icons.

### Security

- **A session ended meanwhile could make the link again.**
- **Turning it on was silent.** It needs no password, so a session someone else held could have opened a lasting view unnoticed.
- **A removed delegate may keep the link**: removing one while the link is on now says so, with how to end it.
- **robots.txt no longer lists `/c/`.**
- **A country typed as free text is shown as "Other place"** on the public page: that field accepts anything, such as a city or a person's name.

## [2.1.4] - 2026-11-09

### Added

- **A delegate sees what is shared with them.**
- **View shared calendar on the delegate's own dashboard.**

### Changed

- While viewing a shared account, the banner's **Back to my account** is now **Switch back**.

## [2.1.3] - 2026-11-09

### Security

- **A session cookie needs the id of a live session.**
- **The backup no longer includes the secret key.** Keep the key in a password manager; restoring without it only signs everyone in again and ends links emailed earlier.
- **Undoing an email change alerts the address the account used until then.**
- **The Google sync review is bounded.**
- **Receipts are capped:** 1,000 a year and 5,000 an account.
- **Confirming a new email address needs the account's owner.**
- **hCaptcha answers are limited per network before hCaptcha is asked:** 30 in 15 minutes.
- **Signing up with someone's address no longer blocks their Forgot password.**
- **Securing the account ends a Google Calendar link made before.**
- **A form too large from another site can no longer sign a visitor out.**
- **Receipts that are mostly empty space are refused**.
- **Checkout and portal are limited** to 10 a quarter of an hour per account: each asks Stripe (whose quota everyone shares) and holds a worker.
- **The Stripe webhook never raises on a bad header.**
- **Logs keep addresses and links out.**
- **Per network limits count an IPv6 /64** instead of the single address.
- **The Google sync leaves out invitations you declined or never answered.**

### Fixed

- **Send again used up the invitation limit without sending anything.**
- **Inviting an address that is already a delegate (or past the limit of 5) used up the same limits.**
- **Send again said nothing when the invitation was removed in another tab at the same moment.**

## [2.1.2] - 2026-11-09

### Added

- **Send emails through any SMTP mailbox, not only Gmail.**
- **A log file for email.** Every email attempt is logged to `data/nomadlife.log`: the server and mailbox used, the stage that failed, the server's own answer and a plain hint at the likely cause.
- **`flask --app app test-email [address]`** checks the mail settings step by step and stops at the step that fails, saying why.

## [2.1.1] - 2026-11-08

### Added

- **A city of your own on AUTO movements.**
- **Delete a movement's event in Google Calendar too.**

### Changed

- Turning a year to AUTO no longer erases a city you typed when the matching event names only the country.
- Every tooltip in the app is now a styled CSS tooltip, like the gear and calendar ones, instead of the browser's plain one.
- Saving a synced movement writes only its notes, never the place and dates read when the page opened, so a sync meanwhile always wins.

### Fixed

- An event changed in Google Calendar after its year left AUTO could be deleted with a movement it no longer matched, taking another trip with it.
- After allowing the permission, the message said only to press Delete again: in MANUAL the box must be ticked again, and it now says so.
- Cancelling on Google's permission page showed "Google Calendar was not connected." on Settings.
- Google failing after its permission page (an error, or no token) also sent you to Settings with a connection message: same fix.
- The second confirmation in MANUAL did not warn that an event reaching into another year is deleted there too (AUTO did): it now does.
- An event already deleted in Google Calendar was reported as "deleted, and its event in Google Calendar": the message now says it was already gone.

## [2.1.0] - 2026-11-08

### Added

- **Delegates.** In Settings, under **Delegates**, invite up to 5 people, such as your accountant or your partner, to view your account.
- Each delegate shows the day they accepted and the last day they viewed your account.
- The documentation has a Delegates section, with a screenshot.

### Changed

- The dashboard's Calendar is open when the page opens, on the Nomad Life calendar.
- An account that only views other accounts lands on **Shared with you** after signing in.
- Undoing an email change from the old address also removes every delegate, in case whoever changed it invited themselves.
- The privacy policy, the landing page and the documentation say who else can see your data: the delegates you invite.

### Fixed

- An invitation sent at the very moment the owner took the account back survived the undo, giving whoever knew the old password a way to view the account.
- An account whose only link was a waiting invitation was sent to Shared with you at every sign in, and no page led to starting its own year.
- An account invited under two addresses could accept both: removing one of them said access had ended while the other kept it.
- An owner who changed their own email to an address they had invited kept an invitation nobody could accept.
- A waiting invitation showed the owner's name, which is free text, to a stranger before they accepted.
- Removing and inviting the same address again could send it an invitation every minute and a half.
- 7 smaller fixes.

## [2.0.1] - 2026-11-07

### Changed

- The calendar legends no longer show the Base tag.
- The Base card's **Manage Base country** link is a gear at the card's top right, with a tooltip.
- Turning the 183 marker on adds only the marker: "N days short of 183" is now a tooltip on the Days in Base country bar.
- The four top cards keep their numbers on one line, whatever is under them (a bar or a sentence).
- Two of the 15 colors are a shade darker so white day numbers read well on them: red #CF4545 (was #D94848) and brown #A36741 (was #A76A43).

### Fixed

- The Google icon of synced movements and the "Not in Google Calendar" tag had explanations nobody could reach.
- Right-to-left city names (Arabic, Hebrew) jumbled the dates next to them on the review page.
- Red and brown day numbers, and today's ring on several colors, were below the contrast for reading.
- The AUTO label's hidden tooltip made every phone page scroll sideways.
- The Manage Base country tooltip was squeezed to one letter.
- Stacked top cards touched each other, and the space under them shrank to 4 pixels.
- 16 smaller fixes.

## [2.0.0] - 2026-11-07

### Added

- **AUTO movements from Google Calendar.**
- Documentation: Movements from Google Calendar, with two new screenshots.

### Changed

- The calendar uses 15 colors, the same in both themes, 5 a row in the color menu; pink is the base's.
- The docs' demo calendar names its events after places, and the screenshots are made again.

### Fixed

- A calendar with more events than Nomad Life reads at once removed the movements of the events not read.
- Choosing another Google calendar or account replaced every synced movement without asking, losing their notes.
- Movements typed while Google Calendar was disconnected were doubled when AUTO resumed.
- A deleted calendar, or a permission taken back, was asked again at every view and left the year read-only.
- While Google was failing, every dashboard view waited on it again after 10 seconds.
- Every view of an AUTO year took the database's write lock and could fail behind another request.
- 9 smaller fixes.

## [1.12.19] - 2026-11-07

### Changed

- **Google Calendar drives the colors.**
- Both calendar legends (Nomad Life and Google Calendar) list the base country first, then the other countries by the most days.
- The calendar tooltips read "Sat 23 Jan 2027 🇮🇹 Italy", without a colon after the date.

## [1.12.18] - 2026-11-07

### Fixed

- The Admin page showed Joined and Last sign in in the server's time zone, beside a Security Activity in UTC.
- Choosing or clearing the Google calendar Nomad Life uses filled Settings' short Recent security activity list, pushing sign ins off it.
- The summary PDF wrote a receipt's size as "2.0 MB" where the app shows "2 MB".

## [1.12.17] - 2026-11-07

### Changed

- The accountant package's read me is **ReadMe.md**, in Markdown (headings, a table of the files, the rules as a list), instead of README.txt.
- The summary PDF and the ReadMe write dates like **15-Jan-2027**; the CSV files keep ISO dates for spreadsheets.
- Sorting or paging the Movements table keeps the page where it was, instead of scrolling the table to the top of the window.
- The Google Calendar tab's tooltips show the country's flag, as the Nomad Life tab does.

### Fixed

- A receipt deleted while the package was downloading was still listed as included.
- A right-to-left name could turn a whole PDF paragraph around.
- A heading could end a PDF page with its table starting on the next one.
- Names in the ReadMe could strike text through (`~~`), start a list (`2.`, `+`) or show an HTML entity.
- 42 smaller fixes.

## [1.12.16] - 2026-11-07

### Added

- **Choose a country's color.** Point at a country's square in the Nomad Life calendar's legend: a menu offers 17 colors and **Automatic**.
- **The same colors in the Google Calendar tab.**

### Changed

- README.md no longer has a Plans section, as the landing page hides its plans for now.
- The calendar palette has 16 colors, all readable in both themes, so colors repeat only after 16 countries.

### Fixed

- A click, a tap or Enter on a country's square closed the menu that pointing or focus had just opened.
- A free-text country typed two ways ("Atlantis", "atlantis") kept two saved colors, so **Automatic** could leave one in place.
- A city of two countries (Santiago in Spain and in Chile) gave a Google event a different color in the server's view and in the loaded tab.
- Choosing the base's pink for another country gave both the same color.
- 4 smaller fixes.

## [1.12.15] - 2026-11-07

### Added

- **Sortable Movements table.** Click **Dates**, **Location**, **Days** or **Docs** to sort by it and again to reverse it.
- **Movements folds** like the Calendar and the Map and starts folded, with "9 movements in 2026" in its head.

### Changed

- The Movements table writes dates as **18-Jan-2027 to 30-Jan-2027**, and the place as its flag, the **country** in bold, a bar and the city.
- Pointing at a day of the Nomad Life calendar shows a tooltip in the app's style with the date and the country with its flag.
- The receipt type list of a movement is wide enough for **Hotel / Home rent** on one line.
- The Google Calendar tab no longer shows its line above the legend ("Events of your Google calendar ..., read from Google. ...").
- The documentation's Movements, calendar and receipts screenshots show the new table, tooltips and type list.

### Fixed

- The sort lived only in the session, so another tab could change the order between two pages: rows shown twice, others never.
- Deleting a movement brought you back to a folded table.
- A test read the wrong CSS rule after the overlap triangle moved into the folding head.
- The column headers dropped the calendar tab chosen with a link, which the pager kept.
- 3 smaller fixes.

## [1.12.14] - 2026-11-07

### Added

- **Refresh Calendar**: a round arrow icon right after the Google Calendar tab (tooltip "Refresh Calendar") reads the chosen calendar from Google again.
- **Open in Google Calendar**: an arrow out of a box next to it opens the year in Google Calendar in a new tab, in the connected Google account.
- Both icons show only while the **Google Calendar** tab is the one selected.
- The documentation shows the Google Calendar tab in a new screenshot (light and dark), and the calendar screenshot shows the two tabs.
- The landing page has a **Your whole year at a glance** section with the calendar screenshot, before How it works.

### Changed

- The Google tab's line says the same as the Days per Country card.
- The receipt type **Hotel / home rent** reads **Hotel / Home rent**.

### Fixed

- A refresh that Google did not answer (an outage or a rate limit) replaced the calendar on screen with "Google did not answer".
- At 320 px the tabs and the icons stuck out of the card.
- Refreshing with the card folded refreshed out of sight.
- A refresh pressed while the first load was still running could end with the older answer on screen, or let a second refresh start.
- 2 smaller fixes.

## [1.12.13] - 2026-11-07

### Added

- **Nomad Life and Google Calendar tabs** in the middle of the dashboard Calendar card's head, shown only while a Google Calendar is connected and chosen.
- Connecting asks Google for the calendars' events too, read only (`calendar.events.readonly`).

### Changed

- The landing page's **Plans** section, the hero's **Pricing** button and the footer's **Refunds** link are hidden for now.
- The privacy policy says the chosen calendar's events are read only to show them and are not stored.

### Fixed

- With a long Google calendar name (often an email address), the Google tab's tooltip, though invisible, made phone pages scroll sideways.
- After a tab click the address kept `?cal=google`, so every reload waited on Google before the dashboard appeared, and every click read Google again.
- The tabs came after the 12-month grid in the page, so keyboards and screen readers met the whole calendar before them.
- Between 721 and 726px wide the title wrapped and the gear and tabs sat beside their places.
- 17 smaller fixes.

## [1.12.12] - 2026-11-07

### Added

- **Calendar Integration.** A gear next to the dashboard's **Calendar** title, with the tooltip "Calendar Integration", opens a new Settings section of that name, right after Profile.

### Fixed

- Disconnecting, or deleting the account, cut every other Nomad Life account connected to the same Google account.
- A reconnect that failed revoked the new access, which also ended the connection that still worked.
- Undoing an email change from the old address kept a Google Calendar the person who changed it may have connected, where the owner's stays would go.
- **Refresh list** wrote back the calendar chosen when it started, over one saved meanwhile in another tab.
- 2 smaller fixes.

## [1.12.11] - 2026-11-06

### Added

- **Calendar** on the year dashboard, before the Map, with a calendar icon and its year in the title, such as **Calendar (2027)**.
- **Show 183 marker** switch, iOS style, in the top right of the Days in Base country and Days per Country cards, one setting for both.
- **Favorite countries.** In the country picker, a star next to each country keeps it in a **Favorites** tab next to **All countries**.
- The year's **base country comes first** in the country picker, with a blue home icon and no star.
- The **receipt type** lists are a styled list in the country picker's look, with an icon per type.

### Changed

- **Only logged days count.** A day without a movement no longer counts toward the base once it has passed.
- **The city of a movement is optional.**
- The year tabs and **+ Add movement** have the same height, and every year tab (and **+ Year**) the same width.
- **Date calendar.** From and To of a movement open a month calendar in the app's look instead of the browser's.
- The "Show 183 marker" switches start off; this browser remembers once they are turned on.
- The year tabs run from the earliest year forward (2026 before 2027).
- On Days in Base country the 183 marker switch sits on the title's line with only a tooltip, so the four top cards' titles line up.
- **Set up your year:** the Year field is as wide as Base country, **Create year** is as wide as its label and on the left.
- 8 smaller changes.

### Fixed

- **Low.** The accountant package's Days per country table gave the elapsed days as the "So far" total.
- **Low.** Texts still described the old counting or a required city: the documentation and the package README's folder names.
- **Low.** Starring a country, or switching tabs, in a country list opened on a chosen country shrank the list to that country alone.
- **Low.** In the date calendar, paging to January or December, or a click on its title or padding, sent the keyboard focus to the page, after which Escape and the arrow keys did nothing.
- 15 smaller fixes.

## [1.12.10] - 2026-11-06

### Changed

- **Dashboard layout.** Movements and the Map now span the full width under the four summary cards.
- **Equal card heights.** On a year with only the base, the three cards are the same height.
- The three card titles are in title case: **Days per Country**, **Receipt Storage**, **Accountant Package**.
- **The Map folds.** It starts folded on every visit and opens with a click on its head; the zoom buttons sit just above the map.
- **Card icons.** A globe before **Map** and a plane taking off before **Movements**, line icons drawn in CSS that follow the light and dark theme.

### Security

- **Dependencies updated** for known vulnerabilities reported by the weekly audit: Pillow 13.0.0, Werkzeug 3.1.9 and pyasn1 0.6.5.
- **Python 3.11 or newer is now required**, since Pillow 13 dropped Python 3.10 (which reached its end of life in October 2026). `runWebApp.sh`, the README, setup_vps.md and the tests in GitHub Actions follow.

### Fixed

- **Medium.** An account could be deleted while Stripe still charged it: the check read only the app's own records.
- **Low.** Receipt names lost their zero width joiners on upload and rename, misspelling Persian names and splitting emoji families.
- **Low.** Renaming a receipt to 146 to 150 characters without its extension saved up to 155 characters.
- **Low.** After a failed sign in, **Remember me** was unticked, so fixing the password gave a session that ended with the browser.
- 3 smaller fixes.

## [1.12.9] - 2026-11-06

### Changed

- The help text of the **Days per country** card on the dashboard is shorter.

## [1.12.8] - 2026-10-02

### Added

- **Security Policy** at `/security`: how to report a vulnerability, the rules while looking, the promise not to take legal action against good faith research, and the scope.

## [1.12.7] - 2026-10-02

### Fixed

- **Medium.** A payment whose webhook was late could be made twice, since checkout only looked at the app's own records.
- **Medium.** A plan cancelled in Manage billing kept blocking "Delete my account" until the end of its paid year.
- **Low.** Settings now has a **Plan** card showing the plan, its storage and where it stands, with **Manage my plan**.
- **Low.** Plan and payment events from Stripe recorded Stripe's server address as the account's IP in its security activity.
- **Low.** With a plan unpaid or paused, the plan page offered to switch plans.

## [1.12.6] - 2026-10-02

### Fixed

- **High.** **Upgrade** and **Manage billing** did nothing: the pages' `form-action 'self'` policy also blocks the redirect that answers a form, so the jump to Stripe was blocked silently.

## [1.12.5] - 2026-10-02

### Fixed

- **Medium.** A plan cancelled in the customer portal still showed "Renews on".
- **Medium.** A Stripe customer that Stripe no longer knows (test mode, or deleted in the dashboard) broke checkout for good.
- **Medium.** Test purchases stayed in the database after switching to live keys. New command `flask --app app forget-test-billing` forgets what the live account does not know.
- **Low.** An email change (or its undo) now updates the address of the Stripe customer.
- 2 smaller fixes.

### Changed

- The two **Upgrade** buttons on the dashboard are teal, the color of the map pins.

## [1.12.4] - 2026-10-02

### Fixed

- **Medium.** The webhook applied subscription events in arrival order, so swapped events could leave a paying account on Free.
- **Low.** Every request now names the API version (`2026-08-26.dahlia`).
- **Low.** An unpaid or paused subscription now counts as existing: no second checkout and no account deletion while Stripe may still charge it.
- **Low.** The admin "Stripe" link opens the test dashboard for any test key (`rk_test_...` too).
- 2 smaller fixes.

### Changed

- Stripe test account set up; ids in `stripe.md`, which now recommends a restricted API key with read access to Subscriptions.

## [1.12.3] - 2026-10-02

### Added

- **Online payment with Stripe.**
- Renewals, failed payments and cancellations move the plan automatically, with an email and a Security Activity row.
- Off until the four `STRIPE_*` settings exist ("Online payment is coming soon"); see [stripe.md](stripe.md).
- **Terms, Privacy and Refund Policy** pages (`/terms`, `/privacy`, `/refunds`), in the sitemap and every footer.

### Changed

- **Yearly plans only:** Pro is $9.99 a year and Nomad+ $19.99, shown with "about $0.83 a month"; the admin page edits one yearly price per plan.
- The footer credits Nemax Tech and links Terms, Privacy and Refunds.

## [1.12.2] - 2026-10-02

### Changed

- **Fonts served by the app.** Inter and Outfit come from `static/fonts/web`, no longer from Google Fonts.

## [1.12.1] - 2026-10-02

### Added

- **Export and purge the Security Activity.**
- Admin titles: **Plans & Prices**, **Registered Users**, **Security Activity**.

### Fixed

- **Medium.** A purge's CSV could list events that were not deleted.
- **Low.** The page now reloads at the top after a purge; the menu fits on phones.

## [1.12.0] - 2026-10-02

### Added

- **Guides** at `/guides`, public and indexable: the 183 day rule, counting your days per country, and the documents that prove where you lived.

## [1.11.1] - 2026-10-02

### Added

- **Passkeys for two-factor sign in**, up to 10 per account, next to the authenticator app.

### Fixed

- **Medium.** The authenticator setup key travelled in the signed but readable session cookie.
- **Low.** Code fields now accept full width digits; adding an app to an account with passkeys no longer says two-factor "was turned on"; only the newest passkey prompt of an account is kept.

## [1.11.0] - 2026-10-02

### Added

- **Permissions-Policy header** on every response, refusing browser features no page uses.
- **`/.well-known/security.txt`** (RFC 9116) with an expiry always 180 days ahead.
- **`Retry-After` header** on every 429 answer.
- Documentation link previews with their own title and description, Organization structured data, a "Documentation" breadcrumb for `/docs`.

## [1.10.1] - 2026-10-02

### Fixed

- **Medium.** With an unknown visitor address the app sent hCaptcha `remoteip=unknown`, which hCaptcha refuses.
- **Low.** The test site key with a real secret is logged as the configuration error it is.

## [1.10.0] - 2026-10-02

### Added

- IP addresses in the Security activity tables open their ipinfo.io page in a new tab.

## [1.9.0] - 2026-10-02

### Added

- The IP column of the admin accounts table opens the address's ipinfo.io page, as the account page does.

## [1.8.1] - 2026-10-02

### Fixed

- **Medium.** An hCaptcha HTTP error such as 429 let the form through, so a bot could make every form pass.
- **Medium.** The honeypot was named "website", which password managers fill, so real people got "We sent an email" and nothing else.
- **Low.** A double click on **Create account** or **Send reset link** reused a one time hCaptcha answer.

## [1.8.0] - 2026-10-02

### Added

- On the admin account page, the Sign up IP and Last sign in IP open ipinfo.io in a new tab.

## [1.7.0] - 2026-10-02

### Added

- **Gmail dot rule on Sign up.** A gmail.com or googlemail.com address with more than 2 dots before the `@` gets the usual "We sent an email" answer but no account and no email.

## [1.6.0] - 2026-10-02

### Added

- **hCaptcha on Sign up and Forgot password**, on when `HCAPTCHA_SITEKEY` and `HCAPTCHA_SECRET` are set.
- **Honeypot field** on the same two forms: a form that fills it gets the usual answer, but no account and no email.

## [1.5.8] - 2026-10-01

### Fixed

- **High.** Changing the address twice made the owner's **Undo this change** link useless.
- **Medium.** Deleting the account in Settings went ahead although the owner had reset the password meanwhile.
- **Medium.** Signing in with a huge "email" stored all of it in the sign in limits table, so many addresses could fill the disk.
- **Low.** Forgot password still answered a registered address about half a millisecond later than an unknown one.
- 3 smaller fixes.

## [1.5.7] - 2026-10-01

### Changed

- The overlap report is easier to read, and the message after saving an overlapping stay is shorter.
- Day counts are 2 to 3 times faster (1,000 movements in 9 ms instead of 25 ms): each stored date is read once and who gets each day is worked out once.
- `setup_vps.md` has a new section **12. Restoring a backup** (Upgrading is now 14).

### Fixed

- Remembering dates would have kept the text of any date field sent, up to 4,096 of them; only text of a date's length is remembered.
- Undoing an email change now makes the old password useless: only the emailed link sets a new one.
- The email change link now opens a **Confirm my new email** button page, so a mail scanner checking a mistyped mailbox cannot confirm it.
- A password change or two-factor turn on that ran while the owner reset the password by email no longer overwrites the reset.
- 4 smaller fixes.

## [1.5.6] - 2026-10-01

### Added

- With the **Suspected fake** filter on, **Delete these N accounts** deletes every account the list shows (all pages, within the search).
- Every deletion is in the **Security activity**: one row per account (with the reason and the admin) and one bulk summary row.

### Changed

- The database runs in write-ahead log mode: the slowest page read went from 560 ms to under 1 ms, and writes from 371 ms to 0.4 ms.
- The admin page opens in 28 ms instead of 387 ms (an index on confirmations), and the Security activity sorts in 53 to 66 ms instead of 347 to 713 ms.
- The accountant package no longer compresses photos again (0.4% saved at high CPU).

### Fixed

- `scripts/backup.py` failed on a stopped app (no `-shm`); it now reads either way.
- The documented restore would have kept the old `-wal` file; the steps delete it first.
- An account passing the 24 hour line between the page and the bulk delete could be deleted without an activity row or instead of one that signed in.
- Deleting many accounts held the database for seconds, the recorded reason ignored `--min-age-hours`, a number of thousands of digits caused a server error, and searching "_" listed every event.

## [1.5.5] - 2026-10-01

### Security

- Emails went to Gmail over a connection whose certificate was never checked.
- **Forgot password** answered a registered address seconds later than an unknown one; the email is now sent after the answer.
- An address blocked by an admin could be taken by changing another account's email to it; it stays blocked.

### Fixed

- Dashboard and movements: a repeated movement dropped its receipt and notes without a word.
- Accountant package: a receipt with a damaged ZIP header no longer fails the whole download.
- Countries: "Guinea Bissau", "Timor Leste" and "Bosnia & Herzegovina" now match; common short names are names of their country.
- Sign in and account: a password reset lifts the device lock; confirmation and reset emails give the real time left.
- 2 smaller fixes.

## [1.5.4] - 2026-10-01

### Fixed

- Pages left open after a movement or year was deleted now go back to the dashboard with a message instead of "Page not found".
- The red overlap triangle blinks until you open its report, then stays red, and only the icon blinks, so its tooltip is readable.

### Changed

- The Accountant package card on Free has an **Upgrade** button in its head, like Receipt storage.

## [1.5.3] - 2026-10-01

### Changed

- The admin **Security activity** search works like the Users search.

### Fixed

- An account's history no longer shows events of another account that had used its address before; a whole IP finds only itself.
- A double click on **Add movement** or **Upload** no longer saves twice.

## [1.5.2] - 2026-10-01

### Added

- When movements of a year overlap, a red triangle blinks next to the **Movements** title and opens a report: which movements share which days.

### Changed

- The header shows Documentation, Contact support and the theme button first, then your name with its menu.

### Fixed

- Two one day stays on the same day, or one inside a longer stay, are now reported.

## [1.5.1] - 2026-10-01

### Added

- The admin accounts table marks accounts that look fake with a red **Likely fake** chip and a reason on hover or focus, using the same rule as `./checkFakeUsers.sh`.

### Changed

- The Years column is gone from the accounts table.
- Docs point to support@nomadlife.pro and every section ends with **Back to the top**.

### Fixed

- Dismissing a message no longer makes the page jump.

## [1.5.0] - 2026-10-01

### Added

- Documentation at `/docs`, public and indexable: account, years and base, movements, how days are counted, dashboard and map, receipts, accountant package, plans, settings, support, troubleshooting and shortcuts.
- A question mark button next to the chat bubble opens it; the menu, footer and 404 page link to it too.
- `scripts/docs_screenshots.py` remakes the screenshots from a demo account (headless Chrome, Node 22).

### Changed

- The admin **Security activity** is a table (Time UTC, Event, Account, IP), 20 a page, sortable by every column, covering the whole 365 days.

### Fixed

- Accented emails sorted after z in the admin tables; alphabetical columns now ignore case and accents.
- Docs review: wrong sign up button name, photo metadata claims, password reset sign out wording, the worked example, `Esc` behavior, notes and manifest wording, contents names, search for "overlap" and cut words were corrected, and the header leaves room for your name on 375 pixel phones.
- `checkFakeUsers.sh` no longer needs `.venv/bin/flask` (it failed in GitHub Actions).

## [1.4.1] - 2026-10-01

### Added

- `./checkFakeUsers.sh` lists accounts that look fake with the confirmation delay and IPs, then asks which to delete and for `DELETE` typed.

### Changed

- The IP column is called **Last known IP** and says "at last sign in" or "at sign up".

## [1.4.0] - 2026-10-01

### Added

- The admin accounts table has an IP column; the account page shows both, linked to a search, and the search finds part of an IP. New columns `signup_ip` and `last_login_ip` are added on start.

### Fixed

- Company mail scanners confirmed accounts that bots signed up with other people's work addresses just by opening the link.

## [1.3.2] - 2026-10-01

### Changed

- The Support page introduction fits on one line on wider screens.

### Fixed

- An account disabled before its address joined `ADMIN_EMAILS` can be enabled again.

## [1.3.1] - 2026-09-30

### Added

- **Admin accounts table:** 10 per page, search by email or name, sortable columns, with plan, flags and storage per row.
- **Admin account page** (`/admin/users/<id>`): details, plan and quota forms, disable or enable, delete and the account's recent security activity.
- **Support tickets are numbered per year** (`2026-1`, then `2027-1`), in lists, emails, subjects and addresses (`/support/2026-1`). The database assigns numbers through a trigger and a counter, never reusing one.
- "Contact Us" in every footer writes to info@nomadlife.pro.

### Changed

- The support button is a chat bubble that glows until the support pages have been opened, and again on a new reply.
- `scripts/backup.py` explains how to create the backup folder. `setup_vps.md` follows the real server layout, gunicorn lets requests finish for up to 120 seconds on restart.

### Fixed

- Database: pages no longer fail after 10 seconds while another request writes.
- Support pages: subjects of invisible marks are refused, the admin search finds names typed with separate accents, closed tickets say the right thing at the open limit, closing a closed ticket gives a message, and long subjects no longer push table columns off screen.

## [1.3.0] - 2026-09-30

### Added

- **Support tickets.** A header button and a **Support** menu item open `/support`: your tickets with status and dates.
- Admins get **Support tickets**: filter by status and type, search by email, name or `#number`, sort by every column, answer, close, reopen, or reopen and send.
- Notification emails link to the ticket and never contain the message.

### Changed

- The footer author link and the page author in the structured data point to x.com/pdiomede.

## [1.2.15] - 2026-09-28

### Changed

- `scripts/backup.py` archives the database and its secret key only. The off-site copy now takes the receipts folder as it is; `--with-receipts` makes a complete archive.

### Fixed

- A backup killed part way left a `.nomadlife-*.partial` archive that was uploaded every night; a later run removes it once it is six hours old.

## [1.2.14] - 2026-09-27

### Added

- `scripts/backup.py --dest DIR --keep N`: one archive per run with the database, its secret key and every receipt, safe while the app runs. setup_vps.md uses it for the nightly backup and before upgrades.

## [1.2.13] - 2026-09-27

### Changed

- The "Turn off two-factor sign in" button is red; the footer's "Nomad Life" links home.

### Fixed

- Email addresses in emails move to the next line whole. setup_vps.md: gunicorn runs with `--no-control-socket`.

## [1.2.12] - 2026-09-27

### Added

- `setup_vps.md`: running Nomad Life on Ubuntu 24.04. gunicorn is pinned as the production server.
- `flask --app app zip-receipts [--no-shrink]` converts earlier receipts to ZIP files and resizes their big photos. Run it once after upgrading.

### Changed

- Receipts are stored as ZIP files (compressed when that helps); downloads are always a ZIP.

### Fixed

- Parallel server processes could each create a different secret key; an empty key file is replaced.
- Found in review: concurrent renames could corrupt a ZIP, 16 bit grey images turned white, a tiny file with huge dimensions used over 400 MB, long screenshots became unreadable, transparent PNGs go on white, `zip-receipts` could undo a rename, a damaged receipt stopped the package, the backup script failed on changing receipts, and names like ".pdf" or with ":" and "?" extracted badly on Windows.

## [1.2.11] - 2026-09-27

### Added

- **Settings page** replaces Account, with jump links: Profile, Password, Two-factor, Email, Devices, Activity, Delete account.
- Profile: optional first and last name, shown in the menu, greeting you in emails, printed on the accountant package and on the admin list.
- Step by step two-factor setup with the key in groups of 4.

### Fixed

- Security: the first name was in confirmation emails to any typed address and in security alerts, so it could carry a misleading message.
- Scrolling past messages after saving the name or being sent to turn on two-factor; name changes no longer fill "Recent security activity".

## [1.2.10] - 2026-09-27

### Added

- "Sign out" ends that browser's session on the server, so a copied session or "Remember me" cookie stops working at once.
- New passwords are checked against Have I Been Pwned.
- Receipts are checked by content (a web page renamed `.pdf` is refused; an image under a wrong image extension keeps its real type).
- The email change alert to the old address has an **Undo this change** link.
- Tests run on Python 3.10 and 3.12 in GitHub Actions.

### Fixed

- Two-factor: typing the password again no longer resets the wrong code count; turning off two-factor is limited and recorded; full width digits work.
- A leftover "Remember me" cookie no longer turns a later sign in into a remembered one; idle browsers cannot stay signed in.

## [1.2.9] - 2026-09-27

### Added

- **Security alerts** by email for password changes and resets, email changes and two-factor changes, with time, network address and a reset link.
- **Two-factor sign in** with an authenticator app (QR code or key, 6 digit codes used once). `flask --app app reset-2fa <email>` removes it from an account whose phone was lost.
- **Security history** of sign ins, failed sign ins, password, email and two-factor changes and every admin action, kept 365 days.
- A GitHub Action runs the tests and pip-audit on every push and every week.

### Changed

- Dependencies are pinned to exact versions.

### Security

- An admin could disable or delete another admin.

## [1.2.8] - 2026-09-27

### Added

- Content-Security-Policy on every page: only the app's own script files run.

### Fixed

- Emails, cities and countries accepted invisible control characters; addresses with them are refused and place names are cleaned.

## [1.2.7] - 2026-09-27

### Added

- Settings: "Sign out everywhere else".

### Security

- Sign up is limited to 10 per network every 15 minutes, passwords are hashed only for new accounts, and at most 4 hashes run at once.
- Sign up and the email change form answer the same whether or not an address has an account; sign in takes the same time for unknown emails.
- Failing on purpose could lock the owner out; a browser that signed in before now has its own limit.
- The map slowed down sharply with thousands of stays; it is fast now and a year holds at most 1,000 stays.
- Signed in pages are marked private and never stored; every response forbids framing, type guessing and referrer leaks.

## [1.2.6] - 2026-09-27

### Added

- Map zoom: +, - and a "whole world" button, up to 8x; drag or use the arrow keys to move, and + - 0 keys zoom.

### Fixed

- Security: a stranger who signed up first with someone's address could take over the account by signing in after the owner signed up.
- A disabled account waiting for confirmation no longer gets emails or confirmations and is not re-created by signing up again.
- Map zoom polish, plans page and movements table wrapping on phones, long emails in emails, a wrong claim on the landing page.

## [1.2.5] - 2026-09-27

### Fixed

- Map: neighboring pins no longer cover each other, tapping a pin on a phone opens its tooltip.

## [1.2.4] - 2026-09-27

### Changed

- Map pins show the number of days in each country, the same as Days per country (also in the tooltip and for screen readers).

## [1.2.3] - 2026-09-27

### Added

- A world map on each year's dashboard with a pin per country of the base and stays; a tooltip shows the flag, country and cities.
- `scripts/build_map.py` rebuilds the map data from Natural Earth (public domain).

## [1.2.2] - 2026-09-26

### Added

- **Plans:** Free, Pro and Nomad+, each with its own limits. On Free the dashboard offers "Upgrade to Pro" instead of the package.
- The header menu shows your plan (opens the plan page), Admin and Sign out. "Upgrade" on the storage card opens the plan page, and the landing page has a Plans section.
- Admins see and change each account's plan and the plan prices; the landing page, plan page and search engine data follow.

### Changed

- The dashboard's right column shows Days per country, then Receipt storage, then the Accountant package.

### Removed

- `PROMPT.md`.

### Fixed

- Security: signing up again for an address awaiting confirmation could replace its password and take the account.
- Package PDF wording for years without stays, errors when a year or movement was deleted in another tab, GB instead of "5120 MB", phone header overflow, uploads over a Free limit read in full once paid plans existed, and landing page data that still said "free only".

## [1.2.1] - 2026-09-26

### Fixed

- Security: an older email change link still worked after a newer change.
- Unconfirmed sign ups no longer block others from switching to an address.

## [1.2.0] - 2026-09-26

### Added

- Account page: change the password, change the email through a confirmation link, delete the account with password, two confirmations and the email typed.
- Protection against password guessing: 5 failed sign ins per account or 20 per network in 15 minutes make sign in wait.
- `PROXY_COUNT` setting for limits behind a reverse proxy.

## [1.1.0] - 2026-09-26

### Added

- Admin page at `/admin` for `ADMIN_EMAILS`: totals, accounts, a storage quota per account, disable and enable. The last sign in date is recorded; existing databases get the new columns on start.

### Changed

- The typed confirmation in the delete dialog ignores case and shows the right phone keyboard.

## [1.0.0] - 2026-09-26

### Added

- New accounts confirm their email: sign up sends a link, and an account not confirmed within 20 minutes is deleted.
- Designed confirmation and reset emails with the logo, readable in light and dark mode, plus a plain text version.
- Messages at the top of the page can be dismissed.

### Changed

- Days without a stay count toward the base country only once they have passed; stays still count in full, also future ones.
- Forms ask for the country before the city.

### Fixed

- Notes with line breaks were refused as too long; a deleted stay or year during an upload now ends on the dashboard with a message.
- Layout and accessibility: long file names and place names no longer scroll pages sideways, red delete buttons keep readable text on hover, the 404 page announces "404", and tiny phones no longer scroll the landing page.

## [0.0.11] - 2026-09-26

### Fixed

- Dark theme contrast, keyboard focus after downloading the package, header wrapping on small phones, document badge labels, screen reader text for the delete dialog, "1 day", the same day start rule text, the base form keeping typed values, "Cancel" returning to the right page, a 5000 character limit on notes, uploads racing a deleted stay.
- `runWebApp.sh` port messages. `config.env` now wins over exported shell variables, `~` in paths means your home folder.

## [0.0.10] - 2026-09-26

### Fixed

- Security: a crafted sign in link with a tab (`/login?next=%2F%09%2Fevil.com`) redirected to another site.
- Signing out from a page open for over an hour failed; form tokens now last as long as the session.
- `runWebApp.sh` rebuilds a half created virtual environment and reads ports as decimal (`0022` was read as octal).
- Day counts: country names differing only by accents, apostrophes or Unicode form count as one country.
- 3 smaller fixes.

## [0.0.9] - 2026-09-26

### Added

- The movements list is paged, with a choice of 10, 25 or 50 that is remembered.

### Fixed

- Returning to page 1 or deleting from page 2 or later jumped or hid the message, and a 25 or 50 choice was forgotten after opening a movement.

## [0.0.8] - 2026-09-26

### Fixed

- Accountant package: every ZIP entry is deflated, receipts are grouped by stay with base documents first, long names no longer make paths too long for Windows, long base city and country names wrap in the PDF, and `README.txt` explains the manifest and semicolon regions for CSV files.

## [0.0.7] - 2026-09-26

### Added

- **Accountant package:** one ZIP per year with `summary.pdf`, `timeline.csv`, `country-totals.csv`, the receipts in a folder per stay, `manifest.csv` with SHA-256 checksums and `README.txt`.
- Automated test suite in `tests/`, and the `fpdf2` dependency with bundled DejaVu Sans and IPAGothic fonts.

## [0.0.6] - 2026-09-26

### Added

- Searchable country picker with flags, flags on the dashboard and movement pages, renaming documents, and Edit and Delete buttons per movement.
- Every delete asks twice and the server refuses unconfirmed deletes; deleting a year also needs the year typed.
- SEO for the landing page, a web app manifest and icons, and receipts sent with `Cache-Control: private, no-store`.

### Fixed

- Country picker scrollbar and screen reader messages, double click passing both delete confirmations, the "Type to confirm" field showing on every delete, deleting without dialog support, labels on list buttons for screen readers, the rename form on phones, the "More options" share button, and the footer link relying on color alone.

## [0.0.5] - 2026-09-26

### Added

- New logo, a landing page at `/` with "Launch app", link previews, share buttons, and a funny standalone 404 page.

### Fixed

- The floating receipt card on the landing page covered "At least 183 days" at 961 to 1020 px.

## [0.0.4] - 2026-09-26

### Added

- `MAX_RECEIPT_MB` and `USER_QUOTA_MB`.

### Fixed

- Size messages no longer contradict themselves from rounding, a failed disk write leaves no partial file or server error.

## [0.0.3] - 2026-09-26

### Fixed

- Interface: links, messages, pills and danger buttons meet WCAG AA contrast in both themes; the year selector is a labelled navigation.
- `runWebApp.sh`: handles `config.env` without `APP_PORT`, reads it like the app, rejects invalid and browser blocked ports, recreates a broken `.venv` and detects a busy port without lsof, fuser or ss.
- Receipts: non Latin names are kept, empty files are rejected, oversized files are caught in the browser, and upload dates are in local time.
- Sign up rejects invalid emails like `@.`, and cookies have unique names so another app on localhost does not sign you out.
- Days: a side trip starting the same day as a longer stay is no longer hidden.

## [0.0.2] - 2026-09-26

### Added

- Footer with copyright and "Built by Paolo Diomede".

### Fixed

- Country names match regardless of case.

## [0.0.1] - 2026-09-26

### Added

- Sign up, sign in, sign out and password reset via Gmail SMTP; solar year workspaces with a base city and country.

### Fixed

- Mobile overflow of the dashboard and movements table, even card spacing, sign in keeping the email after a failure, edit forms keeping typed values, a styled 404 page, a friendly message for expired form tokens, and small files shown in bytes.
