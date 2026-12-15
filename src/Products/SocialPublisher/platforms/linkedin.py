"""LinkedIn member posts (learn.microsoft.com/linkedin, read 2026-12-14).

Self-serve app with the products "Share on LinkedIn" (scope w_member_social) and "Sign In with LinkedIn using
OpenID Connect" (openid, profile). OAuth 2.0 authorization code flow, confidential client:
- authorize https://www.linkedin.com/oauth/v2/authorization, token POST https://www.linkedin.com/oauth/v2/accessToken;
- access tokens last 60 days; refresh tokens only for "a limited set of partners", so the owner connects again
  (the Accounts tab shows the expiry; consent is skipped while the member is logged in);
- the member: GET https://api.linkedin.com/v2/userinfo → sub → urn:li:person:<sub>.
Posts API: POST /rest/posts (headers Linkedin-Version YYYYMM, X-Restli-Protocol-Version 2.0.0), id in the
x-restli-id header. Commentary in the "little" text format: reserved characters escaped with a backslash.
Images: /rest/images?action=initializeUpload → PUT to uploadUrl. Videos: /rest/videos?action=initializeUpload →
PUT each 4 MB part (ETag) → finalizeUpload. Free: no cost.
"""

import http.client
import json
import re
import ssl
import time
from urllib.parse import quote
from urllib.parse import urlencode
from urllib.parse import urlsplit

from Products.SocialPublisher.platforms.base import ConfigError
from Products.SocialPublisher.platforms.base import Field
from Products.SocialPublisher.platforms.base import PermanentError
from Products.SocialPublisher.platforms.base import Platform
from Products.SocialPublisher.platforms.base import TemporaryError
from Products.SocialPublisher.platforms.base import UnknownOutcomeError

DEFAULT_API = "https://api.linkedin.com"
DEFAULT_AUTH = "https://www.linkedin.com"
DEFAULT_VERSION = "202611"
SCOPES = ("openid", "profile", "w_member_social")
MAX_TEXT = 3000                    # LinkedIn's limit for a post; the API docs give no number
MB = 1024 * 1024
LIMITS = {"image": 100 * MB, "gif": 100 * MB, "video": 500 * MB}
MAX_IMAGES = 20
PART = 4194304                     # video parts: 4 MB, as the upload instructions give them
EXPIRY_WARNING = 7 * 86400
PROCESSING_WAIT = 300
MAX_RESPONSE = 256 * 1024
RESERVED = re.compile(r"([|{}@\[\]()<>\\*_~]|#(?![\w]))")


def short(text, limit=300):
	text = "".join(ch if ch.isprintable() else " " for ch in str(text))
	return text if len(text) <= limit else text[: limit - 1] + "…"


def little(text):
	"""Escape LinkedIn's reserved characters; "#word" stays a hashtag."""
	return RESERVED.sub(r"\\\1", text)


class LinkedIn(Platform):
	id = "linkedin"
	title = "LinkedIn"
	max_length = MAX_TEXT
	uses_authorization = True
	media_support = True
	fields = (
		Field("client_id", "Client ID", required=True,
			help="From your app at linkedin.com/developers (Auth tab), with the products \"Share on LinkedIn\" and "
				"\"Sign In with LinkedIn using OpenID Connect\"."),
		Field("client_secret", "Client Secret", secret=True, required=True),
		Field("callback_url", "Callback URL (only if different)", default="",
			help="Leave empty to use this object's address. LinkedIn must list the same URL under Authorized "
				"redirect URLs."),
		Field("api_version", "API version (Linkedin-Version)", default=DEFAULT_VERSION, advanced=True,
			help="YYYYMM. LinkedIn retires versions after about a year: raise it when LinkedIn announces it."),
		Field("api_base", "API address", default=DEFAULT_API, advanced=True),
		Field("auth_base", "Authorization address", default=DEFAULT_AUTH, advanced=True),
	)

	# Settings

	def _base(self, field, default):
		url = str(self.setting(field) or default).rstrip("/")
		parts = urlsplit(url)
		if parts.scheme != "https" and parts.hostname not in ("127.0.0.1", "localhost"):
			raise ConfigError(f"the {field.replace('_', ' ')} must start with https://")
		return url

	def _validate_app(self):
		super().validate()
		self._base("api_base", DEFAULT_API)
		self._base("auth_base", DEFAULT_AUTH)
		if not re.fullmatch(r"20\d{4}", str(self.setting("api_version") or DEFAULT_VERSION)):
			raise ConfigError("the API version has the form YYYYMM, e.g. 202611")

	def callback_url(self, default):
		return (self.setting("callback_url") or "").strip() or default

	def validate(self):
		self._validate_app()
		if not self.tokens.get("access_token"):
			raise ConfigError("not connected to LinkedIn: click \"Connect\"")
		if float(self.tokens.get("expires_ts") or 0) <= time.time():
			raise ConfigError("the LinkedIn connection has expired (LinkedIn allows 60 days): click \"Connect again\"")

	def identify(self):
		return short(self.tokens.get("name", ""), 80)

	def _author(self):
		return f"urn:li:person:{self.tokens.get('sub', '')}"

	def connection_status(self):
		if not self.tokens.get("access_token"):
			return ""
		name = short(self.tokens.get("name") or "a LinkedIn member", 80)
		expires = float(self.tokens.get("expires_ts") or 0)
		day = time.strftime("%Y/%m/%d", time.gmtime(expires))
		if expires <= time.time():
			return f"connected as {name}, but the connection expired on {day}: click Connect again"
		text = f"connected as {name} until {day}"
		if expires - time.time() < EXPIRY_WARNING:
			text += " (soon: click Connect again)"
		return text

	def limit_note(self):
		expires = float(self.tokens.get("expires_ts") or 0)
		if self.tokens.get("access_token") and expires - time.time() < EXPIRY_WARNING:
			return "connection expires " + time.strftime("%Y/%m/%d", time.gmtime(expires))
		return ""

	# Authorization (authorization code, confidential client)

	def start_authorization(self, redirect_uri, state):
		self._validate_app()
		query = urlencode({
			"response_type": "code",
			"client_id": self.setting("client_id"),
			"redirect_uri": redirect_uri,
			"state": state,
			"scope": " ".join(SCOPES),
		}, quote_via=quote)
		return f"{self._base('auth_base', DEFAULT_AUTH)}/oauth/v2/authorization?{query}", {}

	def finish_authorization(self, code, redirect_uri, private):
		self._validate_app()
		status, data, _ = self._http("POST", f"{self._base('auth_base', DEFAULT_AUTH)}/oauth/v2/accessToken",
			urlencode({
				"grant_type": "authorization_code",
				"code": code,
				"redirect_uri": redirect_uri,
				"client_id": self.setting("client_id"),
				"client_secret": self.setting("client_secret"),
			}).encode("ascii"), {"Content-Type": "application/x-www-form-urlencoded"})
		if status != 200 or not data.get("access_token"):
			detail = short(data.get("error_description") or data.get("error") or f"HTTP {status}", 200)
			raise ConfigError(f"LinkedIn refused the token request ({detail}): click Connect again")
		granted = set(str(data.get("scope", "")).replace(",", " ").split())
		missing = [s for s in SCOPES if granted and s not in granted]
		if missing:
			raise ConfigError(f"LinkedIn did not grant {', '.join(missing)}: add the products \"Share on LinkedIn\" and "
				f"\"Sign In with LinkedIn using OpenID Connect\" to the app, then Connect again")
		now = time.time()
		tokens = {
			"access_token": data["access_token"],
			"expires_ts": now + int(data.get("expires_in") or 0),
			"scope": " ".join(sorted(granted)),
			"connected_ts": now,
		}
		self.tokens = tokens
		status, user, _ = self._api_call("GET", "/v2/userinfo", None, versioned=False)
		if status != 200 or not user.get("sub"):
			raise ConfigError("LinkedIn did not say who is connected (userinfo): check the OpenID Connect product")
		tokens["sub"] = short(user["sub"], 100)
		tokens["name"] = short(user.get("name") or " ".join(filter(None, (user.get("given_name"), user.get("family_name")))), 80)
		return tokens

	def revoke_tokens(self):
		token = self.tokens.get("access_token")
		if not token:
			return
		try:
			self._http("POST", f"{self._base('auth_base', DEFAULT_AUTH)}/oauth/v2/revoke", urlencode({
				"token": token,
				"client_id": self.setting("client_id"),
				"client_secret": self.setting("client_secret"),
			}).encode("ascii"), {"Content-Type": "application/x-www-form-urlencoded"})
		except Exception:
			pass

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
		if not full:
			return {"ok": False, "length": 0, "max_length": MAX_TEXT, "warnings": ["the text is empty"]}
		warnings = []
		if len(full) > MAX_TEXT:
			warnings.append(f"too long for LinkedIn: {len(full)} of {MAX_TEXT}")
		return {"ok": len(full) <= MAX_TEXT, "length": len(full), "max_length": MAX_TEXT, "warnings": warnings}

	def prepare(self, text, link=None, media=None):
		full = self._text(text, link)
		result = self.check(text, link)
		if not result["ok"] and not (media and not full):
			raise PermanentError("; ".join(result["warnings"]))
		body = {
			"author": self._author(),
			"commentary": little(full),
			"visibility": "PUBLIC",
			"distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [], "thirdPartyDistributionChannels": []},
			"lifecycleState": "PUBLISHED",
			"isReshareDisabledByAuthor": False,
		}
		media = list(media or [])
		if len(media) == 1:
			item = {"id": media[0]["id"]}
			if media[0].get("kind") == "video":
				item["title"] = short(media[0].get("alt") or media[0].get("name") or "Video", 200)
			elif media[0].get("alt"):
				item["altText"] = short(media[0]["alt"], 4000)
			body["content"] = {"media": item}
		elif media:
			body["content"] = {"multiImage": {"images": [
				dict({"id": m["id"]}, **({"altText": short(m["alt"], 4000)} if m.get("alt") else {})) for m in media]}}
		return {"body": body}

	# Media: uploaded before the post

	def check_media(self, sources):
		if not sources:
			return []
		for source in sources:
			name = short(source.info.get("filename") or source.url or "file", 80)
			kind = source.kind
			if not kind:
				raise PermanentError(f"LinkedIn cannot post {name} ({short(source.info.get('content_type', '?'), 40)})")
			if kind == "video" and source.info.get("content_type") != "video/mp4":
				raise PermanentError(f"LinkedIn takes videos as MP4 only: {name}")
			size = source.info.get("size")
			if size and size > LIMITS[kind]:
				raise PermanentError(f"{name} is larger than LinkedIn takes ({LIMITS[kind] // MB} MB)")
		if any(s.kind == "video" for s in sources) and len(sources) > 1:
			raise PermanentError("LinkedIn takes either images (up to 20) or one video per post")
		if len(sources) > MAX_IMAGES:
			raise PermanentError(f"LinkedIn takes at most {MAX_IMAGES} images per post")
		return []

	def dry_media(self, sources):
		self.check_media(sources)
		return [{"id": f"(uploaded when posting: {short(s.info.get('filename') or s.url or s.kind, 60)})",
			"kind": s.kind, "alt": s.info.get("alt", ""), "name": short(s.info.get("filename") or "", 100)} for s in sources]

	def upload_media(self, sources):
		self.validate()
		for source in sources:
			source.fetch()
		self.check_media(sources)
		refs = []
		for source in sources:
			urn = self._upload_video(source) if source.kind == "video" else self._upload_image(source)
			refs.append({"id": urn, "kind": source.kind, "alt": source.info.get("alt", ""),
				"name": short(source.info.get("filename") or "", 100)})
		return refs

	def _upload_image(self, source):
		status, data, _ = self._api_call("POST", "/rest/images?action=initializeUpload",
			{"initializeUploadRequest": {"owner": self._author()}})
		value = data.get("value") or {}
		if status != 200 or not value.get("uploadUrl") or not value.get("image"):
			self._raise(status, data, "image upload")
		self._put(value["uploadUrl"], source.open(), source.info["size"])
		return value["image"]

	def _upload_video(self, source):
		size = source.info["size"]
		status, data, _ = self._api_call("POST", "/rest/videos?action=initializeUpload", {"initializeUploadRequest": {
			"owner": self._author(), "fileSizeBytes": size, "uploadCaptions": False, "uploadThumbnail": False}})
		value = data.get("value") or {}
		if status != 200 or not value.get("video") or not value.get("uploadInstructions"):
			self._raise(status, data, "video upload")
		stream = source.open()
		etags = []
		for part in value["uploadInstructions"]:
			first, last = int(part["firstByte"]), int(part["lastByte"])
			stream.seek(first)
			etags.append(self._put(part["uploadUrl"], stream, last - first + 1))
		status, data, _ = self._api_call("POST", "/rest/videos?action=finalizeUpload", {"finalizeUploadRequest": {
			"video": value["video"], "uploadToken": value.get("uploadToken", ""), "uploadedPartIds": etags}})
		if status not in (200, 201, 204):
			self._raise(status, data, "video upload")
		self._wait_video(value["video"])
		return value["video"]

	def _wait_video(self, urn):
		deadline = time.time() + PROCESSING_WAIT
		while True:
			status, data, _ = self._api_call("GET", f"/rest/videos/{quote(urn, safe='')}", None)
			state = data.get("status") if status == 200 else ""
			if state == "AVAILABLE":
				return
			if state == "PROCESSING_FAILED":
				raise PermanentError("LinkedIn could not process the video", {"video": urn})
			if time.time() > deadline:
				raise TemporaryError("LinkedIn is still processing the video: try again later", {"video": urn})
			time.sleep(5)

	# Sending

	def send(self, payload):
		self.validate()
		status, data, headers = self._api_call("POST", "/rest/posts", payload["body"], post=True)
		post_id = headers.get("x-restli-id", "")
		if status == 201 and post_id.startswith("urn:li:"):
			return {"remote_id": post_id, "url": f"https://www.linkedin.com/feed/update/{post_id}/",
				"details": {"status": status}}
		if status == 201:
			raise UnknownOutcomeError("LinkedIn answered without a post id: check your LinkedIn profile", {"status": status})
		self._raise(status, data, "post")

	def test_connection(self):
		self.validate()
		status, user, _ = self._api_call("GET", "/v2/userinfo", None, versioned=False)
		if status != 200:
			try:
				self._raise(status, user, "test")
			except Exception as exc:
				return {"ok": False, "message": short(exc)}
		same = user.get("sub") == self.tokens.get("sub")
		message = f"logged in as {short(user.get('name', ''), 80)}; {self.connection_status()}"
		if not same:
			message += ": but a different member than the one connected: Connect again"
		return {"ok": same, "message": message}

	# HTTP

	def _api_call(self, method, path, body, versioned=True, post=False):
		headers = {"Authorization": f"Bearer {self.tokens.get('access_token', '')}"}
		if versioned:
			headers["Linkedin-Version"] = str(self.setting("api_version") or DEFAULT_VERSION)
			headers["X-Restli-Protocol-Version"] = "2.0.0"
		raw = None
		if body is not None:
			raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
			headers["Content-Type"] = "application/json"
		return self._http(method, f"{self._base('api_base', DEFAULT_API)}{path}", raw, headers, post=post)

	def _put(self, url, stream, length):
		"""Upload bytes to a LinkedIn upload URL; returns the ETag (video parts)."""
		parts = urlsplit(url)
		if parts.scheme != "https" and parts.hostname not in ("127.0.0.1", "localhost"):
			raise PermanentError("LinkedIn gave an upload address that is not https://")
		status, data, headers = self._http("PUT", url, (stream, length), {
			"Authorization": f"Bearer {self.tokens.get('access_token', '')}",
			"Content-Type": "application/octet-stream",
		})
		if status not in (200, 201):
			self._raise(status, data, "upload")
		return headers.get("etag", "")

	def _http(self, method, url, body, headers, post=False):
		"""(status, JSON dict, lower-case headers). body: bytes, or (stream, length) for uploads."""
		parts = urlsplit(url)
		path = parts.path + (f"?{parts.query}" if parts.query else "")
		headers = dict(headers, **{"User-Agent": "Products.SocialPublisher", "Accept": "application/json"})
		timeout = max(self.timeout, 120) if isinstance(body, tuple) else self.timeout
		if parts.scheme == "https":
			conn = http.client.HTTPSConnection(parts.hostname, parts.port, timeout=timeout, context=ssl.create_default_context())
		else:
			conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
		try:
			try:
				if isinstance(body, tuple):
					stream, length = body
					conn.putrequest(method, path)
					for name, value in dict(headers, **{"Content-Length": str(length)}).items():
						conn.putheader(name, value)
					conn.endheaders()
					left = length
					while left > 0:
						chunk = stream.read(min(256 * 1024, left))
						if not chunk:
							break
						conn.send(chunk)
						left -= len(chunk)
				else:
					conn.request(method, path, body=body, headers=headers)
			except (OSError, http.client.HTTPException) as exc:
				raise TemporaryError(f"could not reach LinkedIn: {short(exc, 120)}") from None
			try:
				response = conn.getresponse()
				status = response.status
				answer_headers = {k.lower(): v for k, v in response.getheaders()}
				content = response.read(MAX_RESPONSE)
			except (OSError, http.client.HTTPException) as exc:
				if post:
					raise UnknownOutcomeError(
						f"no answer after sending ({short(exc, 120)}): check your LinkedIn profile") from None
				raise TemporaryError(f"no answer from LinkedIn: {short(exc, 120)}") from None
		finally:
			conn.close()
		try:
			data = json.loads(content.decode("utf-8")) if content else {}
		except (UnicodeDecodeError, ValueError):
			data = {"message": short(content[:300])}
		return status, data if isinstance(data, dict) else {}, answer_headers

	def _raise(self, status, data, step):
		detail = short(data.get("message") or data.get("error_description") or data.get("code") or f"HTTP {status}", 200)
		details = {"status": status, "detail": detail, "step": step}
		if status == 401:
			raise ConfigError(f"LinkedIn refused the connection ({detail}): click Connect again", details)
		if status == 403:
			raise PermanentError(f"LinkedIn does not allow this ({detail}): check the app's products", details)
		if status == 426 or "version" in detail.lower() and status == 400:
			raise ConfigError(f"LinkedIn refused the API version ({detail}): raise the API version setting", details)
		if status == 429:
			raise TemporaryError(f"LinkedIn rate limit: {detail}", details)
		if status >= 500:
			raise TemporaryError(f"LinkedIn server error {status}: {detail}", details)
		raise PermanentError(f"LinkedIn refused the {step} ({status}): {detail}", details)
