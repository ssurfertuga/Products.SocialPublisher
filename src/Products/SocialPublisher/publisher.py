"""The Social Publisher object (DESIGN.md, sections 3, 4, 6 and 7).

The only persistent class of the product. Its module path, class name and meta_type never change once
released. Everything stored on it is plain data or BTrees (section 3). The ZMI pages and their form
handlers are in zmi.py (a mixin; only this class's path is stored in the ZODB).
"""

import copy
import hashlib
import hmac
import logging
import secrets
import threading
import time
from datetime import datetime
from datetime import timezone
from urllib.parse import urlsplit

import transaction
from AccessControl import getSecurityManager
from AccessControl.class_init import InitializeClass
from AccessControl.Permissions import view_management_screens
from AccessControl.SecurityInfo import ClassSecurityInfo
from App.special_dtml import DTMLFile
from BTrees.LOBTree import LOBTree
from BTrees.OOBTree import OOBTree
from ZODB.POSException import ConflictError
from ZODB.blob import Blob
from OFS.PropertyManager import PropertyManager
from OFS.SimpleItem import SimpleItem
from ZPublisher import zpublish

from Products.SocialPublisher import permissions
from Products.SocialPublisher import registry
from Products.SocialPublisher.lib import media as media_lib
from Products.SocialPublisher.lib.media import MediaError
from Products.SocialPublisher.lib.media import MediaSource
from Products.SocialPublisher.lib.media import guess_type
from Products.SocialPublisher.platforms.base import BudgetError
from Products.SocialPublisher.platforms.base import ConfigError
from Products.SocialPublisher.platforms.base import PermanentError
from Products.SocialPublisher.platforms.base import PlatformError
from Products.SocialPublisher.platforms.base import TemporaryError
from Products.SocialPublisher.platforms.base import UnknownOutcomeError
from Products.SocialPublisher.zmi import ZMIMixin

LOG = logging.getLogger("Products.SocialPublisher")

SCHEMA_VERSION = 7                              # 2: _csrf_key; 3: _tokens, _pending_auth; 4: _ledger; 5: _media; 6: _drafts; 7: _claims
TEMP_MEDIA_TTL = 3600                           # seconds a temporary public file address is valid
AUTH_PENDING_MAX = 600                          # seconds a started "Connect" may take
DEFAULT_ID = "social_publisher"
BACKOFF = (60, 300, 900, 3600, 14400)          # seconds between retries of a queued post
STALE_SENDING = 600                             # a result still "sending" after this is looked at again
STALE_PREPARING = 3600                          # the same while files are still being uploaded (nothing was posted yet)
SAVE_ATTEMPTS = 10                              # tries to store the result of a real post against write conflicts
OPEN_STATES = ("queued", "sending", "unknown")  # never trimmed from the log

_refresh_locks = {}                             # (database, object, account) -> lock: one refresh of a token at a time
_refresh_guard = threading.Lock()


def _refresh_lock(*key):
	with _refresh_guard:
		return _refresh_locks.setdefault(key, threading.Lock())


manage_addSocialPublisherForm = DTMLFile("www/add", globals())
manage_addSocialPublisherForm.__name__ = "manage_addSocialPublisherForm"


@zpublish(methods="POST")
def manage_addSocialPublisher(self, id=DEFAULT_ID, title="", REQUEST=None):
	"""Add a Social Publisher. A new object starts in dry run."""
	obj = SocialPublisher(id.strip() or DEFAULT_ID, title)
	self._setObject(obj.getId(), obj)
	if REQUEST is not None:
		REQUEST.RESPONSE.redirect(self.absolute_url() + "/manage_main")


def iso(ts):
	"""ISO 8601 UTC text of an epoch time, or "" for None."""
	if not ts:
		return ""
	return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def file_chunks(stream, size=256 * 1024):
	"""Chunks of an uploaded file (ZPublisher FileUpload or any file object)."""
	if hasattr(stream, "seek"):
		stream.seek(0)
	while True:
		chunk = stream.read(size)
		if not chunk:
			return
		yield chunk


def zope_file_chunks(obj):
	"""Chunks of a Zope File or Image (data is bytes or a Pdata chain)."""
	data = obj.data
	if isinstance(data, bytes):
		yield data
		return
	while data is not None:
		yield data.data
		data = data.next


def blob_chunks(blob):
	"""A callable giving the chunks of a ZODB blob (read again for each fetch)."""
	def read():
		with blob.open("r") as stream:
			yield from file_chunks(stream)
	return read


def month_start(ts):
	moment = datetime.fromtimestamp(ts, timezone.utc)
	return datetime(moment.year, moment.month, 1, tzinfo=timezone.utc).timestamp()


class SocialPublisher(ZMIMixin, SimpleItem, PropertyManager):
	"""Posts to social platforms for the website it is placed in."""

	meta_type = "Social Publisher"
	zmi_icon = "fas fa-bullhorn"

	security = ClassSecurityInfo()

	# Zope's Properties tab shows "description" when the pointer rests on a property.
	_properties = (
		{"id": "title", "type": "string", "mode": "w",
			"description": "Name of this publisher in the ZMI. Shown in the ZMI only, never posted."},
		{"id": "dry_run", "type": "boolean", "mode": "w",
			"description": "When ticked, posts are only checked and logged, never sent. Untick to post for real: paid platforms (X) charge for every real post."},
		{"id": "duplicate_window", "type": "int", "mode": "w",
			"description": "Minutes in which the same post to the same accounts is not sent again. 0 = off. Protects against double clicks; post(force=True) posts anyway."},
		{"id": "timeout", "type": "int", "mode": "w",
			"description": "Seconds to wait for a platform or relay to answer. Media uploads wait at least 60 seconds."},
		{"id": "log_size", "type": "int", "mode": "w",
			"description": "Entries kept in the Log: older finished entries are removed above this number. Queued entries are never removed; the Accounting tab keeps its rows."},
		{"id": "media_max_mb", "type": "int", "mode": "w",
			"description": "Largest image or video, in MB, that is uploaded or downloaded. Platforms have their own limits too (X: images 5 MB, videos 512 MB)."},
		{"id": "min_balance_usd", "type": "float", "mode": "w",
			"description": "Nothing is sent to a platform with prepaid credits (X) while its balance there is below this amount in USD. The balance is asked before every send. 0 = no check."},
		{"id": "public_address", "type": "string", "mode": "w",
			"description": "Public https address of this object, e.g. https://example.org/social_publisher. Instagram downloads uploaded files from it (a secret link valid for one hour). Empty: the object's own address when it is https."},
	)

	title = ""
	dry_run = True
	duplicate_window = 10
	timeout = 10
	log_size = 1000
	media_max_mb = 100
	min_balance_usd = 1.0
	public_address = ""

	_schema_version = 0

	manage_options = (
		{"label": "Compose", "action": "manage_compose"},
		{"label": "Accounts", "action": "manage_accounts"},
		{"label": "Log", "action": "manage_log"},
		{"label": "Accounting", "action": "manage_accounting"},
	) + PropertyManager.manage_options + SimpleItem.manage_options + (
		{"label": "About", "action": "manage_credits"},
	)

	def __init__(self, id, title=""):
		self.id = id
		self.title = title or "Social Publisher"
		self._upgrade()

	# Storage and upgrades (section 3)

	security.declarePrivate("_upgrade")

	def _upgrade(self):
		"""Bring objects made by older versions up to date. Cheap when nothing is to do."""
		if self._schema_version >= SCHEMA_VERSION:
			return
		if "_accounts" not in self.__dict__:
			self._accounts = {}
		if "_secrets" not in self.__dict__:
			self._secrets = {}
		if "_entries" not in self.__dict__:
			self._entries = LOBTree()
		if "_csrf_key" not in self.__dict__:
			self._csrf_key = secrets.token_hex(32)
		if "_tokens" not in self.__dict__:
			self._tokens = OOBTree()        # account id -> tokens of a connected account (own BTree: few conflicts)
		if "_pending_auth" not in self.__dict__:
			self._pending_auth = OOBTree()  # state -> started "Connect" (account, user, time, private data)
		if "_media" not in self.__dict__:
			self._media = OOBTree()         # key -> uploaded file of a post: {"blob", "filename", "content_type", ...}
		if "_drafts" not in self.__dict__:
			self._drafts = OOBTree()        # user key -> the Compose draft of that user (follows them across computers)
		if "_claims" not in self.__dict__:
			self._claims = OOBTree()        # fingerprint of a post -> when it was made (see _claim)
		if "_ledger" not in self.__dict__:
			self._ledger = LOBTree()        # paid sends; never trimmed, not deleted with log entries
			for entry in self._entries.values():
				for aid, r in entry["results"].items():
					self._record_charge(entry, aid, r)
		self._schema_version = SCHEMA_VERSION

	# Copies

	def _canCopy(self, op=0):
		"""Moving the object takes its keys along: only for those who manage its accounts."""
		if op == 1 and not getSecurityManager().checkPermission(permissions.MANAGE_ACCOUNTS, self):
			return 0
		return super()._canCopy(op)

	def _clean_copy(self):
		"""A copy (also inside a copied folder) keeps the settings but no keys, connections, drafts or waiting posts,
		and starts in dry run: the one who copies may not be allowed to use the keys, single-use tokens work in one
		place only, and waiting posts would be sent twice."""
		self._upgrade()
		self.dry_run = True
		self._secrets = {}
		self._tokens = OOBTree()
		self._pending_auth = OOBTree()
		self._drafts = OOBTree()
		self._claims = OOBTree()
		self._csrf_key = secrets.token_hex(32)
		for key, entry in list(self._entries.items()):
			if any(r["status"] in ("queued", "sending") for r in entry["results"].values()):
				entry = copy.deepcopy(entry)
				for r in entry["results"].values():
					if r["status"] in ("queued", "sending"):
						r["status"] = "cancelled"
				self._save(entry)

	def _user(self):
		return getSecurityManager().getUser().getUserName()

	# Web access to the object itself: managers go to the ZMI, nobody else gets anything

	@security.protected(view_management_screens)
	def index_html(self, REQUEST=None):
		"""Redirect to the management screens."""
		if REQUEST is not None:
			REQUEST.RESPONSE.redirect(self.absolute_url() + "/manage_main")
		return ""

	# Accounts (stored as plain dicts; secrets apart)

	def _set_account(self, account_id, data):
		accounts = dict(self._accounts)
		accounts[account_id] = dict(data)
		self._accounts = accounts

	def _set_secrets(self, account_id, values):
		stored = dict(self._secrets)
		stored[account_id] = dict(values)
		self._secrets = stored

	def _make_platform(self, account_id):
		"""A fresh platform object for an account. Raises ConfigError if the account or its platform is missing."""
		self._upgrade()
		account = self._accounts.get(account_id)
		if account is None:
			raise ConfigError(f"no account {account_id}")
		cls = registry.get(account.get("platform"))
		if cls is None:
			raise ConfigError(f"platform {account.get('platform')} is not installed")
		platform = cls(
			account.get("settings", {}),
			self._secrets.get(account_id, {}),
			timeout=self.timeout,
			tokens=self._tokens.get(account_id),
		)
		platform.public_base = self._public_base()
		platform.public_file = self._public_file
		return platform

	def _fresh_tokens(self, account_id, platform):
		"""Refresh a connected account's tokens if they expire soon, and save them at once in an own transaction.

		Refresh tokens can be single-use: the new one must be stored even if the current request fails or is
		retried after a conflict. The own connection also sees tokens another request refreshed meanwhile.
		"""
		if not platform.uses_authorization or not platform.needs_refresh():
			return
		jar = self._p_jar
		if jar is None or self._p_oid is None:
			self._tokens[account_id] = platform.refresh_tokens()
			return
		with _refresh_lock(jar.db().database_name, self._p_oid, account_id):
			self._refresh_and_save(account_id, platform, jar.db())

	def _refresh_and_save(self, account_id, platform, db):
		manager = transaction.TransactionManager()
		conn = db.open(transaction_manager=manager)
		try:
			manager.begin()
			obj = conn.get(self._p_oid)
			obj._upgrade()
			platform.tokens = dict(obj._tokens.get(account_id) or platform.tokens)
			if not platform.needs_refresh():
				manager.abort()
				return
			new = platform.refresh_tokens()
			for attempt in range(5):
				try:
					obj._tokens[account_id] = new
					manager.commit()
					LOG.info("tokens of %s refreshed", account_id)
					return
				except ConflictError:
					manager.abort()
					manager.begin()
					obj = conn.get(self._p_oid)
			LOG.error("refreshed tokens of %s could not be saved: connect the account again", account_id)
			raise TemporaryError("the refreshed tokens could not be saved")
		finally:
			conn.close()

	def _resolve(self, accounts):
		"""Account ids to post to: None = the enabled default accounts; "platform:<id>" = all enabled accounts of a platform."""
		self._upgrade()
		if accounts is None:
			chosen = [aid for aid, a in sorted(self._accounts.items()) if a.get("enabled") and a.get("default")]
		else:
			if isinstance(accounts, str):
				accounts = [accounts]
			chosen = []
			for name in accounts:
				if name.startswith("platform:"):
					platform_id = name.split(":", 1)[1]
					found = [aid for aid, a in sorted(self._accounts.items())
						if a.get("enabled") and a.get("platform") == platform_id]
				else:
					found = [name]
				for aid in found:
					if aid not in chosen:
						chosen.append(aid)
		if not chosen:
			raise ValueError("no accounts to post to")
		for aid in chosen:
			account = self._accounts.get(aid)
			if account is None:
				raise ValueError(f"unknown account {aid}")
			if not account.get("enabled"):
				raise ValueError(f"account {aid} is disabled")
		return chosen

	# Log entries

	def _new_id(self):
		key = int(time.time() * 1_000_000)
		while key in self._entries:
			key += 1
		return key

	def _save(self, entry):
		entry["status"] = self._overall(entry)
		self._entries[entry["id"]] = copy.deepcopy(entry)

	def _overall(self, entry):
		states = [r["status"] for r in entry["results"].values()]
		if not states:
			return "failed"
		if all(s == "dry-run" for s in states):
			return "dry-run"
		if all(s == "cancelled" for s in states):
			return "cancelled"
		if any(s in ("queued", "sending") for s in states):
			return "queued" if all(s in ("queued", "sending", "cancelled") for s in states) else "partial"
		if all(s == "done" for s in states):
			return "done"
		if any(s == "done" for s in states):
			return "partial"
		if any(s == "unknown" for s in states):
			return "unknown"
		return "failed"

	def _public(self, entry):
		result = copy.deepcopy(entry)
		result["created"] = iso(entry.get("created_ts"))
		result["when"] = iso(entry.get("when_ts"))
		for r in result["results"].values():
			r["sent_at"] = iso(r.get("sent_ts"))
			r["next_try"] = iso(r.get("next_ts"))
		return result

	def _fingerprint(self, text, link, account_ids, media=()):
		media_ids = [m.get("url") or m.get("sha256") or "" for m in media]
		data = "\x00".join([text or "", link or ""] + sorted(account_ids) + ["media"] + media_ids)
		return hashlib.sha256(data.encode("utf-8")).hexdigest()

	# Media of posts (lib/media.py)

	def _max_media_bytes(self):
		return max(1, int(self.media_max_mb or 100)) * 1024 * 1024

	def _normalize_media(self, media, store):
		"""API media → descriptors stored with the entry. media: one item or a list; an item is an https:// address,
		a Zope File or Image, an uploaded file, or a dict {"url" | "object" | "upload" | "data", "alt", "filename",
		"content_type"}. store=False (check): nothing is written."""
		if media is None or media == "" or media == []:
			return []
		if not isinstance(media, (list, tuple)):
			media = [media]
		result = []
		for item in media:
			alt = ""
			filename = content_type = None
			if isinstance(item, dict) and item.get("stored"):
				stored = self._media.get(item["stored"])
				if stored is None:
					raise ValueError("an attached file of the draft no longer exists: attach it again")
				result.append({"kind": "stored", "key": item["stored"], "alt": str(item.get("alt") or "").strip()[:1000],
					"filename": stored["filename"], "content_type": stored["content_type"], "size": stored["size"],
					"sha256": stored["sha256"]})
				continue
			if isinstance(item, dict):
				alt = str(item.get("alt") or "").strip()[:1000]
				filename = item.get("filename")
				content_type = item.get("content_type")
				source = item.get("url") or item.get("object") or item.get("upload") or item.get("data")
			else:
				source = item
			if isinstance(source, str):
				url = source.strip()
				if not url.startswith("https://"):
					raise ValueError(f"media addresses must start with https://: {url[:100]}")
				name = urlsplit(url).path.rsplit("/", 1)[-1][:100]
				result.append({"kind": "url", "url": url, "alt": alt, "filename": name,
					"content_type": content_type or guess_type(name)})
				continue
			if hasattr(source, "absolute_url") and hasattr(source, "data") and not hasattr(source, "read"):
				url = source.absolute_url()
				content_type = content_type or getattr(source, "content_type", "") or guess_type(source.getId())
				if url.startswith("https://"):
					result.append({"kind": "url", "url": url, "alt": alt, "filename": source.getId(),
						"content_type": content_type})
					continue
				chunks = zope_file_chunks(source)
				filename = filename or source.getId()
			elif hasattr(source, "read"):
				filename = filename or getattr(source, "filename", "") or "upload"
				headers = getattr(source, "headers", None)
				content_type = content_type or (headers.get("content-type") if headers else "") or guess_type(filename)
				chunks = file_chunks(source)
			elif isinstance(source, bytes):
				chunks = [source]
				filename = filename or "file"
			else:
				raise ValueError("unknown media item: give an https:// address, a Zope File or Image, or a dict")
			content_type = (content_type or guess_type(filename)).split(";")[0].strip().lower()
			descriptor = {"kind": "stored", "alt": alt, "filename": str(filename)[:100], "content_type": content_type}
			if store:
				descriptor.update(self._store_blob(chunks, descriptor))
			result.append(descriptor)
		return result

	def _store_blob(self, chunks, descriptor):
		blob = Blob()
		digest = hashlib.sha256()
		size = 0
		limit = self._max_media_bytes()
		with blob.open("w") as stream:
			for chunk in chunks:
				size += len(chunk)
				if size > limit:
					raise ValueError(f"{descriptor['filename']} is larger than {self.media_max_mb} MB (property media_max_mb)")
				digest.update(chunk)
				stream.write(chunk)
		if not size:
			raise ValueError(f"{descriptor['filename']} is empty")
		key = secrets.token_hex(16)
		self._media[key] = {"blob": blob, "size": size, "sha256": digest.hexdigest(),
			"filename": descriptor["filename"], "content_type": descriptor["content_type"]}
		return {"key": key, "size": size, "sha256": digest.hexdigest()}

	def _sources(self, entry):
		"""MediaSource objects for an entry's media (read once, shared by all its accounts)."""
		sources = []
		for item in entry.get("media", []):
			info = {key: item.get(key) for key in ("url", "alt", "filename", "content_type", "size", "sha256")}
			if item["kind"] == "stored":
				stored = self._media.get(item.get("key"))
				if stored is None:
					raise MediaError(f"the stored file {item.get('filename')} no longer exists")
				info["url"] = ""
				sources.append(MediaSource(info, reader=blob_chunks(stored["blob"]), max_bytes=self._max_media_bytes()))
			else:
				sources.append(MediaSource(info, max_bytes=self._max_media_bytes()))
		return sources

	# Temporary public addresses of stored files (platforms that download media themselves: Instagram)

	def _media_signature(self, key, expires):
		self._upgrade()
		return hmac.new(self._csrf_key.encode(), f"media:{key}:{expires}".encode(), hashlib.sha256).hexdigest()[:40]

	def _public_base(self):
		"""The object's public https address ("" if it has none): property public_address, else absolute_url()."""
		base = str(self.public_address or "").strip().rstrip("/")
		if not base:
			try:
				base = self.absolute_url()
			except Exception:
				base = ""
		return base if base.startswith("https://") else ""

	def _public_file(self, data, content_type, ttl=TEMP_MEDIA_TTL):
		"""A secret https address serving data (bytes or stream) for ttl seconds, for a platform that downloads
		media itself; "" when the object has no public https address."""
		base = self._public_base()
		if not base:
			return ""
		key = media_lib.register_temp(data, content_type, ttl)
		expires = int(time.time()) + ttl
		return f"{base}/media_file?k={key}&e={expires}&s={self._media_signature(key, expires)}"

	security.declarePublic("media_file")

	@zpublish(methods="GET")
	def media_file(self, REQUEST, k="", e="", s=""):
		"""A stored file for a platform's download (Instagram), only with a valid, unexpired signature."""
		from ZPublisher.Iterators import filestream_iterator
		from zExceptions import NotFound
		response = REQUEST.RESPONSE
		try:
			expires = int(e)
		except (TypeError, ValueError):
			raise NotFound("not found")
		found = media_lib.get_temp(k) if isinstance(k, str) else None
		if (not isinstance(s, str) or expires < time.time() or found is None
				or not hmac.compare_digest(s, self._media_signature(k, expires))):
			raise NotFound("not found")
		path, content_type, size = found
		response.setHeader("Content-Type", content_type)
		response.setHeader("Content-Length", str(size))
		response.setHeader("Cache-Control", "private, no-store")
		response.setHeader("X-Content-Type-Options", "nosniff")
		response.setHeader("Content-Disposition", "inline")
		return filestream_iterator(path, "rb")

	def _media_in_use(self, key, except_entry=None):
		"""True while a log entry (other than except_entry) or a draft still uses the stored file."""
		for draft in self._drafts.values():
			if any(f.get("key") == key for f in draft.get("files", [])):
				return True
		for entry_id, entry in self._entries.items():
			if entry_id != except_entry and any(m.get("key") == key for m in entry.get("media", [])):
				return True
		return False

	def _drop_media(self, entry):
		for item in entry.get("media", []):
			key = item.get("key")
			if key and key in self._media and not self._media_in_use(key, except_entry=entry.get("id")):
				del self._media[key]

	# Compose drafts: one per user, stored here so they follow the user across computers

	def _draft_key(self):
		user = getSecurityManager().getUser()
		user_id = user.getId() if hasattr(user, "getId") else None
		if not user_id or user_id == "Anonymous User":
			return None
		folder = getattr(user, "aq_parent", None)
		path = "/".join(folder.getPhysicalPath()) if hasattr(folder, "getPhysicalPath") else ""
		return f"{path}:{user_id}"

	def _get_draft(self):
		"""The user's draft, {} if none (or only the mark of a posted or discarded one)."""
		self._upgrade()
		key = self._draft_key()
		draft = self._drafts.get(key) if key else None
		return dict(draft) if draft and "cleared" not in draft else {}

	def _save_draft(self, data, files=None, gen=None, autosave=False):
		"""Save the user's draft; files: the attached stored files (None = keep those already attached).

		gen: the draft generation the Compose page was opened with. An autosave from a page whose draft was posted
		or discarded meanwhile (same generation as the clearing mark) is refused: a save sent just after Post must
		not bring the posted text, link or files back. Returns False when refused.
		"""
		key = self._draft_key()
		if key is None:
			return False
		stored = self._drafts.get(key) or {}
		if autosave and gen and stored.get("cleared") == gen:
			return False
		old = {} if "cleared" in stored else stored
		if not autosave and gen and stored.get("cleared") == gen:
			gen = None
		draft = {name: data.get(name, "") for name in ("text", "link", "when", "media_urls", "media_alt")}
		draft["accounts"] = list(data.get("accounts") or [])
		draft["files"] = list(old.get("files", [])) if files is None else list(files)
		draft["gen"] = str(gen or old.get("gen") or secrets.token_hex(8))[:40]
		draft["saved_ts"] = time.time()
		if old and {k: v for k, v in old.items() if k != "saved_ts"} == {k: v for k, v in draft.items() if k != "saved_ts"}:
			return True
		self._drafts[key] = draft
		for f in old.get("files", []):
			if f not in draft["files"] and f["key"] in self._media and not self._media_in_use(f["key"]):
				del self._media[f["key"]]
		return True

	def _clear_draft(self, gen=None):
		"""Delete the user's draft and the attached files no log entry uses; keep a mark of its generation so a late
		autosave of the same page cannot restore it."""
		key = self._draft_key()
		if key is None:
			return
		stored = self._drafts.get(key) or {}
		files = [] if "cleared" in stored else stored.get("files", [])
		mark = str(gen or stored.get("gen") or stored.get("cleared") or "")[:40]
		self._drafts[key] = {"cleared": mark, "cleared_ts": time.time()}
		for f in files:
			if f["key"] in self._media and not self._media_in_use(f["key"]):
				del self._media[f["key"]]

	def _attach_to_draft(self, uploads):
		"""Store uploaded files (ZPublisher FileUpload) as the draft's attachments; returns their descriptors."""
		files = []
		for upload in uploads:
			[descriptor] = self._normalize_media([{"upload": upload}], store=True)
			files.append({k: descriptor[k] for k in ("key", "filename", "content_type", "size", "sha256")})
		return files

	def _claim(self, fingerprint, now):
		"""Note that this post is being made. Two requests making the same post at the same time write the same key:
		the database refuses the second one, Zope repeats it, and it then finds the first one's entry."""
		limit = now - max(0, int(self.duplicate_window or 0)) * 60 - 3600
		if len(self._claims) > 200:
			for old in [key for key, ts in self._claims.items() if ts < limit]:
				del self._claims[old]
		self._claims[fingerprint] = now

	def _find_duplicate(self, fingerprint, now):
		window = max(0, int(self.duplicate_window or 0)) * 60
		if not window:
			return None
		for key in reversed(list(self._entries.keys(min=int((now - window) * 1_000_000)))):
			entry = self._entries[key]
			if entry.get("fingerprint") == fingerprint and entry.get("status") not in ("dry-run", "cancelled"):
				return entry
		return None

	def _trim(self):
		limit = max(10, int(self.log_size or 1000))
		excess = len(self._entries) - limit
		if excess <= 0:
			return
		for key in list(self._entries.keys()):
			if excess <= 0:
				break
			if self._entries[key].get("status") not in OPEN_STATES:
				self._drop_media(self._entries[key])
				del self._entries[key]
				excess -= 1

	def _spent_this_month(self, account_id, now):
		"""Estimated spending of an account in the calendar month (UTC), from the ledger."""
		start = int(month_start(now) * 1_000_000)
		return sum(
			float(row.get("cost") or 0)
			for row in self._ledger.values(min=start)
			if row["account"] == account_id and row["status"] in ("done", "unknown")
		)

	def _record_charge(self, entry, account_id, r):
		"""Add a paid send (done, or unknown: possibly charged) to the ledger. Free sends are not recorded."""
		cost = float(r.get("cost") or 0)
		if cost <= 0 or r.get("status") not in ("done", "unknown"):
			return
		ts = r.get("sent_ts") or r.get("sending_ts") or entry.get("created_ts") or time.time()
		key = int(ts * 1_000_000)
		while key in self._ledger:
			key += 1
		self._ledger[key] = {
			"id": key,
			"ts": ts,
			"entry_id": entry["id"],
			"account": account_id,
			"platform": r.get("platform", ""),
			"text": (entry.get("text") or "")[:300],
			"link": entry.get("link") or "",
			"url": r.get("url", ""),
			"remote_id": r.get("remote_id", ""),
			"cost": cost,
			"status": r["status"],
		}

	def _budget(self, platform):
		for field in platform.fields:
			if field.id == "monthly_budget_usd":
				try:
					return float(platform.setting("monthly_budget_usd") or 0)
				except (TypeError, ValueError):
					return 0.0
		return 0.0

	# Posting core (section 7)

	def _new_entry(self, text, link, account_ids, when_ts=None, media=()):
		now = time.time()
		return {
			"media": list(media),
			"id": self._new_id(),
			"created_ts": now,
			"when_ts": when_ts,
			"user": self._user(),
			"text": text or "",
			"link": link or "",
			"fingerprint": self._fingerprint(text, link, account_ids, media),
			"status": "queued",
			"results": {
				aid: {"platform": self._accounts[aid].get("platform"), "status": "queued", "attempts": 0}
				for aid in account_ids
			},
		}

	def _fail(self, result, exc, status="failed"):
		result["status"] = status
		result["error"] = str(exc)[:300]
		result["error_type"] = type(exc).__name__
		if getattr(exc, "details", None):
			result["details"] = exc.details

	def _dry_run(self, entry):
		"""Check and prepare everything without posting or uploading. Media addresses are downloaded to check them."""
		sources = []
		media_error = None
		try:
			sources = self._sources(entry)
			for source in sources:
				source.fetch()
		except MediaError as exc:
			media_error = PermanentError(str(exc))
		try:
			for aid, r in entry["results"].items():
				try:
					if media_error is not None:
						raise media_error
					platform = self._make_platform(aid)
					self._check_balance(aid, platform)
					refs = platform.dry_media(sources) if sources else None
					payload = platform.prepare(entry["text"], entry["link"], media=refs)
					r["status"] = "dry-run"
					r["payload"] = payload
					r["cost"] = platform.estimate_cost(payload)
					r["check"] = platform.check(entry["text"], entry["link"])
				except PlatformError as exc:
					self._fail(r, exc)
		finally:
			for source in sources:
				source.close()
		self._save(entry)
		return entry

	def _min_balance(self):
		try:
			return max(0.0, float(self.min_balance_usd or 0))
		except (TypeError, ValueError):
			return 1.0

	def _check_balance(self, account_id, platform):
		"""Refuse (BudgetError) when the platform's prepaid balance is below min_balance_usd. A failed balance
		request also stops the send: the check fails closed. Returns the balance dict, or None (no check)."""
		minimum = self._min_balance()
		if not platform.balance_support or minimum <= 0:
			return None
		self._fresh_tokens(account_id, platform)
		try:
			info = platform.balance()
		except PlatformError as exc:
			raise type(exc)(
				f"could not check the balance at {platform.title} ({exc}): nothing was sent "
				f"(property min_balance_usd = 0 turns the check off)", exc.details) from exc
		if info is not None and info["total"] < minimum:
			raise BudgetError(
				f"balance at {platform.title} is {info['total']:.2f} {info.get('currency', 'USD')}, below the minimum of "
				f"{minimum:.2f} (property min_balance_usd): nothing was sent. Add credits, then Retry.",
				{"balance": info["total"], "min_balance_usd": minimum})
		return info

	def _deliver(self, entry_id, account_ids, manager, retry_temporary, claimed=False):
		"""Send the given results of one entry: prepare, mark sending, commit, send, record, commit.

		manager: the transaction manager to commit with (transaction.manager, or a hook's own).
		retry_temporary: True for the queue (back-off), False for post() (reported as failed).
		claimed: the results were already marked "sending" by post(), before preparing them.
		"""
		entry = copy.deepcopy(self._entries[entry_id])
		before = self._progress(entry)
		now = time.time()
		to_send = []
		sources = None
		for aid in account_ids:
			r = entry["results"].get(aid)
			if r is None or r["status"] != ("sending" if claimed else "queued"):
				continue
			if not (self._accounts.get(aid) or {}).get("enabled"):
				self._fail(r, ConfigError(f"the account {aid} was disabled before this post was sent"))
				continue
			try:
				platform = self._make_platform(aid)
				self._check_balance(aid, platform)
				if not r.get("payload"):
					refs = None
					if entry.get("media"):
						if sources is None:
							sources = self._sources(entry)
						platform.check_media(sources)
						self._fresh_tokens(aid, platform)
						refs = platform.upload_media(sources)
					r["payload"] = platform.prepare(entry["text"], entry["link"], media=refs)
					r["cost"] = platform.estimate_cost(r["payload"])
				budget = self._budget(platform)
				if budget and self._spent_this_month(aid, now) + float(r.get("cost") or 0) > budget + 1e-9:
					raise BudgetError(f"monthly budget of {budget:.2f} USD reached")
				self._fresh_tokens(aid, platform)
			except MediaError as exc:
				self._fail(r, PermanentError(str(exc)))
				continue
			except TemporaryError as exc:
				if retry_temporary and r.get("attempts", 0) + 1 < len(BACKOFF):
					r["attempts"] = r.get("attempts", 0) + 1
					self._fail(r, exc, "queued")
					r["next_ts"] = now + BACKOFF[r["attempts"] - 1]
				else:
					self._fail(r, exc)
					r["temporary"] = True
				continue
			except PlatformError as exc:
				self._fail(r, exc)
				continue
			except ConflictError:
				raise
			except Exception as exc:
				LOG.exception("unexpected error preparing entry %s for %s", entry_id, aid)
				self._fail(r, exc)
				continue
			r["status"] = "sending"
			r["sending_ts"] = time.time()
			r["attempts"] = r.get("attempts", 0) + 1
			to_send.append((aid, platform))
		for source in sources or ():
			source.close()
		self._save(entry)
		if not to_send:
			return entry
		for attempt in range(SAVE_ATTEMPTS):
			try:
				manager.commit()
				break
			except ConflictError:
				# go on only if nobody else took this post meanwhile (nothing has been sent yet)
				manager.abort()
				if attempt + 1 == SAVE_ATTEMPTS or self._progress(self._entries.get(entry_id)) != before:
					raise
				self._save(entry)
		for aid, platform in to_send:
			r = entry["results"][aid]
			try:
				if platform.media_at_send and entry.get("media"):
					send_sources = self._sources(entry)
					try:
						result = platform.send(r["payload"], media=send_sources)
					finally:
						for source in send_sources:
							source.close()
				else:
					result = platform.send(r["payload"])
				r["status"] = "done"
				r["remote_id"] = result.get("remote_id", "")
				r["url"] = result.get("url", "")
				r["details"] = result.get("details", {})
				r["sent_ts"] = time.time()
				r.pop("error", None)
				r.pop("error_type", None)
			except MediaError as exc:
				self._fail(r, PermanentError(str(exc)))
			except UnknownOutcomeError as exc:
				self._fail(r, exc, "unknown")
			except TemporaryError as exc:
				if retry_temporary and r["attempts"] < len(BACKOFF):
					self._fail(r, exc, "queued")
					r["next_ts"] = time.time() + BACKOFF[r["attempts"] - 1]
				else:
					self._fail(r, exc)
					r["temporary"] = True
			except PlatformError as exc:
				self._fail(r, exc)
			except Exception as exc:
				LOG.exception("unexpected error sending entry %s to %s", entry_id, aid)
				self._fail(r, exc, "unknown")
			LOG.info("entry %s to %s: %s", entry_id, aid, r["status"])
		self._save_results(entry, [aid for aid, _platform in to_send], manager)
		return entry

	def _progress(self, entry):
		"""How far an entry is, to see whether another request or process has worked on it."""
		return entry and {aid: (r["status"], r.get("sending_ts"), r.get("attempts")) for aid, r in entry["results"].items()}

	def _save_results(self, entry, account_ids, manager):
		"""Store what really happened at the platforms, at once: a write conflict or an error later in the request
		must not lose it (the post could be sent again, or its cost be missing)."""
		for attempt in range(SAVE_ATTEMPTS):
			for aid in account_ids:
				self._record_charge(entry, aid, entry["results"][aid])
			self._save(entry)
			try:
				manager.commit()
				return
			except ConflictError:
				manager.abort()
		LOG.error("the results of entry %s could not be stored: %s", entry["id"],
			{aid: entry["results"][aid]["status"] for aid in account_ids})

	def _send_after_commit(self, entry_id):
		"""After-commit hook for queue(): send in an own connection and transaction, only if the commit succeeded."""
		publisher = self

		def hook(success):
			if not success:
				return
			oid = publisher._p_oid
			db = publisher._p_jar.db() if publisher._p_jar is not None else None
			if oid is None or db is None:
				return
			manager = transaction.TransactionManager()
			conn = db.open(transaction_manager=manager)
			try:
				manager.begin()
				obj = conn.get(oid)
				if entry_id in obj._entries:
					due = [aid for aid, r in obj._entries[entry_id]["results"].items() if r["status"] == "queued"]
					obj._deliver(entry_id, due, manager, retry_temporary=True)
				manager.commit()
			except Exception:
				manager.abort()
				LOG.exception("sending queued entry %s after commit failed; process_queue will retry", entry_id)
			finally:
				conn.close()

		transaction.get().addAfterCommitHook(hook)

	# API for developers (section 7). Never callable by URL: zpublish(False).

	@security.protected(permissions.POST)
	@zpublish(False)
	def isDryRun(self):
		"""True while the object is in dry run: nothing is posted."""
		return bool(self.dry_run)

	@security.protected(permissions.POST)
	@zpublish(False)
	def availablePlatforms(self):
		"""Installed platform modules: [{"id", "title", "max_length"}]."""
		found, _errors = registry.platforms()
		return [
			{"id": pid, "title": cls.title, "max_length": cls.max_length}
			for pid, cls in sorted(found.items())
		]

	@security.protected(permissions.POST)
	@zpublish(False)
	def accounts(self):
		"""The object's accounts, never with secrets."""
		self._upgrade()
		result = []
		for account_id, account in sorted(self._accounts.items()):
			cls = registry.get(account.get("platform"))
			configured = False
			if cls is not None:
				try:
					self._make_platform(account_id).validate()
					configured = True
				except PlatformError:
					pass
			result.append({
				"id": account_id,
				"title": account.get("title", account_id),
				"platform": account.get("platform"),
				"enabled": bool(account.get("enabled")),
				"default": bool(account.get("default")),
				"installed": cls is not None,
				"configured": configured,
			})
		return result

	@security.protected(permissions.POST)
	@zpublish(False)
	def check(self, text, link=None, accounts=None, media=None):
		"""Length and content check per account, no network: {account: {"ok", "length", "max_length", "warnings"}}."""
		result = {}
		descriptors = self._normalize_media(media, store=False)
		sources = [MediaSource(dict(d, url=d.get("url", ""))) for d in descriptors]
		for aid in self._resolve(accounts):
			try:
				platform = self._make_platform(aid)
				result[aid] = platform.check(text, link)
				if platform.media_required and not sources:
					result[aid]["ok"] = False
					result[aid]["warnings"] = list(result[aid]["warnings"]) + [
						f"{platform.title} needs at least one image or video: add one, or untick this account"]
				if sources:
					result[aid]["warnings"] = list(result[aid]["warnings"]) + platform.check_media(sources)
					if not (text or link):
						result[aid]["ok"] = True
						result[aid]["warnings"] = [w for w in result[aid]["warnings"] if w != "the text is empty"]
				platform.validate()
			except PlatformError as exc:
				before = result.get(aid) or {"length": 0, "max_length": None, "warnings": []}
				result[aid] = dict(before, ok=False, warnings=list(before["warnings"]) + [str(exc)[:300]])
		return result

	@security.protected(permissions.POST)
	@zpublish(False)
	def post(self, text, link=None, accounts=None, force=False, dry_run=False, media=None):
		"""Post now and return the entry with a result per account.

		Commits the current transaction before sending (DESIGN.md 7.1): everything the caller changed before
		the call is committed too. Use queue() inside larger transactions.
		"""
		self._upgrade()
		account_ids = self._resolve(accounts)
		entry = self._new_entry(text, link, account_ids, media=self._normalize_media(media, store=True))
		if dry_run or self.dry_run:
			self._dry_run(entry)
			self._trim()
			return self._public(entry)
		if not force:
			duplicate = self._find_duplicate(entry["fingerprint"], entry["created_ts"])
			if duplicate is not None:
				return self._public(duplicate)
			self._claim(entry["fingerprint"], entry["created_ts"])
		for r in entry["results"].values():
			r["status"] = "sending"
			r["sending_ts"] = entry["created_ts"]
		self._save(entry)
		self._trim()
		transaction.commit()
		entry = self._deliver(entry["id"], account_ids, transaction.manager, retry_temporary=False, claimed=True)
		return self._public(entry)

	@security.protected(permissions.POST)
	@zpublish(False)
	def queue(self, text, link=None, accounts=None, when=None, dry_run=False, media=None):
		"""Queue a post and return its entry id. Sent only after the current transaction commits
		(now, or at `when`: epoch seconds or a DateTime; future posts need process_queue to run)."""
		self._upgrade()
		account_ids = self._resolve(accounts)
		when_ts = None
		if when is not None:
			when_ts = float(when.timeTime()) if hasattr(when, "timeTime") else float(when)
		entry = self._new_entry(text, link, account_ids, when_ts, media=self._normalize_media(media, store=True))
		if dry_run or self.dry_run:
			self._dry_run(entry)
			self._trim()
			return entry["id"]
		duplicate = self._find_duplicate(entry["fingerprint"], entry["created_ts"])
		if duplicate is not None:
			return duplicate["id"]
		self._claim(entry["fingerprint"], entry["created_ts"])
		self._save(entry)
		self._trim()
		if when_ts is None or when_ts <= time.time():
			self._send_after_commit(entry["id"])
		return entry["id"]

	@security.protected(permissions.POST)
	@zpublish(False)
	def process_queue(self, limit=20):
		"""Send due queued posts; look at posts stuck in "sending". Returns the number of entries handled.
		Commits the current transaction (call it from a cron job or clock server, not inside other work)."""
		self._upgrade()
		self._last_queue_run = time.time()
		if self.dry_run:
			return 0
		now = time.time()
		handled = 0
		for key in list(self._entries.keys()):
			if handled >= limit:
				break
			entry = self._entries[key]
			if entry.get("status") not in ("queued", "partial"):
				continue
			changed = False
			entry = copy.deepcopy(entry)
			due = []
			for aid, r in entry["results"].items():
				waiting = now - r.get("sending_ts", now) if r["status"] == "sending" else 0
				if waiting > STALE_PREPARING and not r.get("payload"):
					self._fail(r, TemporaryError("interrupted before anything was posted: Retry sends it"))
					changed = True
				elif waiting > STALE_SENDING and r.get("payload"):
					platform_cls = registry.get(r["platform"])
					if platform_cls is not None and platform_cls.safe_to_resend:
						r["status"] = "queued"
					else:
						self._fail(r, UnknownOutcomeError("no result recorded after sending: check whether the post exists"), "unknown")
						self._record_charge(entry, aid, r)
					changed = True
				if r["status"] == "queued" and (entry.get("when_ts") or 0) <= now and r.get("next_ts", 0) <= now:
					due.append(aid)
			if changed:
				self._save(entry)
			if due:
				self._deliver(key, due, transaction.manager, retry_temporary=True)
				handled += 1
		return handled

	@security.protected(permissions.POST)
	@zpublish(False)
	def retry(self, entry_id, accounts=None):
		"""Send failed or unknown results of an entry again, now. Returns the entry."""
		self._upgrade()
		entry_id = int(entry_id)
		entry = copy.deepcopy(self._entries[entry_id])
		targets = []
		for aid, r in entry["results"].items():
			if accounts is not None and aid not in accounts:
				continue
			if r["status"] in ("failed", "unknown"):
				r["status"] = "queued"
				r.pop("next_ts", None)
				targets.append(aid)
		if not targets:
			return self._public(entry)
		if self.dry_run:
			raise ValueError("the object is in dry run: nothing is sent")
		self._save(entry)
		return self._public(self._deliver(entry_id, targets, transaction.manager, retry_temporary=False))

	@security.protected(permissions.POST)
	@zpublish(False)
	def cancel(self, entry_id):
		"""Cancel the queued results of an entry. Returns the entry."""
		self._upgrade()
		entry = copy.deepcopy(self._entries[int(entry_id)])
		for r in entry["results"].values():
			if r["status"] == "queued":
				r["status"] = "cancelled"
		self._save(entry)
		return self._public(entry)

	@security.protected(permissions.POST)
	@zpublish(False)
	def markDone(self, entry_id, account, remote_id=""):
		"""Mark an "unknown" result as done after checking on the platform that the post exists."""
		self._upgrade()
		entry = copy.deepcopy(self._entries[int(entry_id)])
		r = entry["results"][account]
		if r["status"] != "unknown":
			raise ValueError("only results in state unknown can be marked done")
		r["status"] = "done"
		r["remote_id"] = str(remote_id or "")[:100]
		r["marked_by"] = self._user()
		r["sent_ts"] = r.get("sending_ts") or time.time()
		self._save(entry)
		for key, row in self._ledger.items():
			if row["entry_id"] == entry["id"] and row["account"] == account and row["status"] == "unknown":
				self._ledger[key] = dict(row, status="done", remote_id=r["remote_id"])
		return self._public(entry)

	@security.protected(permissions.MANAGE_LOG)
	@zpublish(False)
	def deleteEntry(self, entry_id):
		"""Delete a log entry. Its paid sends stay in the accounting. Not while it is being sent."""
		self._upgrade()
		entry = self._entries[int(entry_id)]
		if any(r["status"] == "sending" for r in entry["results"].values()):
			raise ValueError("the entry is being sent: delete it later")
		self._drop_media(entry)
		del self._entries[int(entry_id)]

	@security.protected(permissions.VIEW_LOG)
	@zpublish(False)
	def balances(self, accounts=None):
		"""Prepaid balances at the platforms, asked now (network): {account: {"platform", "total", "currency",
		"parts", "grants", "minimum", "allowed", "error"}} for every enabled account whose platform has one."""
		result = {}
		minimum = self._min_balance()
		for summary in self.accounts():
			aid = summary["id"]
			cls = registry.get(self._accounts[aid].get("platform"))
			if not summary["enabled"] or cls is None or not cls.balance_support:
				continue
			if accounts is not None and aid not in accounts:
				continue
			row = {"platform": cls.title, "minimum": minimum, "error": "", "allowed": False, "total": None,
				"currency": "USD", "parts": [], "grants": []}
			try:
				platform = self._make_platform(aid)
				platform.validate()
				self._fresh_tokens(aid, platform)
				info = platform.balance()
				row.update(info)
				row["allowed"] = minimum <= 0 or info["total"] >= minimum
			except PlatformError as exc:
				row["error"] = str(exc)
				row["allowed"] = minimum <= 0
			result[aid] = row
		return result

	@security.protected(permissions.VIEW_LOG)
	@zpublish(False)
	def spending(self, account=None, since=None):
		"""Paid sends from the accounting ledger, newest first: [{"date", "account", "platform", "text", "link",
		"url", "cost", "status", "entry_id"}]. Costs are estimates from the account's prices. since: epoch seconds."""
		self._upgrade()
		start = int(float(since) * 1_000_000) if since else None
		rows = []
		for row in reversed(list(self._ledger.values(min=start))):
			if account is not None and row["account"] != account:
				continue
			result = dict(row)
			result["date"] = iso(row["ts"])
			rows.append(result)
		return rows

	def _rename_account(self, old, new):
		"""Rename an account id everywhere: settings, secrets, tokens, log entries, ledger, drafts."""
		accounts = dict(self._accounts)
		accounts[new] = accounts.pop(old)
		self._accounts = accounts
		stored = dict(self._secrets)
		if old in stored:
			stored[new] = stored.pop(old)
		self._secrets = stored
		if old in self._tokens:
			self._tokens[new] = self._tokens[old]
			del self._tokens[old]
		for state, pending in list(self._pending_auth.items()):
			if pending["account"] == old:
				self._pending_auth[state] = dict(pending, account=new)
		for key, entry in list(self._entries.items()):
			if old in entry["results"]:
				entry = copy.deepcopy(entry)
				entry["results"][new] = entry["results"].pop(old)
				self._entries[key] = entry
		for key, row in list(self._ledger.items()):
			if row["account"] == old:
				self._ledger[key] = dict(row, account=new)
		for key, draft in list(self._drafts.items()):
			if old in draft.get("accounts", []):
				self._drafts[key] = dict(draft, accounts=[new if a == old else a for a in draft["accounts"]])

	@security.protected(permissions.VIEW_LOG)
	@zpublish(False)
	def history(self, limit=20, account=None, status=None):
		"""Log entries, newest first."""
		self._upgrade()
		result = []
		for key in reversed(list(self._entries.keys())):
			entry = self._entries[key]
			if account is not None and account not in entry["results"]:
				continue
			if status is not None and entry.get("status") != status:
				continue
			result.append(self._public(entry))
			if len(result) >= int(limit):
				break
		return result

	@security.protected(permissions.VIEW_LOG)
	@zpublish(False)
	def getEntry(self, entry_id):
		"""One log entry."""
		self._upgrade()
		return self._public(self._entries[int(entry_id)])

	# CSRF protection for the ZMI forms

	def _csrf_token(self):
		self._upgrade()
		return hmac.new(self._csrf_key.encode(), self._user().encode(), hashlib.sha256).hexdigest()

	def _check_csrf(self, REQUEST):
		from zExceptions import Forbidden
		given = REQUEST.form.get("_authenticator", "")
		if not isinstance(given, str) or not hmac.compare_digest(given, self._csrf_token()):
			raise Forbidden("missing or wrong form token: reload the page and try again")


InitializeClass(SocialPublisher)


def object_cloned(obj, event):
	"""Event subscriber (registered in initialize): the object was copied, alone or inside a folder."""
	obj._clean_copy()
