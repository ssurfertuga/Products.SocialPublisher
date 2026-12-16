# Products.SocialPublisher

A Zope product for posting to social platforms from a website: **Nostr, X, Bluesky, Telegram, LinkedIn, Facebook Pages and Instagram**. You add
a **Social Publisher** object to the site and enter your accounts. Then you post by hand in the ZMI, or the site's own code posts through
the object's methods, for example when an article is published.

- Text, links, images and video, sent now or queued for later.
- A log of every post with its result on each platform, protection against posting twice, and retries.
- For X, which charges per post: estimated costs, a monthly budget and the balance.
- Any number of accounts, several per platform; each website can have its own object. Other packages can add platforms.
- A new object starts in **dry run**: everything is checked and prepared, nothing is posted until you switch dry run off.

**It depends on the platforms:** X, Meta and LinkedIn change their rules, prices and interfaces, sometimes at
short notice, and posting to them can stop working until this product is updated. You need your own developer app for X, LinkedIn, Facebook and
Instagram; Nostr, Bluesky and Telegram need none.

## Requirements

- Zope 6.0 or later, Python 3.12 or later. Tested with Zope 6.0 and 6.4 on Python 3.14.
- Outgoing HTTPS from the Zope server; for Nostr also WebSocket over TLS (`wss://`).
- For Nostr: `websockets` 15 or later (extra `nostr`). Optional: `coincurve` 21 or later (extra `coincurve`), which signs with libsecp256k1.
  Without it a signer written in Python is used: correct, but slower and not hardened against someone who can measure the server's timing.
- For Instagram images that are not JPEG or have an unsuitable shape: Pillow 12 or later (extra `images`).

## Installing

With zc.buildout, add the product to the eggs of your Zope instance and pin the versions:

```ini
[instance]
eggs =
	…
	Products.SocialPublisher[nostr,images]

[versions]
Products.SocialPublisher = 1.0.0
websockets = 17.4
```

With pip, in Zope's virtual environment: `pip install "Products.SocialPublisher[nostr,images]"`. Leave out the extras you don't need.

Restart Zope and check the event log: the product logs a warning if a platform module can't be loaded.

## Setting it up

1. In the ZMI, open the website's folder: **Add → Social Publisher**. The default id is `social_publisher`;
   keep it unless you need several objects in one site.
2. **Accounts** tab: choose a platform, give the account an id (lowercase letters, digits, `_` and `-`,
   e.g. `company_x`) and a title, then fill in its settings (below) and **Save**.
3. Click **Test connection**. It logs in or connects without posting.
4. **Compose** tab: write a test post and click **Post now**. In dry run nothing is sent; the **Log** shows
   the result per account, with the prepared post (for Nostr the signed event) and, for X, the estimated cost.
5. When it looks right: **Properties** tab, untick `dry_run`, **Save Changes**. From now on posts are real.
6. Give your site's code the right to post (see "Permissions") and, if you queue posts for later, set up the
   queue runner (see "Queued posts").

### Nostr accounts

| Setting | What to enter |
|---|---|
| Private key (nsec) | The account's `nsec1…` key (64 hex characters also work). Best a key made for the website, not your personal one. |
| Relays | One `wss://` address per line. New accounts start with relay.damus.io, nos.lol, relay.primal.net, relay.snort.social and nostr.mom. |
| Minimum relays that must accept a post | A post counts as done when this many relays accept it (default 2). |
| Relays asked for your relay list | Used only by **Import my relays from the network**. |
| Link to posts | Where the Log's "open" links point (default `https://njump.me/`). |
| Link to the profile | The account's npub is added to it for the "View profile" link (default `https://npub.world/`). |

**Import my relays from the network** reads the account's published relay list (NIP-65), checks its
signature and shows the relays it found next to the current ones; nothing changes until you click
**Replace** or **Add the missing ones**.

### X accounts

X's API is paid per use: you need a developer account at X with credits and an app. The account is connected
with **OAuth 2.0**: you click **Connect to X**, authorize the app on X's page, and X sends your browser back
to the Social Publisher. (Apps created at X since 1 December 2026 have no OAuth 1.0a, and X retires it for all
apps on 31 March 2027; the Consumer Key, Consumer Key Secret and Bearer Token are not used.)

1. In the app's **Authentication settings** at X:
	- Type of app: **Web app, automated app or bot** (confidential client).
	- Callback URI / redirect URL: the **Callback URL** shown on the account's card in the Accounts tab, exactly
	  (e.g. `https://example.org/social_publisher/oauth_callback`). It is built from the address you use for
	  the ZMI, so open the ZMI under that same address when you connect.
	- Website URL: your site. App permissions: Read and write (X ignores it for OAuth 2.0 apps; the product
	  asks for the scopes `tweet.read tweet.write users.read offline.access media` when you connect, and refuses a
	  connection that lacks any of them).
2. Copy the app's **OAuth 2.0 Client ID and Client Secret** (keys page) into the account and **Save**.
3. Log in to X as the account that should post, then click **Connect to X** and **Authorize app**. The card
   then shows "connected as @name".

If X does not accept the Callback URL shown (for example because it is not `https://`), register another
address at X and enter the same in the account's **Callback URL (only if different)**. If your browser cannot
open the address X sends it back to, open "The browser did not come back here after authorizing?" on the card
and paste the address the browser shows; do it at once, X's code is valid for about 30 seconds.

The access token X issues is valid for about two hours; the product renews it before posting, with the
refresh token, and saves the new one at once. If X refuses the renewal (access revoked at X, app changed), the
Log says so: click **Connect again**. **Disconnect** forgets the tokens and revokes them at X.

| Setting | What to enter |
|---|---|
| Client ID, Client Secret | From the app's keys page at X (OAuth 2.0). |
| Longest post with X Premium | 25000 (advanced). X allows posts over 280 characters for accounts with X Premium; the product learns the account's subscription when you Connect or click **Test connection** (an X user lookup, about 0.01 USD). |
| Price of an image description | Each alt text is a paid X request (default 0.005 USD). |
| Price of a post / of a post with a link | Used for the estimate and the budget. Update them if X changes its prices. |
| Monthly budget | In USD; 0 = no limit. When a post would pass the budget for the calendar month (UTC), it is not sent and the Log says why. |

X counts text the way X does: links count as 23 characters, most CJK characters and emoji as 2, maximum 280.
**Check** on the Compose tab shows the count.

### LinkedIn accounts

Posts go to your own LinkedIn profile (personal member posts). Company pages need LinkedIn's Community
Management API approval and are not supported yet.

1. At [linkedin.com/developers](https://www.linkedin.com/developers/apps) create an app (it must be linked to a
   LinkedIn Page; any page you admin will do). On **Products**, add **Share on LinkedIn** and **Sign In with
   LinkedIn using OpenID Connect** (both self-serve).
2. **Auth** tab: copy the **Client ID** and **Client Secret** into the account and **Save**; under **Authorized
   redirect URLs** add the callback URL shown on the account's card (an `https://` address; use the Callback URL
   setting and the paste box as for X when the ZMI runs on plain http).
3. Click **Connect**, sign in and allow. The card shows "connected as … until yyyy/mm/dd".

LinkedIn gives self-serve apps no refresh tokens: a connection lasts **60 days**. The card and Compose warn a
week before; click **Connect again** (no new consent while you are logged in to LinkedIn). Limits: 3,000
characters; up to 20 images (JPG, PNG, GIF) or one MP4 video (up to 500 MB) per post; `#word` stays a hashtag,
other special characters are escaped as LinkedIn requires. Free: no cost per post. The advanced setting **API
version** (`Linkedin-Version`, YYYYMM) must be raised when LinkedIn retires a version (about a year).

### Facebook Page and Instagram accounts

Both use one Meta app and Facebook Login. Meta cannot post to personal Facebook profiles or personal Instagram
accounts: a **Facebook Page** you manage, and an **Instagram professional account** (Business or Creator) linked
to that Page.

1. At [developers.facebook.com](https://developers.facebook.com/apps) create an app (type Business) and add
   **Facebook Login for Business** (or Facebook Login). Under its settings add the account's callback URL to
   **Valid OAuth Redirect URIs** (https only; use the Callback URL setting and the paste box as for X when the
   ZMI runs on plain http).
2. While the app is in **development mode**, only people with a role in the app (you as admin) can connect, which
   is all you need for your own Page and Instagram. Other people's Pages need Meta's App Review.
3. In the account: **App ID**, **App secret** (App settings → Basic), **Save**, **Connect**; allow the Page (and
   its Instagram account). If you manage several Pages, enter the one to use in **Facebook Page**.
4. Instagram: link the Instagram professional account to the Page (Page settings → Linked accounts) before
   connecting.

If the app uses **Facebook Login for Business** (Meta's newer dashboards), create a **configuration** there
(token type: User access token; assets: your Page, and its Instagram account; permissions as in the table below)
and enter its ID in **Login configuration ID**. Facebook then asks for exactly the configuration's permissions;
missing ones are reported after Connect.

The connection keeps the Page's token, which does not expire while the Facebook user keeps access to the Page.

| | Facebook Page | Instagram |
|---|---|---|
| Permissions asked | pages_show_list, pages_read_engagement, pages_manage_posts | pages_show_list, pages_read_engagement, instagram_basic, instagram_content_publish |
| Text | up to 63,206 characters; link with preview | caption up to 2,200 characters; links are not clickable |
| Media | photos (several in one post) or one video, uploaded directly | needs at least one image or video: JPEG images, MP4/MOV videos (a single video becomes a Reel), up to 10 in a carousel |
| Limits | Page rate limits | 100 posts per 24 hours |

**Personal Facebook profiles** cannot be posted to by any app (Meta removed that in 2018). For them, Compose has
**Share on Facebook (your profile)** and each Log entry with a link has **Share on Facebook**: they open
Facebook's share dialog with the link filled in; Facebook does not accept a text from outside, so Compose copies
the text to the clipboard (on https pages only) for you to paste. You click Post there yourself; nothing is
logged.

**Instagram downloads the files itself** and takes images only as JPEG, and only between 4:5 (portrait) and 1.91:1
(landscape) wide; other shapes fail with error 36003. An image outside that range is padded to it (bars in the
average colour of the image's edge; nothing is cut off) and sent as a JPEG. A JPEG given by web address whose shape
fits is passed on as it is. Everything else (an uploaded file, or a PNG, WebP or GIF image, which is converted to JPEG with Pillow first:
transparency on a light background, at most 2160 px and 8 MB) is offered to Instagram at a secret address of the
object, `…/media_file?k=…&e=…&s=…`, valid for one hour (HMAC-signed; any other request gets 404). These files are
kept only in the Zope process's temporary folder, never in the ZODB. Set the property **public_address** to the
object's public https address (e.g. `https://www.example.org/social_publisher`) when Zope does not know it itself;
without a public https address only JPEGs and videos given by web address work for Instagram.

### Bluesky accounts

1. In Bluesky: **Settings → Privacy and security → App passwords → Add App Password**, any name (e.g.
   Website); leave "Allow access to your direct messages" off. Copy the password (`xxxx-xxxx-xxxx-xxxx`):
   Bluesky shows it only once.
2. Add an account of type **Bluesky**: **Handle** (e.g. `yourname.bsky.social`), **App password**, optionally
   **Language of the posts** (`en`, `pt`), **Save**, **Test connection**.

Your account password is refused on purpose: an app password cannot change the account and can be revoked on its
own (Settings → App passwords → delete).

Limits: 300 characters (counted as Bluesky does: an emoji with skin tone or a flag is one), up to 4 images (JPEG,
PNG, WebP, GIF; at most 1,000,000 bytes each) with alt texts. Links, `#tags` and `@handles` in the text become
clickable (a mention of a handle that does not exist stays plain text). A link without images gets a **link card**
with the page's title, description and image, read from its Open Graph tags (public pages only; turn off with
**Show a card for the link**). Videos are not supported yet. Free: no cost.

### Telegram accounts

Posts go to a Telegram channel (or group) through a bot. Free, no app review.

1. In Telegram, talk to **@BotFather**: `/newbot`, choose a name and a username; it answers with the bot token.
2. Open the channel → Administrators → **Add admin** → your bot, with **Post messages** allowed.
3. Add an account of type **Telegram**: **Bot token**, **Channel or group** (`@channelname` for a public channel,
   or the numeric id such as `-1001234567890` of a private one), **Save**, then **Test connection**: it checks the
   token and that the bot may post there.

| Setting | Meaning |
|---|---|
| Bot token | From @BotFather. Hidden like other keys (eye button to show it). |
| Channel or group | `@channelname` or the numeric id. |
| Show a preview of the link | Telegram shows the link's preview card (default on). |
| Send without notification sound | Subscribers get a silent notification. |

Limits: text 4,096 characters; with images or a video the text becomes their caption (up to 1,024 characters,
a longer text follows as a second message); up to 10 photos and videos in one post (a GIF only on its own);
photos 10 MB, videos and GIFs 50 MB (bot limits). Telegram has no upload without posting, so files are sent with
the post itself. Links to posts: `https://t.me/<channel>/<message>` (private channels: `t.me/c/…`, for members).

### Keys and secrets

Keys are entered in the Accounts tab. The form shows only whether a key is set (and its last 4 characters for
long keys); the eye button **Show stored value** under a set key fetches it on request (users with *Manage
accounts* only; the event log records who looked at which key, never the key) and **Hide** removes it from the
page again. An empty field keeps the stored key; tick **clear** to remove it. Keys are not properties: they are
not visible in the Properties tab, through WebDAV, or to Python Scripts and DTML. The tokens of connected
accounts (X) are never shown at all.

They are stored **unencrypted in the ZODB**, like everything else in Zope. So they are in every copy of
`Data.fs`, every backup and **every `.zexp` export** of the website. Treat those files as secret, and change
the keys if one leaks.

## Permissions

| Permission | Default roles | Allows |
|---|---|---|
| `SocialPublisher: Post` | Manager | `post`, `queue`, `check`, `accounts`, `retry`, `cancel`, `markDone`, `process_queue`, the Compose tab |
| `SocialPublisher: View log` | Manager | `history`, `getEntry`, `spending`, the Log and Accounting tabs |
| `SocialPublisher: Manage log` | Manager | `deleteEntry`, the Log tab's **Delete entry** |
| `SocialPublisher: Manage accounts` | Manager | the Accounts tab |
| `Add Social Publisher objects` | Manager | adding the object |

Change them in the **Security** tab of the object or of a folder above it. The methods below can **never be
called by URL** (`…/social_publisher/post?text=…` gives 404), only from code. Code that posts gets the right
in one of two ways:

- the user running it has `SocialPublisher: Post` (e.g. through a site editor's role), or
- the Python Script or DTML Method has a **proxy role** that has it (its Proxy tab, e.g. Manager).

**Never let Anonymous reach a script that posts** unless you mean it: a public URL that posts can be called by
anyone, as often as they like (on X, at your cost). Protect such scripts with the View permission, or check
the request (a form with a captcha, a token) before posting.

## Posting from your site

The object is found by acquisition, so `context.social_publisher` works anywhere below the folder it is in.

A Python Script (proxy role Manager), e.g. called when an article is published:

```python
## Script (Python) "announce_article"
##parameters=article
##title=Announce a new article on the social accounts
entry = context.social_publisher.post(
	text=article.title + " #news",
	link=article.absolute_url(),
)
return entry["status"]
```

In a DTML Method (proxy role Manager):

```html
<dtml-call "social_publisher.queue('Our new opening hours', link='https://example.org/hours/')">
```

### Methods

| Method | What it does |
|---|---|
| `post(text, link=None, accounts=None, force=False, dry_run=False, media=None)` | Posts now and returns the log entry (below). **Commits the current transaction first** (see "Transactions"). |
| `queue(text, link=None, accounts=None, when=None, dry_run=False, media=None)` | Adds the post to the log and returns its entry id. Sent right after your transaction commits; not sent at all if it aborts. `when`: a `DateTime` or epoch seconds for a later time (needs the queue runner). |
| `check(text, link=None, accounts=None, media=None)` | No network. `{account_id: {"ok", "length", "max_length", "warnings"}}`. |
| `accounts()` | `[{"id", "title", "platform", "enabled", "default", "installed", "configured"}]`, never keys. |
| `availablePlatforms()` | Installed platform modules: `[{"id", "title", "max_length"}]`. |
| `isDryRun()` | True while the object is in dry run. |
| `history(limit=20, account=None, status=None)` | Log entries, newest first. Needs `SocialPublisher: View log`. |
| `getEntry(entry_id)` | One log entry. Needs `SocialPublisher: View log`. |
| `retry(entry_id, accounts=None)` | Sends failed or unknown results of an entry again, now. |
| `cancel(entry_id)` | Cancels results still queued. |
| `markDone(entry_id, account, remote_id="")` | For a result in state `unknown`, after you checked on the platform that the post exists. |
| `deleteEntry(entry_id)` | Deletes a log entry (not while it is being sent). Its paid sends stay in the accounting. Needs `SocialPublisher: Manage log`. |
| `spending(account=None, since=None)` | Paid sends from the accounting, newest first: `[{"date", "account", "platform", "text", "link", "url", "cost", "status", "entry_id"}]`. Needs `SocialPublisher: View log`. |
| `process_queue(limit=20)` | Sends due queued posts (see "Queued posts"). Commits the transaction. |

**Disabling several accounts at once** (Accounts tab): tick them in the list (the box in the header ticks all),
then **Disable selected** or **Enable selected**. A disabled account keeps its settings and keys, never posts, and
its tokens are not refreshed; a post still queued for it is marked failed ("disabled") instead of being sent. Use it
on every copy of the object except the one that posts (X refresh tokens are single-use).

**Renaming an account** (Accounts tab, **Rename id**) also renames it in the Log and the accounting; code that
names the old id must be changed.

**Accounting:** every send on a paid platform is recorded with its cost, estimated from the account's prices
(platforms do not report what they charged). The record is kept apart from the Log: deleting or trimming Log
entries does not change it, and the monthly budget is computed from it. Sends with an unknown result count as
possibly charged.

**Choosing accounts** (`accounts=`): `None` = all enabled accounts marked "used when no account is named";
a list of account ids, e.g. `["company_x", "company_nostr"]`; or `"platform:nostr"` = all enabled Nostr
accounts. An unknown or disabled account raises `ValueError` and nothing is posted. New accounts are not marked
"used when no account is named": tick it on the account's page to include it in `accounts=None`.

**Text and link:** the link is added on a new line after the text, unless the text already contains it.
Hashtags in a Nostr post are also added as tags.

**Images and video** (`media=`): one item or a list. An item is an `https://` address, a Zope File or Image of
the site, an uploaded file, or a dict with one of `url`, `object`, `upload`, `data` (bytes, with `filename` and
`content_type`) plus an optional `alt` (image description):

```python
context.social_publisher.post(
	text="Our new shop",
	media=[{"object": context.assets.images["shop.jpg"], "alt": "The shop front at night"}],
)
```

- X: up to 4 images (JPEG, PNG, WebP; 5 MB each), or 1 GIF (15 MB), or 1 video (MP4/MOV, 512 MB) per post. The
  product uploads the file to X (videos in pieces, then waits up to 5 minutes for X to process them). Each alt
  text is a paid X request (price setting, default 0.005 USD). Accounts connected before media support was added
  must click **Connect again** once (the connection needs X's `media` permission).
- Nostr: a file with an `https://` address (an address, or a Zope File/Image when the post is made through the
  public `https://` site) is linked as it is: its address goes on its own line in the note, with a NIP-92 `imeta`
  tag (type, sha256, size, alt). Other files (uploads) are first uploaded to a Blossom media server: enter one or
  more in the account's **Media servers (Blossom)**. New accounts start with blossom.primal.net, nostr.download
  and blossom.nostr.build (they accepted uploads from any key when checked on 2026-12-14; nostr.build takes files
  up to 20 MiB). Each server is asked first (BUD-06) whether it takes the file, so a large video is only sent to
  a server that accepts it.
- Addresses are downloaded only from the public internet (no private or local networks), at most
  `media_max_mb` MB (property, default 100). Uploaded files are stored with the post in the ZODB (blob storage)
  until its log entry is deleted or trimmed.
- In a dry run, addresses are downloaded to check them, but nothing is uploaded anywhere.
- Compose tab: images or video by web address (one per line), file upload (several files), and image
  descriptions (one line per file, addresses first). Chosen files are attached to your draft (see below) when you
  click Check, Post now or Queue; tick **remove** to take one off. Behind a web server, uploads are limited by its request
  size limit (e.g. nginx `client_max_body_size`, 1 MB by default).

**Balance at the platform:** for platforms with prepaid credits (X: `GET /2/usage/credits`), the balance is asked
before every send, also in a dry run. Below `min_balance_usd` (property, default 1.00 USD) the send fails with
"balance … below the minimum": nothing is posted or uploaded, and the entry can be retried from the Log after
adding credits. If the balance cannot be read, nothing is sent either (set `min_balance_usd` to 0 to post without
the check). The Accounting tab shows each balance on top; `balances()` returns them to scripts. This works next to
the monthly budget of each account, which counts the product's own estimates.

**Drafts:** the Compose tab saves what you write on the server, per user (two seconds after the last change,
and with every Check, Post now or Queue), so the draft is there when you come back from another tab or log in from
another computer: text, link, image addresses and descriptions, queue date, ticked accounts and attached files.
It is deleted when the message is posted or queued for real (a dry run keeps it), or with **Discard draft**.
Each user sees only their own draft.

**Dry run:** while the object is in dry run, every call is a dry run. `dry_run=True` makes one call a dry
run on a live object; no call can force a real post while the object is in dry run.

**Duplicates:** the same text, link and accounts within `duplicate_window` minutes (property, default 10;
0 = off) return the earlier entry instead of posting again. This protects against double clicks and
against Zope running a request again after a database conflict. `force=True` posts anyway: make it the last thing your code does, because
a conflict after it would make Zope run the request, and the post, again.

### The log entry

```python
{
	"id": 1797265581428590,           # entry id (int)
	"status": "done",                 # overall, see below
	"created": "2026-12-14T16:26:21Z",
	"when": "",                       # queued for, if any
	"user": "editor",
	"text": "…",
	"link": "…",
	"results": {
		"company_x": {
			"platform": "x",
			"status": "done",
			"remote_id": "1867…",
			"url": "https://x.com/company/status/1867…",
			"cost": 0.2,
			"attempts": 1,
			"sent_at": "2026-12-14T16:26:22Z",
			# when not posted: "error" (message), "error_type" (e.g. PermanentError, BudgetError, ConfigError)
		},
	},
}
```

| Status | Meaning |
|---|---|
| `done` | Posted (all accounts). |
| `partial` | Posted on some accounts, not on others. |
| `failed` | Not posted; `error` says why. A result marked `temporary` may work with `retry`. |
| `unknown` | The request was sent but no answer came back: the post may or may not exist. Check on the platform, then **It was posted** (Log tab) or `markDone`, or **Retry**. Never retried automatically, so nothing is posted twice. |
| `queued`, `sending` | Waiting to be sent, or being sent. |
| `cancelled` | Cancelled before it was sent. |
| `dry-run` | Checked and prepared only. |

### Transactions

Zope runs a request in one database transaction and may run it again after a conflict. A post cannot be
undone, so:

- `post()` saves its log entry and **commits the transaction before sending**: everything your code changed
  before calling it is committed too. Call it at the end of your work, not in the middle. The result is committed
  as well, right after sending: an error later in your code can't make the log forget a post that went out.
- `queue()` does not commit. The post is sent after your transaction commits, in its own connection; if your
  code fails and the transaction aborts, nothing is posted. Use it when the post must only go out if the rest
  of the work is saved (an order, an article).

## Queued posts

`queue()` without `when` sends right after the commit; nothing else to set up. For posts queued for a later
time, and to retry queued posts that failed for a passing reason (a relay down, an X rate limit: up to 5
attempts, waiting 1, 5, 15 and 60 minutes between them), something must call `process_queue()` regularly. It
cannot be called by URL, so:

1. In the site folder, **Security** tab: add the user-defined role `SocialPublisherRunner`.
2. Add a Python Script `run_social_queue` in the same folder as the object:

	```python
	## Script (Python) "run_social_queue"
	##parameters=
	##title=Send due queued social posts (called by cron)
	return "sent: %d" % context.social_publisher.process_queue()
	```

	Proxy tab: **Manager**. Security tab: for **View**, untick "Acquire" and tick only Manager and
	`SocialPublisherRunner`.
3. In the site's `acl_users`, add a user (e.g. `queue_runner`) with a long random password and only the role
   `SocialPublisherRunner`.
4. A cron job on a machine that can reach the site, every 5 minutes:

	```sh
	*/5 * * * * curl -fsS --netrc-file ~/.netrc-queue https://example.org/run_social_queue > /dev/null
	```

	with the user's login in `~/.netrc-queue` (mode 600):
	`machine example.org login queue_runner password …`.

The Compose tab tells you when the queue runner has not run in the last hour. In dry run `process_queue`
sends nothing.

## Settings (Properties tab)

| Property | Default | Meaning |
|---|---|---|
| `dry_run` | on | Nothing is posted while on. |
| `duplicate_window` | 10 | Minutes in which the same post is not posted again (0 = off). |
| `timeout` | 10 | Seconds to wait for a platform or relay. |
| `log_size` | 1000 | Entries kept in the log; older finished entries are removed. |
| `media_max_mb` | 100 | Largest image or video, in MB, that is uploaded or downloaded. |
| `min_balance_usd` | 1.0 | Nothing is sent to a platform with prepaid credits (X) while its balance there is below this (USD). 0 = no check. |
| `public_address` | empty | The object's public https address, from which Instagram downloads uploaded files. Empty: the object's own address when it is https. |

## Moving, upgrading, uninstalling

- **Export / import:** a `.zexp` with a Social Publisher can only be imported where the product is installed.
  It contains the accounts **and their keys** (see "Keys and secrets"). If the target is a test copy of the
  site, switch `dry_run` on before exporting, so the copy cannot post.
- **Copying** the object, or a folder that contains it: the copy keeps the settings but **no keys and no connections**, starts in dry run, and
  posts that were waiting are cancelled in it. Enter the keys again. Moving (cut and paste) keeps everything and needs *Manage accounts*.
- **Between servers** with [Products.ZInSync](https://github.com/ssurfertuga/Products.ZInSync) (1.0.0 or newer): the settings and the list of accounts are compared and copied. Keys,
  connections, `dry_run`, `public_address`, log, accounting, drafts and media stay on each server. A new copy is in dry run; a new account, or one whose platform changed, is switched
  off until you enter its keys and enable it. An account deleted at the source disappears at the destination too, but its keys stay stored there so that the copy can be undone: to
  remove them for good, delete the account in the *Accounts* tab of that server first.
- **Upgrading:** install the new version and restart. Objects are brought up to date the first time they are
  used; no migration step.
- **Uninstalling:** first delete every Social Publisher object, then remove the product from buildout and
  restart. If you remove the product first, the objects stay in the database as broken objects.

## Adding a platform

A platform is a class derived from `Products.SocialPublisher.platforms.base.Platform`: its `fields` (settings
and secrets, shown in the Accounts tab), `validate`, `check`, `prepare`, `send`, and optionally
`test_connection`, `estimate_cost` and `actions`. Errors are the classes in `base.py`: `TemporaryError` (try
again later), `PermanentError`, `ConfigError`, `BudgetError`, and `UnknownOutcomeError` when the request may
have been posted. Set `safe_to_resend = True` only if sending the same prepared payload twice can never
create two posts.

Set `max_length` and return the platform's own count from `check(text, link)` (`length`, `max_length`): the
Compose counter calls `check` for every ticked account as you type, so a new platform's limit and counting rules
apply there at once. When the limit depends on the account, override `account_max_length()` (from stored data,
no network; learn it at connect or in `test_connection`, which may return updated `tokens`) and `limit_note()`. Optional: `balance_support` with `balance()` (prepaid credits, see Balance at the
platform), `media_support` with `check_media`/`upload_media`/`dry_media`, `profile_url()`.

A separate package registers its class under the entry point group `Products.SocialPublisher.platforms`:

```toml
[project.entry-points."Products.SocialPublisher.platforms"]
example = "my_package.example:Example"
```

The built-in modules (`platforms/nostr.py`, `platforms/x.py`) are complete examples. A module that fails to
import is listed in the Accounts tab and logged; it does not stop the product.

## Security

- The methods can't be called by URL. The ZMI forms accept only POST with a form token, and pages take no texts or settings from their address.
- Keys are shown in the ZMI only on request (eye button, *Manage accounts*, logged) and can't be read from Python Scripts or DTML. Over plain
  HTTP they cross the network in clear text, as the ZMI password does: use HTTPS.
- Keys are stored unencrypted in the ZODB, so they are in every backup and every export. See "Keys and secrets".
- Whoever may post can spend your credit at X, up to the budget you set. Whoever may manage the accounts can read the keys.
- Images, videos and link cards are fetched only from public internet addresses, with limits on size and time.
- Nostr: only `wss://` relays (plain `ws://` only to the local machine, for testing); relay lists imported from the network are accepted only
  with a valid signature.
- The temporary files for Instagram are kept by one Zope process. With several Zope processes behind a load balancer, Instagram's download must
  reach the process that is posting; otherwise give JPEGs by web address.
- With several Zope processes on one database, let only one of them run the queue: two can't send the same post, but they can renew the same
  single-use token.

## Reporting a problem

Open an issue at <https://github.com/ssurfertuga/Products.SocialPublisher/issues>. Say which platform it is about, what you did, what you expected
and what happened, with the version from the About tab, the error shown in the Log tab and the lines of the Zope event log at that time. Check
what you send: a log can contain names and texts of your site.

**Never send** keys, tokens or an export (`.zexp`) of a Social Publisher object: the export contains the keys. Report security problems
privately, with *Report a vulnerability* at <https://github.com/ssurfertuga/Products.SocialPublisher/security>, not as an issue.

## Licence

[Zope Public License (ZPL) 2.1](https://github.com/ssurfertuga/Products.SocialPublisher/blob/main/src/Products/SocialPublisher/LICENSE.txt).
Work by others is listed in
[THIRD_PARTY_NOTICES.txt](https://github.com/ssurfertuga/Products.SocialPublisher/blob/main/src/Products/SocialPublisher/THIRD_PARTY_NOTICES.txt).

Not affiliated with or endorsed by any of the platforms. Their names are trademarks of their owners and are used only to say what the product
posts to.
