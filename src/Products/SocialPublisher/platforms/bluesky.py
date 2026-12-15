"""Bluesky through the AT Protocol (docs.bsky.app; lexicons app.bsky.feed.post, app.bsky.richtext.facet,
app.bsky.embed.images, app.bsky.embed.external).

The account is a handle and an app password (Settings → Privacy and security → App passwords), never the account
password: an app password cannot change the account and can be revoked on its own.
- Session: com.atproto.server.createSession at the entryway (bsky.social); later calls go to the account's PDS
  from the DID document. One session per delivery (the limits, 30 per 5 minutes, leave plenty of room).
- Post: com.atproto.repo.createRecord, collection app.bsky.feed.post. Text up to 300 graphemes. Links, #tags and
  @mentions are not detected by Bluesky: the client sends them as facets with UTF-8 byte offsets.
- Images: com.atproto.repo.uploadBlob (up to 1,000,000 bytes each), up to 4 per post with alt texts.
- A link without images gets a link card (app.bsky.embed.external): title, description and image are read from
  the page's Open Graph tags, like Bluesky's own app does.
Free: no cost. Videos are not supported yet (they go through Bluesky's separate video service).
"""

import html.parser
import http.client
import json
import re
import ssl
import time
import unicodedata
from datetime import datetime
from datetime import timezone
from urllib.parse import quote
from urllib.parse import urlencode
from urllib.parse import urljoin
from urllib.parse import urlsplit

from Products.SocialPublisher.lib import media as media_lib
from Products.SocialPublisher.platforms.base import ConfigError
from Products.SocialPublisher.platforms.base import Field
from Products.SocialPublisher.platforms.base import PermanentError
from Products.SocialPublisher.platforms.base import Platform
from Products.SocialPublisher.platforms.base import TemporaryError
from Products.SocialPublisher.platforms.base import UnknownOutcomeError

DEFAULT_SERVICE = "https://bsky.social"
DEFAULT_VIEWER = "https://bsky.app"
MAX_GRAPHEMES = 300
MAX_BYTES = 3000
MAX_IMAGES = 4
MAX_IMAGE_BYTES = 1000000
MAX_RESPONSE = 256 * 1024
MAX_PAGE = 512 * 1024
PAGE_SECONDS = 30                           # for reading the page of a link card
IMAGE_TYPES = ("image/jpeg", "image/png", "image/webp", "image/gif")
APP_PASSWORD = re.compile(r"^[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}$")
HANDLE = re.compile(r"^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]$")
URL_RE = re.compile(r"https?://[^\s<>\"]+")
TAG_RE = re.compile(r"(?<![\w#])#([^\s#.,;:!?()\[\]{}<>\"'　]+)")
MENTION_RE = re.compile(r"(?<![\w@])@(([a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z][a-zA-Z0-9-]*[a-zA-Z0-9])")
TRAILING = ".,;:!?'\""


def short(text, limit=300):
	text = "".join(ch if ch.isprintable() else " " for ch in str(text))
	return text if len(text) <= limit else text[: limit - 1] + "…"


def graphemes(text):
	"""Number of user-perceived characters (an approximation of Unicode extended grapheme clusters).

	Joined to the character before: combining marks, variation selectors, skin tones, emoji tag characters, the
	character after a zero-width joiner, the second regional indicator of a flag and LF after CR.
	"""
	count = 0
	previous = ""
	join_next = False
	regional_open = False
	for ch in text:
		code = ord(ch)
		regional = 0x1F1E6 <= code <= 0x1F1FF
		extend = (
			unicodedata.category(ch) in ("Mn", "Me", "Mc")
			or 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF
			or 0x1F3FB <= code <= 0x1F3FF or 0xE0020 <= code <= 0xE007F
			or code == 0x200D
			or (ch == "\n" and previous == "\r")
		)
		if count and (extend or join_next or (regional and regional_open)):
			regional_open = False
		else:
			count += 1
			regional_open = regional
		join_next = code == 0x200D
		previous = ch
	return count


def _span(text, start, end):
	"""UTF-8 byte offsets of text[start:end]."""
	before = len(text[:start].encode("utf-8"))
	return {"byteStart": before, "byteEnd": before + len(text[start:end].encode("utf-8"))}


def find_links(text):
	links = []
	for match in URL_RE.finditer(text):
		url = match.group(0).rstrip(TRAILING)
		while url.endswith(")") and url.count(")") > url.count("("):
			url = url[:-1]
		if urlsplit(url).hostname:
			links.append((match.start(), match.start() + len(url), url))
	return links


def find_tags(text, taken):
	tags = []
	for match in TAG_RE.finditer(text):
		tag = match.group(1).rstrip(TRAILING)
		start, end = match.start(), match.start() + 1 + len(tag)
		if not tag or tag.isdigit() or graphemes(tag) > 64 or any(s < end and start < e for s, e in taken):
			continue
		tags.append((start, end, tag))
	return tags


def find_mentions(text, taken):
	found = []
	for match in MENTION_RE.finditer(text):
		start, end = match.span()
		if any(s < end and start < e for s, e in taken):
			continue
		found.append((start, end, match.group(1).lower()))
	return found


class _PageMeta(html.parser.HTMLParser):
	"""Open Graph / Twitter / <title> of a page's <head>."""

	def __init__(self):
		super().__init__(convert_charrefs=True)
		self.meta = {}
		self.title = ""
		self._in_title = False

	def handle_starttag(self, tag, attrs):
		attrs = {k.lower(): (v or "") for k, v in attrs}
		if tag == "meta":
			key = (attrs.get("property") or attrs.get("name") or "").lower()
			if key in ("og:title", "og:description", "og:image", "twitter:title", "twitter:description",
					"twitter:image", "description") and key not in self.meta:
				self.meta[key] = attrs.get("content", "").strip()
		elif tag == "title":
			self._in_title = True

	def handle_endtag(self, tag):
		if tag == "title":
			self._in_title = False

	def handle_data(self, data):
		if self._in_title and len(self.title) < 500:
			self.title += data


class Bluesky(Platform):
	id = "bluesky"
	title = "Bluesky"
	max_length = MAX_GRAPHEMES
	media_support = True
	fields = (
		Field("handle", "Handle", required=True,
			help="Your Bluesky handle, e.g. yourname.bsky.social (or your own domain)."),
		Field("app_password", "App password", secret=True, required=True,
			help="Bluesky → Settings → Privacy and security → App passwords → Add. Form xxxx-xxxx-xxxx-xxxx. "
				"Never your account password."),
		Field("language", "Language of the posts", default="",
			help="Optional language codes, e.g. en or pt, en (helps Bluesky's language filters)."),
		Field("link_card", "Show a card for the link", type="boolean", default=True,
			help="Without images, the link gets a card with the page's title, description and image."),
		Field("service", "Server (PDS or entryway)", default=DEFAULT_SERVICE, advanced=True,
			help="Only for accounts on their own server."),
		Field("viewer_url", "Link to posts", default=DEFAULT_VIEWER, advanced=True),
	)

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self._session = None

	# Settings

	def _handle(self):
		return str(self.setting("handle") or "").strip().lstrip("@").lower()

	def _service(self):
		url = str(self.setting("service") or DEFAULT_SERVICE).rstrip("/")
		parts = urlsplit(url)
		if parts.scheme != "https" and parts.hostname not in ("127.0.0.1", "localhost"):
			raise ConfigError("the server address must start with https://")
		return url

	def validate(self):
		super().validate()
		if not HANDLE.match(self._handle()):
			raise ConfigError("the handle looks wrong: e.g. yourname.bsky.social")
		if not APP_PASSWORD.match(str(self.setting("app_password") or "").strip()):
			raise ConfigError("use an app password (Bluesky → Settings → Privacy and security → App passwords, "
				"form xxxx-xxxx-xxxx-xxxx), not your account password")
		self._service()

	def identify(self):
		return f"@{self._handle()}" if self._handle() else ""

	def profile_url(self):
		viewer = str(self.setting("viewer_url") or DEFAULT_VIEWER).rstrip("/")
		return f"{viewer}/profile/{self._handle()}" if self._handle() else ""

	def _langs(self):
		langs = [part.strip() for part in str(self.setting("language") or "").replace(";", ",").split(",")]
		return [lang for lang in langs if re.fullmatch(r"[a-zA-Z]{2,3}(-[a-zA-Z0-9]{2,8})*", lang)][:3]

	# Text

	def _text(self, text, link):
		text = (text or "").strip()
		if link:
			link = link.strip()
			if link not in text:
				text = f"{text}\n{link}" if text else link
		return text

	def check(self, text, link=None):
		full = self._text(text, link)
		length = graphemes(full)
		if not full:
			return {"ok": False, "length": 0, "max_length": MAX_GRAPHEMES, "warnings": ["the text is empty"]}
		warnings = []
		if length > MAX_GRAPHEMES:
			warnings.append(f"too long for Bluesky: {length} of {MAX_GRAPHEMES}")
		if len(full.encode("utf-8")) > MAX_BYTES:
			warnings.append(f"too long for Bluesky: {len(full.encode('utf-8'))} of {MAX_BYTES} bytes")
		return {"ok": not warnings, "length": length, "max_length": MAX_GRAPHEMES, "warnings": warnings}

	def prepare(self, text, link=None, media=None):
		full = self._text(text, link)
		result = self.check(text, link)
		if not result["ok"] and not (media and not full):
			raise PermanentError("; ".join(result["warnings"]))
		return {"text": full, "link": (link or "").strip(), "media": list(media or [])}

	# Media

	def check_media(self, sources):
		if not sources:
			return []
		if len(sources) > MAX_IMAGES:
			raise PermanentError(f"Bluesky takes at most {MAX_IMAGES} images per post")
		for source in sources:
			name = short(source.info.get("filename") or source.url or "file", 80)
			content_type = source.info.get("content_type")
			if source.kind == "video":
				raise PermanentError(f"videos to Bluesky are not supported yet: {name}")
			if content_type not in IMAGE_TYPES:
				raise PermanentError(f"Bluesky takes JPEG, PNG, WebP or GIF images: {name} is {short(content_type or '?', 40)}")
			size = source.info.get("size")
			if size and size > MAX_IMAGE_BYTES:
				raise PermanentError(f"{name} is larger than Bluesky takes ({MAX_IMAGE_BYTES:,} bytes, about 976 KB)")
		return []

	def dry_media(self, sources):
		self.check_media(sources)
		return [{"blob": None, "alt": s.info.get("alt", ""), "name": short(s.info.get("filename") or s.url or "image", 80)}
			for s in sources]

	def upload_media(self, sources):
		self.validate()
		for source in sources:
			source.fetch()
		self.check_media(sources)
		refs = []
		for source in sources:
			blob = self._upload_blob(source.open(), source.info["size"], source.info["content_type"])
			refs.append({"blob": blob, "alt": short(source.info.get("alt") or "", 2000),
				"name": short(source.info.get("filename") or "", 100)})
		return refs

	def _upload_blob(self, stream, size, content_type):
		session = self._login()
		status, data, _ = self._http("POST", f"{session['pds']}/xrpc/com.atproto.repo.uploadBlob",
			(stream, size), {"Content-Type": content_type, "Authorization": f"Bearer {session['accessJwt']}"})
		if status != 200 or not isinstance(data.get("blob"), dict):
			self._raise(status, data, "image upload")
		return data["blob"]

	# Sending

	def send(self, payload):
		self.validate()
		session = self._login()
		text = payload["text"]
		record = {
			"$type": "app.bsky.feed.post",
			"text": text,
			"createdAt": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
		}
		facets = self._facets(text)
		if facets:
			record["facets"] = facets
		if self._langs():
			record["langs"] = self._langs()
		images = [m for m in payload.get("media") or [] if m.get("blob")]
		if images:
			record["embed"] = {"$type": "app.bsky.embed.images", "images": [{"alt": m.get("alt") or "", "image": m["blob"]}
				for m in images]}
		elif payload.get("link") and self.setting("link_card") is not False:
			card = self._link_card(payload["link"])
			if card:
				record["embed"] = card
		status, data, _ = self._http("POST", f"{session['pds']}/xrpc/com.atproto.repo.createRecord",
			json.dumps({"repo": session["did"], "collection": "app.bsky.feed.post", "record": record}).encode("utf-8"),
			{"Content-Type": "application/json", "Authorization": f"Bearer {session['accessJwt']}"}, post=True)
		if status != 200:
			self._raise(status, data, "post")
		uri = str(data.get("uri") or "")
		if not uri.startswith("at://"):
			raise UnknownOutcomeError("Bluesky answered without a post address: check your profile", {"status": status})
		rkey = uri.rsplit("/", 1)[-1]
		viewer = str(self.setting("viewer_url") or DEFAULT_VIEWER).rstrip("/")
		return {"remote_id": uri, "url": f"{viewer}/profile/{quote(session['handle'], safe='.')}/post/{quote(rkey, safe='')}",
			"details": {"cid": short(data.get("cid", ""), 80)}}

	def _facets(self, text):
		facets = []
		links = find_links(text)
		taken = [(s, e) for s, e, _ in links]
		for start, end, url in links:
			facets.append({"index": _span(text, start, end),
				"features": [{"$type": "app.bsky.richtext.facet#link", "uri": url}]})
		tags = find_tags(text, taken)
		taken += [(s, e) for s, e, _ in tags]
		for start, end, tag in tags:
			facets.append({"index": _span(text, start, end),
				"features": [{"$type": "app.bsky.richtext.facet#tag", "tag": tag}]})
		for start, end, handle in find_mentions(text, taken):
			did = self._resolve_handle(handle)
			if did:
				facets.append({"index": _span(text, start, end),
					"features": [{"$type": "app.bsky.richtext.facet#mention", "did": did}]})
		facets.sort(key=lambda f: f["index"]["byteStart"])
		return facets

	def _resolve_handle(self, handle):
		"""DID of a mentioned handle, or None (the mention then stays plain text)."""
		try:
			status, data, _ = self._http("GET", f"{self._login()['pds']}/xrpc/com.atproto.identity.resolveHandle?"
				+ urlencode({"handle": handle}), None, {})
		except (TemporaryError, PermanentError):
			return None
		did = data.get("did") if status == 200 else None
		return did if isinstance(did, str) and did.startswith("did:") else None

	def _link_card(self, link):
		"""app.bsky.embed.external for a link, from the page's Open Graph tags; None if the page cannot be read."""
		try:
			page = self._fetch_page(link)
		except media_lib.MediaError:
			return None
		parser = _PageMeta()
		try:
			parser.feed(page)
		except Exception:
			return None
		meta = parser.meta
		title = meta.get("og:title") or meta.get("twitter:title") or parser.title.strip() or link
		description = meta.get("og:description") or meta.get("twitter:description") or meta.get("description") or ""
		card = {"uri": link, "title": short(title, 300), "description": short(description, 1000)}
		image = meta.get("og:image") or meta.get("twitter:image")
		if image:
			try:
				spool, size, content_type, _, _ = media_lib.download(urljoin(link, image), MAX_IMAGE_BYTES, timeout=self.timeout)
				try:
					if content_type in IMAGE_TYPES:
						card["thumb"] = self._upload_blob(spool, size, content_type)
				finally:
					spool.close()
			except media_lib.MediaError:
				pass
		return {"$type": "app.bsky.embed.external", "external": card}

	def _fetch_page(self, url):
		"""The HTML of a public page (first 512 KB), following up to 3 redirects."""
		deadline = time.monotonic() + PAGE_SECONDS
		for _redirect in range(4):
			parts, conn = media_lib.open_public(url, self.timeout)
			path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
			try:
				conn.request("GET", path, headers={"User-Agent": "Products.SocialPublisher (link card)",
					"Accept": "text/html"})
				response = conn.getresponse()
				if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
					url = urljoin(url, response.getheader("Location"))
					continue
				content_type = (response.getheader("Content-Type") or "").lower()
				if response.status != 200 or "html" not in content_type:
					raise media_lib.MediaError("not an html page")
				charset = re.search(r"charset=([\w-]+)", content_type)
				page = b"".join(media_lib.read_limited(response, MAX_PAGE, deadline))[:MAX_PAGE]
				return page.decode(charset.group(1) if charset else "utf-8", "replace")
			except media_lib.MediaError:
				raise
			except (OSError, ValueError, http.client.HTTPException, LookupError) as exc:
				raise media_lib.MediaError(short(exc, 100)) from None
			finally:
				conn.close()
		raise media_lib.MediaError("too many redirects")

	def test_connection(self):
		self.validate()
		session = self._login()
		return {"ok": True, "message": f"logged in as @{short(session['handle'], 80)}"
			+ (f" ({short(session['email'], 80)})" if session.get("email") else "")}

	# Session and HTTP

	def _login(self):
		if self._session:
			return self._session
		service = self._service()
		status, data, _ = self._http("POST", f"{service}/xrpc/com.atproto.server.createSession", json.dumps({
			"identifier": self._handle(),
			"password": str(self.setting("app_password") or "").strip(),
		}).encode("utf-8"), {"Content-Type": "application/json"})
		if status != 200 or not data.get("accessJwt") or not data.get("did"):
			if status == 401:
				raise ConfigError("Bluesky refused the handle or app password: check both, or create a new app password",
					{"status": status, "detail": short(data.get("message") or data.get("error") or "", 200)})
			self._raise(status, data, "login")
		pds = service
		for entry in (data.get("didDoc") or {}).get("service") or []:
			if isinstance(entry, dict) and str(entry.get("id", "")).endswith("#atproto_pds"):
				endpoint = str(entry.get("serviceEndpoint") or "").rstrip("/")
				if endpoint.startswith("https://"):
					pds = endpoint
		self._session = {"accessJwt": data["accessJwt"], "did": data["did"], "handle": data.get("handle") or self._handle(),
			"email": data.get("email") or "", "pds": pds}
		return self._session

	def _connection(self, parts):
		if parts.scheme == "https":
			return http.client.HTTPSConnection(parts.hostname, parts.port, timeout=self.timeout,
				context=ssl.create_default_context())
		return http.client.HTTPConnection(parts.hostname, parts.port, timeout=self.timeout)

	def _http(self, method, url, body, headers, post=False):
		"""(status, JSON dict, lower-case headers). body: bytes, or (stream, length) for blobs."""
		parts = urlsplit(url)
		path = parts.path + (f"?{parts.query}" if parts.query else "")
		headers = dict(headers, **{"User-Agent": "Products.SocialPublisher", "Accept": "application/json"})
		conn = self._connection(parts)
		try:
			try:
				if isinstance(body, tuple):
					stream, length = body
					conn.putrequest(method, path)
					for name, value in dict(headers, **{"Content-Length": str(length)}).items():
						conn.putheader(name, value)
					conn.endheaders()
					while chunk := stream.read(256 * 1024):
						conn.send(chunk)
				else:
					conn.request(method, path, body=body, headers=headers)
			except (OSError, http.client.HTTPException) as exc:
				raise TemporaryError(f"could not reach Bluesky: {short(exc, 120)}") from None
			try:
				response = conn.getresponse()
				status = response.status
				answer_headers = {k.lower(): v for k, v in response.getheaders()}
				content = response.read(MAX_RESPONSE)
			except (OSError, http.client.HTTPException) as exc:
				if post:
					raise UnknownOutcomeError(f"no answer after sending ({short(exc, 120)}): check your Bluesky profile") from None
				raise TemporaryError(f"no answer from Bluesky: {short(exc, 120)}") from None
		finally:
			conn.close()
		try:
			data = json.loads(content.decode("utf-8")) if content else {}
		except (UnicodeDecodeError, ValueError):
			data = {}
		data = data if isinstance(data, dict) else {}
		self._last_headers = answer_headers
		return status, data, answer_headers

	def _raise(self, status, data, step):
		error = short(data.get("error") or "", 60)
		detail = short(data.get("message") or error or f"HTTP {status}", 200)
		details = {"status": status, "error": error, "detail": detail, "step": step}
		if status == 429 or error == "RateLimitExceeded":
			reset = (getattr(self, "_last_headers", {}) or {}).get("ratelimit-reset", "")
			if reset.isdigit():
				details["retry_after"] = max(0, int(reset) - int(time.time()))
			raise TemporaryError(f"Bluesky rate limit ({detail})", details)
		if status == 401 or error in ("ExpiredToken", "InvalidToken", "AuthenticationRequired"):
			raise ConfigError(f"Bluesky refused the login ({detail}): check the app password", details)
		if error in ("AccountTakedown", "AccountDeactivated"):
			raise ConfigError(f"the Bluesky account cannot post ({detail})", details)
		if status >= 500:
			raise TemporaryError(f"Bluesky server error {status}: {detail}", details)
		raise PermanentError(f"Bluesky refused the {step} ({error or status}): {detail}", details)
