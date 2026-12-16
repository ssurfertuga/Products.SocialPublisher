# Changes

## 1.0.0 (2026-12)

First final version.

- Works with Products.ZInSync, which compares and copies objects between Zope servers: the settings and the list of accounts are copied. Keys, connections, dry run, the public address,
  log, accounting, drafts and media stay on each server, and an account that is new there starts switched off.

## 1.0.0rc4 (2026-12)

First public release.

- Security: a copy of the object, also inside a copied folder, has no keys or connections and starts in dry run. Moving it needs *Manage accounts*.
- Security: media and link cards are fetched from exactly the address that was checked, with a limit on time; more kinds of non-public addresses
  are refused.
- Security: links to the Compose and Accounts pages can no longer fill in a post, propose settings or show a message.
- Security: someone who may post but not see the log no longer gets to see it after an action on an entry.
- Security: a mistyped Telegram bot token is refused before it can appear in an error message.
- The same post made twice at the same moment is sent once.
- The result and the cost of a post are stored right after sending, also when the database reports a conflict or the request fails later.
- A post interrupted while its files were being uploaded is marked as failed, not as unknown: nothing was posted.
- Single-use tokens (X) are renewed only once when several requests need them at the same time.
- A download that breaks off is refused instead of being posted incomplete.
- The tab with version, licence and credits is called About.

## 1.0.0rc3 and earlier

Not released publicly.
