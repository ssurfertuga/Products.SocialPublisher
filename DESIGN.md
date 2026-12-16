# Products.SocialPublisher: design

A Zope product that anyone can install on any Zope 6 site. It adds the type **Social Publisher**. You place
a Social Publisher object inside a website, add accounts on any installed platform to it, and the website's
own code (DTML, Python Scripts) uses its methods to post. Every platform is a module inside the product. Phase 1 covers
**Nostr** and **X**; LinkedIn, Facebook, Bluesky and Mastodon follow as more modules.

The sections follow the order in which the product was made: where a later section differs from an earlier one, the
later one is right. The product makes no assumptions about any particular server, hosting
or workflow. Open decisions are in section 15.

---

## 1. Goals

- **Installable by anyone:** a normal Python package `Products.SocialPublisher` (pip/buildout). After a restart,
  "Social Publisher" appears in the ZMI's Add menu. No external database, no cron, no files outside the
  ZODB are required.
- **Configured on the object:** each website has its own object with its own accounts. An object can hold
  any number of accounts, also several on the same platform (two X accounts, three Nostr identities). A site
  can also have several objects (for example one per brand or language).
- **A clear API for developers:** documented methods on the object (`post`, `check`, `queue`, `history`…),
  protected by their own permissions, usable from DTML and Python Scripts.
- **Platforms as modules:** `Products/SocialPublisher/platforms/<name>.py` with one common interface. Other
  packages can add platforms without changing the product (entry points, section 5.3).
- **Phase 1:** text plus an optional link, to Nostr and X, sent at once or queued. **Later:** images (phase 2),
  Bluesky and Mastodon (phase 3), LinkedIn and Facebook (phase 4).

---

## 2. Package layout

Code style: tabs only.

```
Products.SocialPublisher/                     
	pyproject.toml                       name Products.SocialPublisher; extras [nostr]
	README.md                            for installers and developers (API reference, examples)
	CHANGES.md
	src/Products/SocialPublisher/LICENSE.txt, COPYRIGHT.txt, about.py
	src/Products/SocialPublisher/
		__init__.py                      initialize(context): registers the class, add form, icon, permissions
		publisher.py                     class SocialPublisher (the only persistent class)
		zmi.py                           ZMI tabs and form handlers (a mixin, never stored by path)
		permissions.py                   the three permissions (section 6)
		registry.py                      finds the platform modules (built-in + entry points)
		platforms/
			__init__.py
			base.py                      Platform base class, Field, errors
			nostr.py
			x.py
		lib/
			bech32.py                    NIP-19 (BIP-173 reference code)
			oauth1.py                    OAuth 1.0a signing (standard library only)
			textlen.py                   X weighted length (twitter-text v3 rules)
		www/                             ZMI pages: DTML files (DTMLFile), decision 8
			add.dtml
			compose.dtml
			accounts.dtml
			log.dtml
			icon.svg
	tests/
		test_textlen.py, test_oauth1.py, test_nostr.py, test_x.py, test_publisher.py
		mock_relay.py, mock_x.py         local test servers on 127.0.0.1
```

The ZMI pages are part of the product's code, not of any website. Both forms are common (checked in the
installed eggs): PythonScripts, MailHost, ZSQLMethods and ExternalMethod use DTML files; PluggableAuthService,
GenericSetup and SiteErrorLog use Page Templates; Zope 6.4 itself uses both (decision 8).

---

## 3. Protecting the ZODB: rules the product follows

An object whose class can no longer be imported can't be loaded from the ZODB (a "broken object"). On
Zope 6 such objects can make requests fail at random. The product limits that risk for everyone who
installs it:

1. **Only one persistent class**, `Products.SocialPublisher.publisher.SocialPublisher`. Its module path and name
   **never change**. If they ever must, an alias stays in place for at least one major version.
   The same applies to `meta_type` and the permission names, which Zope also stores with each site.
2. **Everything stored inside it is plain data:** strings, numbers, lists, dicts, and BTrees from
   ZODB's own `BTrees` package. **No instances of platform classes are stored.** Platform objects are made
   fresh for each call from the stored settings. So removing or uninstalling a platform module never
   breaks the ZODB: accounts of that platform are shown as "platform not installed" and skipped.
3. **`_schema_version` attribute:** a method `_upgrade()`, called at the start of every API call, brings
   objects made by older versions up to date (adds new defaults). No ZODB migration script is ever needed,
   and `__setstate__` is not overridden.
   Versions so far: 1 = `_accounts`, `_secrets`, `_entries`; 2 = `_csrf_key` (per-object key of the ZMI form
   tokens: HMAC of the user name).
4. **Uninstalling:** README says: delete all Social Publisher objects first, then remove the package.
5. **Moving a site:** a `.zexp` that contains a Social Publisher can only be imported where the product is
   installed. README: install the product on the target first.

---

## 4. The object: settings

### 4.1 Properties (normal Zope properties, Properties tab)

| Property | Type | Default | Purpose |
|---|---|---|---|
| `title` | string | "Social Publisher" | |
| `dry_run` | boolean | **true** | test mode: everything except the actual sending (section 4.3). A new object never posts until it is switched off |
| `duplicate_window` | int | 10 | minutes in which an identical post is refused (section 7.3) |
| `timeout` | int | 10 | seconds per network call |
| `log_size` | int | 1000 | entries kept in the log |

### 4.2 Accounts (Accounts tab)

An **account** is one identity on one platform. The Accounts tab lists the object's accounts and has "Add
account": choose an installed platform, give the account an id (e.g. `company_x`) and a title, and fill in
the fields that platform's module declares (section 5). Any number of accounts, of any installed platforms.

Each account has:
- `id` (fixed once created), `title`, `platform`;
- `enabled`: disabled accounts are never posted to;
- `default`: posted to when the caller names no accounts;
- the platform's settings, stored in `_accounts[id]` (plain dict);
- the platform's secret fields, stored separately in `_secrets[id]`.

**Secret fields** (keys, tokens):
- They are **not properties**: `propertyItems`, `getProperty`, the Properties tab and WebDAV never show
  them. On a standard Zope, Anonymous can often read an object's properties, so secrets must never be
  properties.
- The names start with `_`, so neither the web (traversal) nor restricted code (DTML, Python Scripts) can
  reach them.
- The Accounts form is **write-only** for secrets: it shows "set" or "not set" and an empty field. An empty
  field keeps the stored value; a "clear" box deletes it.
- **Which key is stored** is shown without revealing it: Nostr shows the **npub** computed from the stored
  nsec; other secrets show their last 4 characters (none for values shorter than 20 characters). "Test
  connection" checks them (Nostr: connects to the relays, no post; X: verifies the login, one paid read).
- **No method returns a secret**, also not to a Manager. Only the platform module reads it when sending.
  README: keep the originals in a password manager; they can't be read back from Zope.
- **To know:** secrets are part of the ZODB, so they are in backups of `Data.fs` and in every `.zexp` export
  of the site. README says so.

### 4.3 Dry run

The property `dry_run` decides whether the object posts. **On** (the default for a new object): test the
settings and the whole flow without posting. **Off**: it posts.

In dry run, `post()`, `queue()` and `process_queue()` do everything except the network send:
- check the account settings (required fields present, keys well-formed: the nsec decodes, tokens present);
- check the text against each platform's rules (length, link counting);
- build the payload exactly as it would be sent (Nostr: the signed event; X: request URL and JSON body; never
  the authorisation header);
- estimate the cost for paid platforms;
- write a log entry with status `dry-run` and all of the above, and return it like a real result.

Dry-run entries never count for duplicate protection (7.3) or budgets, so a real post afterwards isn't
blocked.

- **Per call:** developers can pass `dry_run=True` to `post()` or `queue()` to test one call while the object
  is live. A call can't do the opposite: when the object is in dry run, nothing posts.
- **Compose tab:** shows a clear banner while the object is in dry run ("Dry run: nothing will be posted").
- **Test connection** (Accounts tab) is separate: it checks each account's credentials with the platform
  without posting (Nostr: connects to the relays; X: checks the login, one paid read). It works in both modes.

---

## 5. Platform modules

### 5.1 Interface (`platforms/base.py`)

```python
class Platform:
	id = "x"                            # stored name, never changes
	title = "X"
	max_length = 280                    # None = no limit
	fields = (
		Field("handle", "Account name, without @", required=True),
		Field("access_token", "Access token", secret=True, required=True),
		...
	)

	def __init__(self, settings, secrets, timeout):
		"""Made fresh for every call; never stored in the ZODB."""

	def check(self, text, link):
		"""No network. Returns {"ok", "length", "max_length", "warnings"}."""

	def prepare(self, text, link):
		"""Builds the payload (Nostr: the signed event; X: the JSON body). Stored in the log entry
		before sending, so a retry sends exactly the same payload."""

	def send(self, payload):
		"""Sends once. Returns {"remote_id", "url", "details"}, or raises an error."""

	actions = (                         # optional buttons in the Accounts tab
		Action("import_relays", "Import my relays from the network"),
	)

	def run_action(self, name):
		"""Runs an action. Returns proposed setting changes plus a message; the Accounts tab shows them
		and saves only after the user confirms. Never changes settings by itself."""
```

**Errors:**

| Error | Examples | What happens |
|---|---|---|
| `TemporaryError` | timeout, 5xx, 429, relay unreachable | `post()`: reported as `failed-temporary`; `queue()`: retried with back-off |
| `PermanentError` | invalid key, 401/403, rejected text, duplicate | `failed`, no retry |
| `BudgetError` | account's monthly budget reached, X out of credits (402) | `failed`, no retry |
| `ConfigError` | required setting missing | raised before anything is sent |

### 5.2 Built-in modules

#### Nostr (`platforms/nostr.py`, needs the extra `[nostr]`)

- **Fields:** `nsec` (secret, required); `relays` (lines, required; **pre-filled for a new account** with
  `wss://relay.damus.io`, `wss://nos.lol`, `wss://relay.primal.net`, editable); `min_ok` (int, default 2);
  `index_relays` (lines, advanced; relays asked for relay lists, default `wss://purplepag.es` plus the three
  above); `viewer_url` (default `https://njump.me/`).
  The defaults live in one constant in the module. A new product version can change them; existing accounts
  keep their own list.
- **Action "Import my relays from the network" (NIP-65):**
  1. Derives the public key from the stored nsec (nothing secret leaves the server).
  2. Asks each `index_relays` relay, in parallel, for the newest kind `10002` event of that public key:
     `["REQ", <sub>, {"kinds": [10002], "authors": [<pubkey>], "limit": 1}]`, then `["CLOSE", <sub>]`.
  3. **Verifies** each event received: correct kind and author, id recomputed, Schnorr signature checked.
     A relay could send anything, so unsigned or wrongly signed events are dropped. The newest valid one wins.
  4. Takes its `["r", <url>]` tags: tagged `write` or untagged = used for posting; `read`-only relays are
     listed for information. Only `wss://` URLs, no credentials in them, at most 20, normalised.
  5. Shows the list next to the current one: "Replace", "Add the missing ones" or "Cancel". Nothing is saved
     without that click.
  If no list is found (a new identity that has published none): a message says so and the current relays
  stay. Optional later: publish the account's relay list as kind 10002 (not in phase 1).
- **Event (NIP-01):** kind `1`; `content` = text plus the link on its own line; tags `["t", "<hashtag>"]`
  for each `#hashtag`.
- **Id and signature:** `id` = SHA-256 of `[0, pubkey, created_at, kind, tags, content]` (compact UTF-8 JSON);
  `sig` = BIP-340 Schnorr signature by `lib/bip340.py`: **coincurve** (libsecp256k1, constant time) when it is
  installed, otherwise the **built-in pure-Python signer** after the BIP-340 reference code (decision 9).
  Both pass the 19 official BIP-340 test vectors; every signature is verified before it is used.
- **Signed once, sent many times:** the signed event is stored in the log entry. A retry sends the same event
  (same id), and relays treat a known id as a duplicate. A retry can never create a second note.
- **Publishing:** **`websockets`** (sync client), to all relays in parallel: `["EVENT", event]`, wait for
  `["OK", id, true|false, msg]` within `timeout`. Done when at least `min_ok` relays accepted. Results per
  relay are stored. `blocked:`/`invalid:` are permanent for that relay; timeouts and `rate-limited:` are
  temporary.
- **URL:** `viewer_url` + `nevent` (NIP-19 encoding of the id plus 2 relay hints).
- Relay replies are data: only `OK`, `NOTICE` and `CLOSED` are parsed, and logged shortened.

#### X (`platforms/x.py`, no extra packages)

- **Fields:** `handle`; `consumer_key`, `consumer_secret`, `access_token`, `access_token_secret` (all
  secret); `price_post_usd` (0.015), `price_link_usd` (0.20), `monthly_budget_usd` (0 = no limit);
  `api_base` (advanced, default `https://api.x.com`, changed only for tests).
- **Endpoint:** `POST {api_base}/2/tweets`, body `{"text": "..."}`; URL `https://x.com/<handle>/status/<id>`.
- **OAuth 1.0a user context:** these tokens don't expire (OAuth 2.0 user tokens last 2 hours and their
  refresh tokens rotate). Signing and HTTP with the **standard library only** (`hmac`, `hashlib`,
  `urllib.request`), so the X module needs no extra package at all.
- **Getting tokens:** the README describes the X developer console (app with "Read and write" permission,
  set **before** generating the tokens). For accounts other than the app owner's: a helper script
  `python -m Products.SocialPublisher.tools.x_authorize` runs the PIN flow on any computer.
- **Length:** weighted count (twitter-text v3): Latin, Greek, Cyrillic etc. count 1, CJK and emoji 2,
  every URL 23, maximum 280. Checked before sending.
- **Errors:** 401 → Permanent; 403 "duplicate content" → Permanent; 429 → Temporary (retry after
  `x-rate-limit-reset`); 402/credits → Budget; 5xx/timeout → Temporary.
- **No idempotency on X's side:** if a connection drops after the request went out, it's unknown whether
  the post exists. The entry becomes **`unknown`** and is never resent automatically (section 7.2).
- **Cost:** pay-per-use, about $0.015 per post and **about $0.20 with a URL** (third-party sources;
  verify in the developer console). The object adds up the month's estimated cost and raises `BudgetError`
  before exceeding `monthly_budget_usd`.

### 5.3 Platforms from other packages

`registry.py` loads the built-in modules plus every entry point in the group
`Products.SocialPublisher.platforms`. A separate package (for example `socialpublisher-mastodon`) can declare:

```toml
[project.entry-points."Products.SocialPublisher.platforms"]
mastodon = "socialpublisher_mastodon:Mastodon"
```

After installation and a restart, "Mastodon" appears in "Add account" in every object. If a platform's
package is removed, its accounts are shown as "platform `mastodon` not installed" and skipped when posting;
no error, no broken objects.

---

## 6. Permissions

| Permission | Default roles | Covers |
|---|---|---|
| `SocialPublisher: Post` | Manager | `post`, `queue`, `check`, `retry`, `cancel`, `process_queue`, Compose tab |
| `SocialPublisher: View log` | Manager | `history`, `getEntry`, Log tab |
| `SocialPublisher: Manage accounts` | Manager | Accounts tab, writing settings and secrets |

Plus the usual Zope permissions (View management screens, Manage properties).

**Developers use it like this:** a Python Script or DTML Method with **proxy role Manager** (or a role that
has `SocialPublisher: Post`) calls the object. The page that triggers it must itself be protected: README warns
never to let Anonymous reach a script that posts.

**Not callable by URL:** all API methods are marked `@zpublish(False)` (Zope 6, checked in 6.4's
`ZPublisher`). They are only callable from code, never as `/site/social_publisher/post?text=…`. So a Manager who
opens a malicious link can't be made to post (CSRF). Only the ZMI form handlers are published, with
`@zpublish(methods="POST")` and a CSRF token check.

---

## 7. API for developers

All methods return plain dicts and lists (usable in restricted code). Times as ISO 8601 strings (UTC).

| Method | Permission | Returns |
|---|---|---|
| `post(text, link=None, accounts=None, force=False, dry_run=False)` | Post | entry dict with a result per account; sends now |
| `queue(text, link=None, accounts=None, when=None, dry_run=False)` | Post | entry id; sent by `process_queue()` |
| `check(text, link=None, accounts=None)` | Post | `{account: {"ok", "length", "max_length", "warnings"}}`, no network |
| `process_queue(limit=20)` | Post | number of entries sent; called by a cron job or clock server |
| `retry(entry_id, accounts=None)` | Post | entry dict |
| `cancel(entry_id)` | Post | entry dict (only queued entries) |
| `markDone(entry_id, account, remote_id=None)` | Post | for results in state `unknown`, after a manual check |
| `history(limit=20, account=None, status=None)` | View log | list of entry dicts, newest first |
| `getEntry(entry_id)` | View log | entry dict |
| `accounts()` | Post | `[{"id", "title", "platform", "enabled", "default", "configured"}]` (never secrets) |
| `availablePlatforms()` | Post | installed platform modules: `[{"id", "title", "max_length"}]` |
| `isDryRun()` | Post | `True` while the object is in dry run |

`accounts=None` means the accounts marked `default`. `accounts` can also name a platform with a prefix, e.g.
`["platform:nostr"]` for all enabled Nostr accounts.

**Entry dict:**
```python
{
	"id": 1765712345123456,
	"created": "2026-12-14T15:42:05Z",
	"user": "editor",
	"text": "…", "link": "https://…",
	"status": "done",                     # queued | sending | done | partial | failed | unknown | cancelled | dry-run
	"results": {
		"company_nostr": {"platform": "nostr", "status": "done", "remote_id": "…", "url": "https://njump.me/nevent1…", "details": {"relays": {…}}},
		"company_x": {"platform": "x", "status": "failed", "error": "403 duplicate content"}
	}
}
```

**Examples:**

Python Script `announce_post` (proxy role Manager), in the site:
```python
##parameters=title, url
entry = context.social_publisher.post(text=title + " #news", link=url)
return entry["status"]                  # "done", "partial", "failed", "dry-run", ...
```

DTML Method:
```html
<dtml-let entry="social_publisher.post(text=REQUEST['text'], link=REQUEST.get('link'))">
	<dtml-in "entry['results'].items()" prefix="r">
		<p><dtml-var r_key html_quote>: <dtml-var "r_item['status']" html_quote></p>
	</dtml-in>
</dtml-let>
```

### 7.1 `post()` and Zope transactions

Zope retries a whole request after a `ConflictError`. A network call inside the request could then run twice.
So `post()`:
1. checks, prepares (signs) and writes the entry with status `sending`, and **commits** the transaction;
2. sends to each platform;
3. stores the results; the request commits normally at its end.

If step 3 conflicts and Zope retries the request, the call comes in again with the same text: the duplicate
check (7.3) finds the existing entry and **returns it instead of sending again**. README documents that
`post()` commits the current transaction, including everything the caller changed before the call.

README guidance (decision 7): use `post()` when the result is shown to a user (post links, errors); use
`queue()` inside larger transactions, where nothing should be committed early, and for scheduled posts.

### 7.2 Queue

`queue()` stores the entry as `queued` (with `when`) **inside the caller's transaction** and commits nothing.
If the caller's transaction is aborted (an error later in their script, a conflict), the entry disappears with
it: nothing is ever posted for a request that failed.

**Sending after the commit:** for entries due now, `queue()` registers an after-commit hook on the current
transaction. Only if the commit succeeds does the hook send them, in its own ZODB connection and transaction
(the request's transaction is finished by then), and record the results. If the hook can't send (Zope stops,
network error), the entry stays `queued` and the next `process_queue()` or `retry()` sends it. A retried request
re-runs `queue()` in a new transaction; the aborted attempt left nothing behind, so there's no duplicate.

Entries with a future `when` need `process_queue()` to be called regularly (cron job or clock server), the
only case that needs one. The Compose tab says so next to "Queue at" if `process_queue` hasn't run in the last
hour.

`process_queue()` sends due entries with the same steps as `post()`. Retries for `TemporaryError`: after 1, 5, 15, 60, 240 minutes, then `failed`. An entry that
stays `sending` for over 10 minutes (Zope restart in between): Nostr goes back to `queued` (same signed event,
safe); **X becomes `unknown`** and waits for a person (`markDone` or `retry`), so a post never appears twice.
Which platforms may be sent again is the platform's attribute `safe_to_resend` (Nostr: True; default False),
so a new platform module decides it, not the core.

A cron job on the server calls `process_queue` through a small script with proxy role (README example,
with a dedicated Zope user that has only `SocialPublisher: Post` on that object).

### 7.3 Duplicate protection

A fingerprint (SHA-256 of text, link and accounts) is stored with each entry. Within `duplicate_window`
minutes, `post()`/`queue()` with the same fingerprint returns the existing entry. `force=True` skips the
check (X may still refuse the identical text).

### 7.4 Storage inside the object

- `_entries`: `LOBTree` (64-bit keys) keyed by a time-based integer id (microseconds), values plain dicts. Distinct keys
  mean two posts at the same time don't conflict (BTrees resolve that).
- Trimmed to `log_size` entries (oldest first, never `queued`/`sending`/`unknown`).
- No secrets in entries: the Nostr payload is a signed public event, the X payload only the JSON body.

---

## 8. ZMI tabs

| Tab | Contents |
|---|---|
| **Compose** | text, link, account checkboxes, live length counter per account, "Check", "Post now", "Queue at"; shows the dry run state prominently |
| **Accounts** | list of accounts; add / edit / delete / enable; fields from the platform module, secrets write-only ("set" / "not set"), "test connection" |
| **Log** | entries with status per account, links to the posts, retry / cancel / mark done |
| **Properties**, **Security**, **Undo**, **Ownership**, **Interfaces** | Zope standard |

All form handlers: POST only, CSRF token, permission checked.

---

## 9. Dependencies and versions

| Package | When | Why |
|---|---|---|
| `Zope` | always | `>= 6.0`, Python `>= 3.12` (decision 5); tested on Zope 6.4 / Python 3.14 |
| `websockets` | extra `[nostr]` | relay connections (Python has no WebSocket client); BSD licence, wheels for 3.12 to 3.14 |
| `coincurve` | extra `[coincurve]`, optional | faster, constant-time signatures through libsecp256k1. Not needed: the built-in signer works without it. On 2026-12-14 coincurve 21.0.0 had no Python 3.14 wheel and its source build failed (its build hook expects cffi's LICENSE outside `dist-info/licenses/`) |

X needs nothing beyond the standard library. `Products.SocialPublisher` without `[nostr]` installs only Zope as a
dependency; the Nostr section then says "install Products.SocialPublisher[nostr]". Recommended where it
installs: `Products.SocialPublisher[nostr,coincurve]`.

---

## 10. Security summary

- API methods are not URL-callable; ZMI handlers POST + CSRF only.
- Three own permissions, default Manager only.
- Secrets not properties, not readable by restricted code or the web, write-only in the ZMI.
- New objects start in dry run; a call can force a dry run but never force a real post.
- Monthly budget per account on paid platforms.
- No secrets in logs (Zope event log or the object's log); errors shortened.
- Replies from relays and APIs are treated as data.

---

## 11. Tests

- **Unit tests:** NIP-01 id and BIP-340 signature test vectors; bech32 round trip; X weighted length
  (Latin, accented letters, CJK, emoji, URLs); OAuth 1.0a against X's documented example.
- **Mock relay** and **mock X API** on 127.0.0.1: success, rejection, rate limit, timeout, 402, and a dropped
  connection after the request (→ `unknown`). Platform modules take their endpoints from settings, so tests
  point them at the mocks.
- **Zope functional tests:** adding the object, accounts of each platform (also two on one platform), the
  API from a Python Script and from DTML, all ZMI tabs, permissions (Anonymous gets nothing; a URL call to
  `post` is refused), dry run (nothing reaches the mocks), duplicate protection, a forced `ConflictError`
  retry (no second send), queue and back-off, a removed platform module (accounts skipped, no error).
- **Hostile-value test:** renders every ZMI page (Add, Compose, Accounts incl. action results, Log) with
  hostile values in every field that can come from outside: post text, link, account id and title, settings,
  relay URLs and replies, API error messages, imported relay lists (e.g. `<script>alert(1)</script>`,
  `"><img src=x onerror=alert(1)>`, `javascript:alert(1)` as a URL, quotes, `</textarea>`). It fails if any of them
  appears unescaped in the HTML or a `javascript:` URL appears in an `href`. Runs with every test run.
- No test ever posts to a real platform. Real posts are a manual step with test accounts.

---

## 12. Installation (README)

1. `pip install "Products.SocialPublisher[nostr]"` (without `[nostr]` if no Nostr accounts are needed), or
   add it to buildout's `eggs`. Restart Zope.
2. In the ZMI, inside the website: Add → Social Publisher (default id `social_publisher`).
3. Accounts tab: add accounts, enter keys, "Test connection".
4. Compose tab: a test post in dry run; check the Log.
5. Switch `dry_run` off. Grant `SocialPublisher: Post` to the roles or proxy roles the site's code uses.
6. Optional, for `queue(when=…)` and retries: a cron job calling a Python Script (proxy role Manager, View only
   for a role `SocialPublisherRunner`) that calls `process_queue`; a user with only that role. Zope 6 has no
   clock server. Written out in README "Queued posts" and tested (`test_readme_queue_runner`).

---

## 13. Development

Tests
run against the mocks only.

---

## 14. Phases

1. Product skeleton, object, properties, Accounts tab, permissions, log; Nostr and X modules; tests. (This document.)
2. Images: X media upload, Nostr via a Blossom/NIP-96 server.
3. Bluesky and Mastodon modules.
4. LinkedIn (tokens expire after 60 days: the Accounts tab shows the expiry and a re-authorise button)
   and Facebook (Pages only, Meta app review).

---

## 15. Decisions

1. **Names: decided 2026-12-14.** Package `Products.SocialPublisher`, type
   "Social Publisher" (`meta_type`), permissions `SocialPublisher: Post` / `View log` / `Manage accounts`,
   default id `social_publisher`. The package path and
   `meta_type` are written into the ZODB with every object, so they never change once released.
2. **Licence: decided 2026-12-14: ZPL 2.1** (Zope Public License, as Zope itself), "for now". `LICENSE`
   holds the ZPL 2.1 text; `pyproject.toml` `license = "ZPL-2.1"` and the classifier
   `License :: OSI Approved :: Zope Public License`. Author and copyright holder: **Hugo Ramos**.
   LICENSE.txt and COPYRIGHT.txt live in the package (shown in the About tab, facts in
   `about.py`). Third-party code: lib/bech32.py after the BIP-173 reference code (MIT, full notice in
   the file header and THIRD_PARTY_NOTICES.txt); lib/bip340.py after the BIP-340 reference code, used under
   **CC0 1.0** (its code is BSD-2-Clause, MIT or CC0 at the user's choice; CC0 chosen 2026-12-14). Can be changed for later versions while the author holds all copyright (section 16); released
   versions stay ZPL.
3. **Secrets: decided 2026-12-14: in the write-only Accounts tab**, as in section 4.2, not as properties.
4. **Dry run: decided 2026-12-14.** The product is generic: no environment variables or
   server-specific switches. One property `dry_run` per object (on for new objects): on = test the settings and
   the whole flow without posting; off = it posts (section 4.3).
5. **Versions: decided 2026-12-14: Zope 6 only, Python 3.12+.** `pyproject.toml`:
   `requires-python = ">=3.12"`, dependency `Zope >= 6.0` (`ZPublisher.zpublish` exists from 6.0 on,
   checked in the 6.0 and 6.4 eggs). Tested on Zope 6.4 / Python 3.14; classifiers for 3.12 to 3.14.
   Zope 5 support only if asked for later.
6. **Nostr relays: decided 2026-12-14: default list now, "Import my relays" button also now.**
   New accounts start with `wss://relay.damus.io`, `wss://nos.lol`, `wss://relay.primal.net` (editable);
   the NIP-65 import is in phase 1 (section 5.2). Platform modules can declare such account actions
   generically (section 5.1).
7. **Transactions: decided 2026-12-14: both.** `post()` commits before sending and returns the
   results (7.1); `queue()` adds to the caller's transaction and sends only after it committed (7.2).
8. **ZMI pages: decided 2026-12-14: DTML** (`DTMLFile`, `www/*.dtml`), with the hostile-value test.
   Rules for every page: each value from outside with `html_quote`; URLs in attributes also `url_quote`;
   values for JavaScript JSON-encoded; comments only as `dtml-comment`; tabs. No Page Templates in the
   product. Site developers use the API with any template language (it returns plain data).

9. **Nostr signing: decided 2026-12-14: built-in Python signer, coincurve when available.**
   `lib/bip340.py`: pure Python after the BIP-340 reference code (all 19 official vectors pass; about 80 ms
   per signature incl. the self-check, 30 ms per verification, on build); coincurve is used automatically when
   it imports. Not constant time without coincurve: README explains and recommends the `[coincurve]` extra.

---

## 16. Licence changes later

- Versions already released stay ZPL 2.1 for everyone who has them; a licence can't be withdrawn.
- New versions can be released under another licence as long as the author holds **all** the copyright.
- Contributions from other people stay theirs. Before accepting them: a short contributor agreement
  (contributors allow relicensing), or relicensing later needs every contributor's consent, or their code
  removed.
- ZPL 2.1 is GPL-compatible, so a move to GPL v3 later is legally simple; a move to MIT too.
- Don't move the repository into the Zope Foundation's GitHub organisation if the licence should stay
  The author's choice: that requires the Foundation's contributor agreement and its licence policy.

## 17. X with OAuth 2.0 (2026-12-14)

X disabled OAuth 1.0a for apps created on or after 2026-12-01 and retires it for all apps on 2027-03-31
(docs.x.com). The X module therefore uses OAuth 2.0 user context only (Authorization Code Flow with PKCE, S256,
confidential client with HTTP Basic at `POST /2/oauth2/token`, scopes `tweet.read tweet.write users.read
offline.access`); OAuth 1.0a and `lib/oauth1.py` were removed before any release.

- Platforms with `uses_authorization = True` get `tokens` next to settings and secrets, and implement
  `start_authorization`, `finish_authorization`, `needs_refresh`, `refresh_tokens`, `revoke_tokens`,
  `connection_status`. The core stores tokens in `_tokens` (OOBTree, schema 3) and pending connects in
  `_pending_auth` (state → account, user, time, PKCE verifier; 10 minutes; one use; same user only).
- ZMI: `manage_connectAccount` (POST + CSRF, redirects to X), `oauth_callback` (GET; the unguessable state
  bound to the user is the CSRF protection; no `manage` prefix so sites whose web server blocks `/manage*`
  still work), `manage_finishConnect` (paste the address; for callbacks the browser can't reach),
  `manage_disconnectAccount` (revokes). Callback URL = `absolute_url() + "/oauth_callback"`, shown on the card.
- Refresh: before sending, if the access token expires within 5 minutes. Done in an own connection and
  transaction that reads the latest tokens and commits at once, so a rotated refresh token is never lost when
  the request is retried after a conflict or fails later, and two requests don't refresh with the same token.
- Not documented by X (docs read 2026-12-14): refresh token lifetime, whether refresh tokens rotate (handled
  either way), whether http:// callbacks other than localhost are accepted.

## 18. Media, accounting, account renaming (2026-12-14)

Wanted: Compose with accounts on top, yyyy/mm/dd queue date, image/video field (both web addresses and
uploads; images and video now), renaming account ids, deleting log entries, an Accounting tab.

- Media sources (lib/media.py): https:// addresses (downloaded only from public addresses: every resolved IP must
  be global; up to 3 redirects, each checked), uploads and API bytes (ZODB blobs in `_media`, schema 5; freed with
  the log entry), Zope Files/Images (their address when https://, else a stored copy). Spooled to disk above 1 MB.
- Platform interface: `media_support`, `check_media`, `upload_media` (network, no post; before the budget check,
  never in a dry run), `dry_media` (placeholders), `prepare(text, link, media=refs)`.
- X (docs.x.com read 2026-12-14): images via `POST /2/media/upload` (multipart `media`, `media_category`), GIFs over
  5 MB and videos via `/2/media/upload/initialize`, `/{id}/append` (4 MB pieces), `/{id}/finalize`, then
  `GET /2/media/upload?command=STATUS` until succeeded (5 minutes, then a temporary error). Scope `media` added:
  older connections must connect again. Alt text: `POST /2/media/metadata`, 0.005 USD each (pricing page), done in
  send() so the budget check comes first. At most 4 images (X's docs say 20; 4 is the long-standing limit).
- Nostr: address media linked in the content with NIP-92 imeta; uploads via Blossom BUD-02 `PUT /upload` with a
  kind 24242 authorization (t=upload, x=sha256, expiration +5 min), standard base64 first, base64url on 401.
- Accounting: `_ledger` (schema 4) records each paid send (done, or unknown = possibly charged), apart from the
  log; budget computed from it; built from the existing log on upgrade. Tab with totals per account, month, overall.
- Deleting log entries: permission `SocialPublisher: Manage log`; not while sending; the ledger stays.
- Renaming an account id rewrites accounts, secrets, tokens, pending connects, log entries and ledger rows.

## 19. Balance at the platform (2026-12-14)

Wanted: show the X balance on top of the Accounting tab; send nothing to X while it is below 1 USD (a
property); ready for other platforms.
- Platform interface: `balance_support` and `balance()` → `{"total", "currency", "parts", "grants"}` or None.
  X: `GET /2/usage/credits` (OAuth 2.0 user token or app bearer; total_balance = max(0, prepaid + free)).
- Core: property `min_balance_usd` (float, default 1.0, 0 = off). `_check_balance` runs before media upload and
  before every send and dry run; below the minimum → BudgetError (failed, not retried automatically); a failed
  balance request also stops the send (fails closed). `balances()` API (View log) for the Accounting tab.
- Forum posts reported `/2/usage/credits` answering 404 for some accounts; X's docs don't say whether the call
  is charged. Checked on a real account after building (see the commit message).

## 20. Showing stored keys (2026-12-14)

Wanted: an eye button under the nsec (and every other hidden field) to check the stored value. Changes the
earlier write-only decision (section 4.2, decision 3) for people with *Manage accounts*:
- `manage_revealSecret(account_id, field_id)`: POST with the form token only, fields marked secret only, JSON,
  `Cache-Control: no-store`; event log line "hidden field F of account A shown to U" (never the value).
- The value is never in the page: fetched by the eye button, cleared again by Hide. Tokens (X) stay hidden.

## 21. Post limit per account (2026-12-14)

Wanted: ask each platform for the account's own character limit, show it next to each account on Compose,
count only the ticked accounts (e.g. X Premium allows longer posts).
- Platform interface: `account_max_length()` (stored data only, no network) and `limit_note()`; `check()` uses it.
- X: docs.x.com (read 2026-12-14): POST /2/tweets text "At most 280 characters unless the account has X Premium";
  GET /2/users/me `user.fields=subscription_type` ("Basic, Premium, PremiumPlus or None"). The lookup costs a
  User read (0.010 USD per the pricing page), so it is made only at Connect and Test connection, never per page.
  The docs give no long-post maximum: setting `long_post_length` (default 25000, X's announced figure).
- Compose: "max N characters (note)" after each account; the counter ignores unticked accounts.

## 22. Compose drafts on the server (2026-12-14)

Wanted: a draft per user stored on the server, so it follows the user across computers.
- `_drafts` OOBTree (schema 6), key = user folder path + ":" + user id. Fields: text, link, when, accounts,
  media_urls, media_alt, files (attached stored files: key, filename, content_type, size, sha256), saved_ts.
- `manage_saveDraft` (Post permission, POST + form token, JSON): autosave 2 s after the last change; unchanged
  drafts are not written again. Check / Post now / Queue save the draft and attach newly chosen files (blobs in
  `_media`). `manage_discardDraft` deletes it.
- Cleared after a real post (any result done, sending, unknown or queued) or queue; kept after a dry run.
- Files can be shared by a draft and log entries (a dry run, then the real post): a blob is deleted only when no
  draft and no other entry uses it. Account renames update drafts.

## 23. Telegram, LinkedIn, Facebook Page, Instagram (2026-12-14)

Docs read 2026-12-14 (Telegram Bot API; Microsoft Learn LinkedIn Posts/Images/Videos API; Meta Graph API v27.0,
Pages API, Instagram content publishing). Threads was not built (not needed so far).

- **Telegram** (`platforms/telegram.py`): bot token + chat. No upload without posting, so the class sets
	`media_at_send = True`: `_deliver` rebuilds the entry's `MediaSource`s and calls `send(payload, media=…)`.
	One file: sendPhoto/sendVideo/sendAnimation with the text as caption (≤ 1024); 2–10: sendMediaGroup
	(`attach://`); a longer text follows as a second message, and if that fails the result is "unknown" (the media is
	already out). 429 carries `retry_after`.
- **LinkedIn** (`platforms/linkedin.py`): member posts only (`w_member_social`); company pages need the Community
	Management API. Confidential OAuth client, no refresh tokens for self-serve apps: tokens last 60 days, the status
	and the Compose limit note warn 7 days before, `validate()` refuses after expiry. Commentary escaped in the
	"little" format (`#word` kept as hashtag). Images via initializeUpload + PUT; videos in 4 MB parts, finalizeUpload
	with the ETags, then waiting for AVAILABLE. `Linkedin-Version` is a setting (versions are retired after a year).
	The 3,000-character limit is LinkedIn's UI limit; the API docs state none.
- **Meta** (`platforms/meta.py`): one base class (`Meta`) for the app, Facebook Login (code → short token →
	long-lived user token → `/me/accounts` with Page tokens, which then do not expire), Page choice and Graph errors
	(190 → reconnect, 4/17/32/613 → rate limit). `Facebook` posts to `/feed` and `/photos` (multipart, media at send;
	several photos unpublished first, then `attached_media`), video to graph-video `/videos`. `Instagram` creates
	containers from public URLs, polls `status_code`, then `media_publish`; carousel children first.
- **Temporary public file addresses**: Instagram (and any later platform that downloads media) gets
	`MediaSource.info["public_url"]`: the address itself for web files, or `media_file?k=&e=&s=` for stored files,
	signed with HMAC-SHA256 under `_csrf_key` over key and expiry, valid `TEMP_MEDIA_TTL` (1 h). `media_file` is
	public (GET only), compares the signature in constant time, answers 404 for anything wrong or expired, and sends
	`Cache-Control: private, no-store` and nosniff. Base address: the property `public_address`, else
	`absolute_url()`; only https addresses are given out (Meta cannot reach http or private hosts anyway).

## 24. Bluesky (2026-12-14)

`platforms/bluesky.py`, AT Protocol over plain XRPC (no SDK, no new package). App password only (the account
password is refused by its form), one `createSession` per delivery: nothing to store, no Connect button; later
calls go to the PDS named in the session's DID document. Text is counted in graphemes (stdlib approximation of
extended grapheme clusters: marks, ZWJ sequences, skin tones, flags). Links, tags and mentions are sent as facets
with UTF-8 byte offsets; mentions are resolved with `com.atproto.identity.resolveHandle` at send time and stay
plain text when unknown. Images: `uploadBlob` (≤ 1,000,000 bytes, ≤ 4) in `upload_media`. Link card at send time:
the page is fetched only from public addresses (`lib.media.check_public_url`, 512 KB, 3 redirects) and its
og:image uploaded as the thumbnail; any failure just leaves the card out. Videos (separate video service with
service auth) are not done.

## 25. Files Instagram downloads (2026-12-14)

The core gives every platform `public_base` (the object's https address or "") and `public_file(data, type)`.
Instagram uses a source's own address when it is a JPEG or a video on https; otherwise it converts images to JPEG
(`lib.media.to_jpeg`, Pillow, optional extra `images`) and registers the bytes in a process-local temporary store
(`lib.media.register_temp`, files in a private temp folder, purged after `TEMP_MEDIA_TTL`). `media_file` serves only
that store, so a file is reachable before the posting request commits, and nothing derived is written to the ZODB.
A Zope restart forgets the files: Instagram fetches within seconds of the request, so this only matters for a send
that is interrupted by a restart (it then fails and can be retried).

## 26. Security review (2026-12-15)

- **The same post at the same time.** `post()` and `queue()` write the post's fingerprint to `_claims`. Two transactions writing the same key can't
  both commit; Zope repeats the second request, which then finds the first one's entry. `post()` commits this, with the results marked
  `sending`, before it prepares anything, because uploads can take minutes.
- **Results are stored at once.** After sending, the entry and its cost are committed, again after a conflict. A conflict before sending is
  repeated only if no other process has worked on the entry.
- **Interrupted posts.** `sending` without a payload means that nothing was posted: failed after an hour. With a payload the outcome is unknown,
  and its cost counts as possibly charged.
- **Copies** lose keys, tokens, drafts and waiting posts (subscriber for `IObjectClonedEvent`, so also inside copied folders): the person who
  copies may have more rights at the destination than at the source, and single-use tokens work in one place only.
- **Published pages** take no values from their address; the pages for form handlers are built by private `_show_` methods.
- **Downloads** connect to the addresses that were checked (`lib.media.open_public`), so a second DNS answer has no effect.
- **Tokens** are renewed under a lock per account, within one process.

## 27. Copying between servers (2026-12-16)

A handler for Products.ZInSync (`zinsync.py`, entry point `zinsync.types`; imported only by ZInSync). Nothing that lets an object post is ever read for a copy: `_secrets` and `_tokens`
stay out of it. Accounts travel without `enabled`, and the destination keeps its own switch, unless the platform of the account changed. Changing an object needs *Manage accounts*,
as in the ZMI: whoever changes an account's settings decides where its keys are sent.
