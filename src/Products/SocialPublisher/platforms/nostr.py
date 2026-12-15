"""Nostr platform module (DESIGN.md, section 5.2; NIP-01, NIP-19, NIP-65).

Needs the extra [nostr] (websockets). Signing: lib/bip340 (coincurve when installed, else built in).
Replies from relays are data: only OK, EOSE, EVENT, NOTICE and CLOSED are parsed, texts are shortened.
"""

import base64
import hashlib
import http.client
import ipaddress
import json
import logging
import re
import secrets
import ssl
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from Products.SocialPublisher.lib import bech32
from Products.SocialPublisher.lib import bip340
from Products.SocialPublisher.lib.media import MediaError
from Products.SocialPublisher.platforms.base import Action
from Products.SocialPublisher.platforms.base import ConfigError
from Products.SocialPublisher.platforms.base import Field
from Products.SocialPublisher.platforms.base import PermanentError
from Products.SocialPublisher.platforms.base import Platform
from Products.SocialPublisher.platforms.base import TemporaryError

try:
	from websockets.sync.client import connect as ws_connect
except ImportError:
	ws_connect = None

LOG = logging.getLogger("Products.SocialPublisher.nostr")

DEFAULT_RELAYS = (
	"wss://relay.damus.io",
	"wss://nos.lol",
	"wss://relay.primal.net",
	"wss://relay.snort.social",
	"wss://nostr.mom",
)
DEFAULT_INDEX_RELAYS = ("wss://purplepag.es",) + DEFAULT_RELAYS
# Blossom servers that accepted a signed upload preflight from an unknown key (checked 2026-12-14):
# Primal and nostr.download up to at least 200 MB, nostr.build up to 20 MiB.
DEFAULT_MEDIA_SERVERS = (
	"https://blossom.primal.net",
	"https://nostr.download",
	"https://blossom.nostr.build",
)
MAX_RELAYS = 20
MAX_MEDIA = 10
UPLOAD_PIECE = 256 * 1024
MAX_MESSAGE = 1024 * 1024
PERMANENT_PREFIXES = ("blocked:", "invalid:", "pow:", "restricted:", "auth-required:")
HASHTAG = re.compile(r"(?<![\w#])#(\w{1,64})", re.UNICODE)


def short(text, limit=200):
	"""Shortened, printable text for logs and results (relay texts are data)."""
	text = "".join(ch if ch.isprintable() else " " for ch in str(text))
	return text[:limit]


def clean_content(text):
	"""Remove control characters except line feed and tab, so the NIP-01 serialisation is unambiguous."""
	return "".join(
		ch for ch in text
		if ch in "\n\t" or unicodedata.category(ch) != "Cc"
	).replace("\r\n", "\n")


def normalise_relay(url, allow_loopback_ws=True):
	"""Normalised relay URL, or None if it is not acceptable.

	wss:// only; ws:// only to loopback addresses (local tests). No user info, no fragment, at most 200 chars.
	"""
	if not isinstance(url, str):
		return None
	url = url.strip()
	if not url or len(url) > 200:
		return None
	try:
		parts = urlsplit(url)
		port = parts.port
	except ValueError:
		return None
	scheme = parts.scheme.lower()
	host = (parts.hostname or "").lower()
	if not host or parts.username or parts.password or parts.fragment:
		return None
	if scheme == "ws":
		loopback = host == "localhost"
		try:
			loopback = loopback or ipaddress.ip_address(host).is_loopback
		except ValueError:
			pass
		if not (allow_loopback_ws and loopback):
			return None
	elif scheme != "wss":
		return None
	netloc = host if port is None else f"{host}:{port}"
	if ":" in host:
		netloc = f"[{host}]" if port is None else f"[{host}]:{port}"
	path = parts.path.rstrip("/")
	return f"{scheme}://{netloc}{path}" + (f"?{parts.query}" if parts.query else "")


def event_id(event):
	"""NIP-01 event id (hex) of an event dict."""
	serial = json.dumps(
		[0, event["pubkey"], event["created_at"], event["kind"], event["tags"], event["content"]],
		separators=(",", ":"),
		ensure_ascii=False,
	)
	return hashlib.sha256(serial.encode("utf-8")).hexdigest()


def verify_event(event):
	"""True if the event's id and signature are correct."""
	try:
		if event_id(event) != event["id"]:
			return False
		return bip340.verify(
			bytes.fromhex(event["pubkey"]),
			bytes.fromhex(event["id"]),
			bytes.fromhex(event["sig"]),
		)
	except (KeyError, TypeError, ValueError):
		return False


class Nostr(Platform):
	id = "nostr"
	title = "Nostr"
	max_length = None
	safe_to_resend = True                   # same signed event = same id; relays store it once
	media_support = True
	fields = (
		Field("nsec", "Private key (nsec)", secret=True, required=True,
			help="nsec1… or 64 hex characters. Keep a copy in a password manager: it can't be read back."),
		Field("relays", "Relays", type="lines", required=True, default=DEFAULT_RELAYS,
			help="wss:// addresses, one per line. Posts go to all of them."),
		Field("min_ok", "Minimum relays that must accept a post", type="int", default=2),
		Field("index_relays", "Relays asked for your relay list", type="lines",
			default=DEFAULT_INDEX_RELAYS, advanced=True),
		Field("media_servers", "Media servers (Blossom)", type="lines", default=DEFAULT_MEDIA_SERVERS,
			help="https:// addresses, one per line, tried in order (each is asked first whether it takes the file). "
				"Used only for uploaded files: images and videos given by web address are linked as they are."),
		Field("viewer_url", "Link to posts", default="https://njump.me/", advanced=True),
		Field("profile_viewer_url", "Link to the profile", default="https://npub.world/", advanced=True,
			help="The account's npub is added to this address (default npub.world)."),
	)
	actions = (
		Action("import_relays", "Import my relays from the network"),
	)

	# Settings

	def _seckey(self):
		value = self.setting("nsec")
		if not value:
			raise ConfigError("the private key (nsec) is missing")
		try:
			key = bech32.decode_key(value, "nsec")
		except bech32.Bech32Error:
			raise ConfigError("the private key is not a valid nsec") from None
		try:
			bip340.pubkey(key)
		except bip340.SignatureError:
			raise ConfigError("the private key is out of range") from None
		return key

	def _relays(self, field_id="relays"):
		raw = self.setting(field_id) or ()
		if isinstance(raw, str):
			raw = raw.splitlines()
		relays = []
		bad = []
		for url in raw:
			if not url.strip():
				continue
			norm = normalise_relay(url)
			if norm is None:
				bad.append(short(url, 80))
			elif norm not in relays:
				relays.append(norm)
		if bad:
			raise ConfigError("not accepted as relay (wss:// only): " + ", ".join(bad))
		if not relays:
			raise ConfigError("no relays")
		if len(relays) > MAX_RELAYS:
			raise ConfigError(f"at most {MAX_RELAYS} relays")
		return relays

	def _min_ok(self, relays):
		try:
			wanted = int(self.setting("min_ok") or 1)
		except (TypeError, ValueError):
			raise ConfigError("minimum relays must be a number") from None
		return max(1, min(wanted, len(relays)))

	def validate(self):
		super().validate()
		self._seckey()
		self._min_ok(self._relays())

	def identify(self):
		try:
			return bech32.npub(bip340.pubkey(self._seckey()))
		except ConfigError:
			return ""

	def profile_url(self):
		base = str(self.setting("profile_viewer_url") or "").strip()
		npub = self.identify()
		if not npub or not base.startswith("https://"):
			return ""
		return (base if base.endswith("/") else base + "/") + npub

	# Posting

	def _content(self, text, link):
		content = clean_content((text or "").strip())
		if link:
			link = clean_content(link.strip())
			if link not in content:
				content = f"{content}\n{link}" if content else link
		return content

	def check(self, text, link=None):
		content = self._content(text, link)
		warnings = []
		if not content:
			return {"ok": False, "length": 0, "max_length": None, "warnings": ["the text is empty"]}
		if len(content) > 10000:
			warnings.append("very long: some apps shorten or hide long notes")
		return {"ok": True, "length": len(content), "max_length": None, "warnings": warnings}

	def prepare(self, text, link=None, media=None):
		"""The signed kind-1 event. Signed once: a retry sends the same event (same id).
		media: [{"url", "m", "x", "size", "alt"}]; each URL goes on its own line, with a NIP-92 imeta tag."""
		self.validate()
		content = self._content(text, link)
		media = media or []
		for item in media:
			if item["url"] not in content:
				content = f"{content}\n{item['url']}" if content else item["url"]
		if not content:
			raise PermanentError("the text is empty")
		seckey = self._seckey()
		tags = []
		for item in media:
			imeta = ["imeta", f"url {item['url']}"]
			for key in ("m", "x", "size", "alt"):
				if item.get(key):
					value = clean_content(str(item[key])).replace("\n", " ")
					imeta.append(f"{key} {value}")
			if len(imeta) > 2:
				tags.append(imeta)
		for tag in HASHTAG.findall(content):
			tag = tag.lower()
			if ["t", tag] not in tags:
				tags.append(["t", tag])
		event = {
			"pubkey": bip340.pubkey(seckey).hex(),
			"created_at": int(time.time()),
			"kind": 1,
			"tags": tags,
			"content": content,
		}
		event["id"] = event_id(event)
		event["sig"] = bip340.sign(seckey, bytes.fromhex(event["id"])).hex()
		return {"event": event}

	# Media

	def _media_servers(self):
		servers = []
		for url in self.setting("media_servers") or ():
			url = url.strip().rstrip("/")
			parts = urlsplit(url)
			allowed = parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost"))
			if not allowed or not parts.hostname:
				raise ConfigError(f"media server addresses must be https://: {short(url, 80)}")
			servers.append(url)
		return servers

	def check_media(self, sources):
		if len(sources) > MAX_MEDIA:
			raise PermanentError(f"at most {MAX_MEDIA} images or videos per post")
		for source in sources:
			if not source.kind:
				name = short(source.info.get("filename") or source.url or "file", 80)
				raise PermanentError(f"{name} is not an image or video ({short(source.info.get('content_type', '?'), 40)})")
		if any(not s.url for s in sources) and not self._media_servers():
			raise ConfigError("uploaded files need a media server (Blossom) in the Nostr account's settings")
		return []

	def dry_media(self, sources):
		self.check_media(sources)
		servers = self._media_servers()
		refs = []
		for source in sources:
			url = source.url or f"(uploaded to {servers[0]} when posting)"
			refs.append(self._ref(source, url))
		return refs

	def _ref(self, source, url):
		info = source.info
		return {
			"url": url,
			"m": info.get("content_type", ""),
			"x": info.get("sha256") or "",
			"size": str(info["size"]) if info.get("size") else "",
			"alt": info.get("alt", ""),
		}

	def upload_media(self, sources):
		self.validate()
		for source in sources:
			try:
				source.fetch()
			except MediaError:
				if not source.url:
					raise
		self.check_media(sources)
		refs = []
		for source in sources:
			if source.url:
				try:
					source.fetch()
				except MediaError:
					pass
				refs.append(self._ref(source, source.url))
				continue
			source.fetch()
			refs.append(self._ref(source, self._blossom_upload(source)))
		return refs

	def _blossom_auth(self, source):
		seckey = self._seckey()
		now = int(time.time())
		event = {
			"pubkey": bip340.pubkey(seckey).hex(),
			"created_at": now - 1,
			"kind": 24242,
			"tags": [["t", "upload"], ["x", source.info["sha256"]], ["expiration", str(now + 300)]],
			"content": f"Upload {short(source.info.get('filename') or 'file', 80)}",
		}
		event["id"] = event_id(event)
		event["sig"] = bip340.sign(seckey, bytes.fromhex(event["id"])).hex()
		return json.dumps(event, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

	def _blossom_upload(self, source):
		"""PUT /upload (BUD-02) to the first media server that accepts the file; returns its URL."""
		auth = self._blossom_auth(source)
		errors = []
		for server in self._media_servers():
			refusal = self._preflight(server, source, "Nostr " + base64.b64encode(auth).decode("ascii"))
			if refusal:
				errors.append(f"{server}: {refusal}")
				continue
			for encode in (base64.b64encode, lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=")):
				status, reason, data = self._put_blob(server, source, "Nostr " + encode(auth).decode("ascii"))
				if status == 401 and encode is base64.b64encode:
					continue
				break
			url = str(data.get("url") or "") if isinstance(data, dict) else ""
			if status in (200, 201) and url.startswith(("https://", "http://127.0.0.1")):
				if data.get("sha256") and data["sha256"] != source.info["sha256"]:
					errors.append(f"{server}: stored a different file")
					continue
				return url
			errors.append(f"{server}: {status} {short(reason, 120)}")
		message = "no media server accepted the file: " + "; ".join(errors)
		if all(e.split(": ")[1].startswith(("4", "stored")) for e in errors if ": " in e):
			raise PermanentError(message)
		raise TemporaryError(message)

	def _connection(self, server):
		parts = urlsplit(server)
		if parts.scheme == "https":
			return parts, http.client.HTTPSConnection(parts.hostname, parts.port, timeout=max(self.timeout, 60),
				context=ssl.create_default_context())
		return parts, http.client.HTTPConnection(parts.hostname, parts.port, timeout=max(self.timeout, 60))

	def _preflight(self, server, source, authorization):
		"""BUD-06 HEAD /upload: "" if the server would take the file (or does not support asking), else why not.
		Sends no file, so a large video never goes to a server that refuses it."""
		parts, conn = self._connection(server)
		try:
			conn.request("HEAD", (parts.path or "") + "/upload", headers={
				"Authorization": authorization,
				"X-SHA-256": source.info["sha256"],
				"X-Content-Length": str(source.info["size"]),
				"X-Content-Type": source.info["content_type"],
				"User-Agent": "Products.SocialPublisher",
			})
			response = conn.getresponse()
			response.read()
		except (OSError, http.client.HTTPException) as exc:
			return f"0 not reachable: {short(exc, 100)}"
		finally:
			conn.close()
		if response.status in (402, 403, 413, 415):
			return f"{response.status} {short(response.getheader('X-Reason') or response.reason or '', 120)}"
		return ""

	def _put_blob(self, server, source, authorization):
		parts, conn = self._connection(server)
		try:
			conn.putrequest("PUT", (parts.path or "") + "/upload")
			conn.putheader("Authorization", authorization)
			conn.putheader("Content-Type", source.info["content_type"])
			conn.putheader("Content-Length", str(source.info["size"]))
			conn.putheader("X-SHA-256", source.info["sha256"])
			conn.putheader("User-Agent", "Products.SocialPublisher")
			conn.endheaders()
			stream = source.open()
			while True:
				piece = stream.read(UPLOAD_PIECE)
				if not piece:
					break
				conn.send(piece)
			response = conn.getresponse()
			reason = response.getheader("X-Reason") or response.reason or ""
			raw = response.read(64 * 1024)
		except (OSError, http.client.HTTPException) as exc:
			return 0, f"not reachable: {exc}", {}
		finally:
			conn.close()
		try:
			data = json.loads(raw.decode("utf-8")) if raw else {}
		except (UnicodeDecodeError, ValueError):
			data = {}
		return response.status, reason, data

	def send(self, payload):
		if ws_connect is None:
			raise ConfigError("Nostr needs the websockets package: install Products.SocialPublisher[nostr]")
		event = payload["event"]
		if not verify_event(event):
			raise PermanentError("the prepared event has no valid signature")
		relays = self._relays()
		needed = self._min_ok(relays)
		with ThreadPoolExecutor(max_workers=min(8, len(relays))) as pool:
			results = dict(zip(relays, pool.map(lambda url: self._publish(url, event), relays)))
		accepted = [url for url, r in results.items() if r["ok"]]
		details = {"relays": results, "accepted": len(accepted), "needed": needed}
		if len(accepted) < needed:
			failed = [r for r in results.values() if not r["ok"]]
			message = f"{len(accepted)} of {len(relays)} relays accepted, {needed} needed"
			if failed and all(r["permanent"] for r in failed):
				raise PermanentError(message, details)
			raise TemporaryError(message, details)
		nevent = bech32.nevent(
			bytes.fromhex(event["id"]),
			relays=accepted[:2],
			author=bytes.fromhex(event["pubkey"]),
			kind=1,
		)
		return {
			"remote_id": event["id"],
			"url": (self.setting("viewer_url") or "https://njump.me/") + nevent,
			"details": details,
		}

	def _publish(self, url, event):
		"""Send one event to one relay. Returns {"ok", "permanent", "message"}; never raises."""
		deadline = time.monotonic() + self.timeout
		try:
			with ws_connect(url, open_timeout=self.timeout, close_timeout=2, max_size=MAX_MESSAGE) as ws:
				ws.send(json.dumps(["EVENT", event], ensure_ascii=False))
				while True:
					remaining = deadline - time.monotonic()
					if remaining <= 0:
						return {"ok": False, "permanent": False, "message": "timeout"}
					try:
						message = json.loads(ws.recv(timeout=remaining))
					except TimeoutError:
						return {"ok": False, "permanent": False, "message": "timeout"}
					if not isinstance(message, list) or not message:
						continue
					if message[0] == "OK" and len(message) >= 3 and message[1] == event["id"]:
						text = short(message[3] if len(message) > 3 else "")
						if message[2] is True or text.startswith("duplicate:"):
							return {"ok": True, "permanent": False, "message": text}
						return {
							"ok": False,
							"permanent": text.startswith(PERMANENT_PREFIXES),
							"message": text or "rejected",
						}
					if message[0] == "NOTICE" and len(message) > 1:
						LOG.info("relay %s notice: %s", url, short(message[1]))
		except TimeoutError:
			return {"ok": False, "permanent": False, "message": "timeout"}
		except (OSError, ValueError) as exc:
			return {"ok": False, "permanent": False, "message": short(f"{type(exc).__name__}: {exc}")}
		except Exception as exc:
			return {"ok": False, "permanent": False, "message": short(f"{type(exc).__name__}: {exc}")}

	def test_connection(self):
		"""Connects to every relay (no post) and checks the key. Returns {"ok", "message", "relays"}."""
		self.validate()
		if ws_connect is None:
			raise ConfigError("Nostr needs the websockets package: install Products.SocialPublisher[nostr]")
		relays = self._relays()

		def probe(url):
			try:
				with ws_connect(url, open_timeout=self.timeout, close_timeout=2, max_size=MAX_MESSAGE):
					return "reachable"
			except Exception as exc:
				return short(f"{type(exc).__name__}: {exc}", 120)

		with ThreadPoolExecutor(max_workers=min(8, len(relays))) as pool:
			results = dict(zip(relays, pool.map(probe, relays)))
		reachable = sum(1 for r in results.values() if r == "reachable")
		needed = self._min_ok(relays)
		return {
			"ok": reachable >= needed,
			"message": f"key {self.identify()[:16]}…; {reachable} of {len(relays)} relays reachable, {needed} needed",
			"relays": results,
		}

	# Account action: import the relay list (NIP-65)

	def run_action(self, action_id):
		if action_id != "import_relays":
			raise ConfigError(f"unknown action {action_id}")
		if ws_connect is None:
			raise ConfigError("Nostr needs the websockets package: install Products.SocialPublisher[nostr]")
		pubkey = bip340.pubkey(self._seckey()).hex()
		index = self._relays("index_relays")
		with ThreadPoolExecutor(max_workers=min(8, len(index))) as pool:
			found = [ev for events in pool.map(lambda url: self._fetch_relay_list(url, pubkey), index) for ev in events]
		valid = [
			ev for ev in found
			if ev.get("kind") == 10002 and ev.get("pubkey") == pubkey and verify_event(ev)
		]
		if not valid:
			return {
				"message": "No published relay list found for this key. The current relays stay.",
				"proposed": {},
			}
		newest = max(valid, key=lambda ev: ev.get("created_at", 0))
		write = []
		read_only = []
		for tag in newest.get("tags", []):
			if not (isinstance(tag, list) and len(tag) >= 2 and tag[0] == "r"):
				continue
			url = normalise_relay(tag[1], allow_loopback_ws=False)
			if url is None:
				continue
			marker = tag[2] if len(tag) > 2 else ""
			target = read_only if marker == "read" else write
			if url not in target and len(write) + len(read_only) < MAX_RELAYS:
				target.append(url)
		if not write:
			return {
				"message": "The published relay list has no relays for posting. The current relays stay.",
				"proposed": {},
				"read_only": read_only,
			}
		return {
			"message": f"Found {len(write)} relays for posting in the relay list published "
				+ time.strftime("%Y-%m-%d", time.gmtime(newest.get("created_at", 0))) + ".",
			"proposed": {"relays": write},
			"read_only": read_only,
		}

	def _fetch_relay_list(self, url, pubkey):
		"""Kind-10002 events of pubkey from one relay (unverified; the caller verifies). Never raises."""
		sub = "sp" + secrets.token_hex(8)
		events = []
		deadline = time.monotonic() + self.timeout
		try:
			with ws_connect(url, open_timeout=self.timeout, close_timeout=2, max_size=MAX_MESSAGE) as ws:
				ws.send(json.dumps(["REQ", sub, {"kinds": [10002], "authors": [pubkey], "limit": 1}]))
				while len(events) < 5:
					remaining = deadline - time.monotonic()
					if remaining <= 0:
						break
					try:
						message = json.loads(ws.recv(timeout=remaining))
					except TimeoutError:
						break
					if not isinstance(message, list) or len(message) < 2 or message[1] != sub:
						continue
					if message[0] == "EVENT" and len(message) >= 3 and isinstance(message[2], dict):
						events.append(message[2])
					elif message[0] in ("EOSE", "CLOSED"):
						break
				try:
					ws.send(json.dumps(["CLOSE", sub]))
				except Exception:
					pass
		except Exception as exc:
			LOG.info("relay list from %s: %s", url, short(f"{type(exc).__name__}: {exc}"))
		return events
