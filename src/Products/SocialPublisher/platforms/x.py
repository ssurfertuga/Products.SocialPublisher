"""X platform module (DESIGN.md, section 5.2). Standard library only.

OAuth 2.0 user context (Authorization Code Flow with PKCE, confidential client): apps created at X on or
after 2026-12-01 have no OAuth 1.0a, and X retires 1.0a for all apps on 2027-03-31. The owner connects the
account once in the browser ("Connect to X"); the access token lives about two hours and is refreshed with
the refresh token (scope offline.access). Posts: POST {api_base}/2/tweets with "Authorization: Bearer".
Errors from the API are data: shortened, never acted on beyond the status code.
"""

import base64
import hashlib
import http.client
import ipaddress
import json
import secrets
import ssl
import time
import uuid
from urllib.parse import quote
from urllib.parse import urlencode
from urllib.parse import urlsplit

from Products.SocialPublisher.lib import textlen
from Products.SocialPublisher.platforms.base import BudgetError
from Products.SocialPublisher.platforms.base import ConfigError
from Products.SocialPublisher.platforms.base import Field
from Products.SocialPublisher.platforms.base import PermanentError
from Products.SocialPublisher.platforms.base import Platform
from Products.SocialPublisher.platforms.base import TemporaryError
from Products.SocialPublisher.platforms.base import UnknownOutcomeError

DEFAULT_API = "https://api.x.com"
DEFAULT_AUTHORIZE = "https://x.com/i/oauth2/authorize"
SCOPES = ("tweet.read", "tweet.write", "users.read", "offline.access", "media")
REFRESH_MARGIN = 300                        # refresh when the access token expires within 5 minutes
MAX_RESPONSE = 256 * 1024
MB = 1024 * 1024
LIMITS = {"image": 5 * MB, "gif": 15 * MB, "video": 512 * MB}
SIMPLE_MAX = 5 * MB                         # one-request upload; larger GIFs and all videos go in pieces
CHUNK = 4 * MB
MAX_IMAGES = 4
PROCESSING_WAIT = 300                       # seconds to wait for X to process a video


def short(text, limit=300):
	text = "".join(ch if ch.isprintable() else " " for ch in str(text))
	return text[:limit]


def multipart(fields):
	"""(body, content type) of a multipart/form-data body. fields: (name, value, filename or None, type or None)."""
	boundary = uuid.uuid4().hex
	parts = []
	for name, value, filename, content_type in fields:
		head = f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'
		if filename is not None:
			safe = "".join(ch for ch in filename if ch.isprintable() and ch not in '"\\')[:100] or "file"
			head += f'; filename="{safe}"\r\nContent-Type: {content_type or "application/octet-stream"}'
		parts.append(head.encode("utf-8") + b"\r\n\r\n")
		parts.append(value if isinstance(value, bytes) else str(value).encode("utf-8"))
		parts.append(b"\r\n")
	parts.append(f"--{boundary}--\r\n".encode("ascii"))
	return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def check_url(url, label):
	"""The URL's parts if it is https:// (http:// only to this machine, for tests); else ConfigError."""
	parts = urlsplit(url)
	host = parts.hostname or ""
	if parts.scheme == "https" and host:
		return parts
	if parts.scheme == "http":
		try:
			if host == "localhost" or ipaddress.ip_address(host).is_loopback:
				return parts
		except ValueError:
			pass
	raise ConfigError(f"the {label} must be https:// (http:// only to this machine, for tests)")


class X(Platform):
	id = "x"
	title = "X (Twitter)"
	max_length = textlen.MAX_WEIGHTED
	uses_authorization = True
	media_support = True
	balance_support = True
	fields = (
		Field("client_id", "Client ID", required=True,
			help="From the app's keys page at X (OAuth 2.0 Client ID and Client Secret). The Consumer Key, "
				"Consumer Key Secret and Bearer Token are not used."),
		Field("client_secret", "Client Secret", secret=True, required=True,
			help="Shown by X only when it is generated: if you did not copy it, generate a new one."),
		Field("price_post_usd", "Price of a post (USD)", type="float", default=0.015,
			help="As charged by X for your plan; used for the budget only."),
		Field("price_link_usd", "Price of a post with a link (USD)", type="float", default=0.20),
		Field("price_alt_usd", "Price of an image description (alt text) (USD)", type="float", default=0.005,
			help="X charges each alt text as a media metadata request."),
		Field("monthly_budget_usd", "Monthly budget (USD, 0 = no limit)", type="float", default=0.0),
		Field("long_post_length", "Longest post with X Premium (characters)", type="int", default=25000, advanced=True,
			help="Used when X reports a subscription (subscription_type other than None) at Connect or Test "
				"connection; other accounts: 280."),
		Field("api_base", "API address", default=DEFAULT_API, advanced=True,
			help="Change only for tests."),
		Field("callback_url", "Callback URL (only if different)", default="",
			help="Empty: the Callback URL shown below. Enter another address only if X does not accept that one "
				"(e.g. it is not https://); it must be registered at X exactly. If the browser cannot open it, "
				"finish by pasting the address."),
		Field("authorize_url", "Authorization page", default=DEFAULT_AUTHORIZE, advanced=True,
			help="Change only for tests."),
	)

	# Settings

	def _api(self):
		parts = check_url((self.setting("api_base") or DEFAULT_API).rstrip("/"), "API address")
		return f"{parts.scheme}://{parts.netloc}{parts.path}"

	def _validate_app(self):
		"""Settings needed to connect (no tokens yet)."""
		super().validate()
		self._api()
		check_url(self.setting("authorize_url") or DEFAULT_AUTHORIZE, "authorization page")
		if self.setting("callback_url"):
			parts = urlsplit(self.setting("callback_url"))
			if parts.scheme not in ("https", "http") or not parts.hostname:
				raise ConfigError("the callback URL must start with https:// or http://")

	def callback_url(self, default):
		"""The redirect address to use: the override if set, else the object's own callback."""
		return (self.setting("callback_url") or "").strip() or default

	def validate(self):
		self._validate_app()
		if not self.tokens.get("refresh_token") and not self.tokens.get("access_token"):
			raise ConfigError("not connected to X: click \"Connect to X\"")

	def _username(self):
		return self.tokens.get("username", "")

	def identify(self):
		return f"@{self._username()}" if self._username() else ""

	def connection_status(self):
		if not self.tokens.get("access_token"):
			return ""
		text = f"connected as @{short(self._username(), 30)}" if self._username() else "connected"
		if self.tokens.get("connected_ts"):
			stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(self.tokens["connected_ts"]))
			text += f" since {stamp}"
		return text

	# Authorization (OAuth 2.0 with PKCE, S256)

	def start_authorization(self, redirect_uri, state):
		self._validate_app()
		verifier = secrets.token_urlsafe(64)[:96]
		challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode().rstrip("=")
		query = urlencode({
			"response_type": "code",
			"client_id": self.setting("client_id"),
			"redirect_uri": redirect_uri,
			"scope": " ".join(SCOPES),
			"state": state,
			"code_challenge": challenge,
			"code_challenge_method": "S256",
		}, quote_via=quote)
		return f"{self.setting('authorize_url') or DEFAULT_AUTHORIZE}?{query}", {"code_verifier": verifier}

	def finish_authorization(self, code, redirect_uri, private):
		self._validate_app()
		tokens = self._token_request({
			"grant_type": "authorization_code",
			"code": code,
			"redirect_uri": redirect_uri,
			"code_verifier": private["code_verifier"],
			"client_id": self.setting("client_id"),
		})
		granted = set(tokens.get("scope", "").split())
		missing = [s for s in SCOPES if granted and s not in granted]
		if missing:
			raise ConfigError(f"X did not grant {', '.join(missing)}: click Connect and allow everything the app asks for "
				f"(posting, images and video, staying connected)")
		tokens["connected_ts"] = time.time()
		self.tokens = tokens
		status, data = self._request("GET", f"{self._api()}/2/users/me?user.fields=subscription_type", None)
		if status == 200:
			user = data.get("data") or {}
			tokens["username"] = short(user.get("username", ""), 30)
			tokens["subscription_type"] = short(user.get("subscription_type") or "None", 30)
			tokens["subscription_ts"] = time.time()
		return tokens

	def needs_refresh(self):
		if not self.tokens.get("refresh_token"):
			return False
		return float(self.tokens.get("expires_ts") or 0) - REFRESH_MARGIN <= time.time()

	def refresh_tokens(self):
		self._validate_app()
		new = self._token_request({
			"grant_type": "refresh_token",
			"refresh_token": self.tokens.get("refresh_token", ""),
			"client_id": self.setting("client_id"),
		})
		if not new.get("refresh_token"):
			new["refresh_token"] = self.tokens.get("refresh_token", "")
		for key in ("username", "connected_ts", "subscription_type", "subscription_ts"):
			if key in self.tokens:
				new[key] = self.tokens[key]
		self.tokens = new
		return new

	def revoke_tokens(self):
		for kind in ("refresh_token", "access_token"):
			token = self.tokens.get(kind)
			if not token:
				continue
			try:
				self._form_request(f"{self._api()}/2/oauth2/revoke", {
					"token": token,
					"token_type_hint": kind,
					"client_id": self.setting("client_id"),
				})
			except Exception:
				pass

	def _token_request(self, params):
		status, data = self._form_request(f"{self._api()}/2/oauth2/token", params)
		if status == 200 and data.get("access_token"):
			try:
				lifetime = int(data.get("expires_in") or 7200)
			except (TypeError, ValueError):
				lifetime = 7200
			return {
				"access_token": str(data["access_token"]),
				"refresh_token": str(data.get("refresh_token") or ""),
				"expires_ts": time.time() + lifetime,
				"scope": short(data.get("scope", ""), 300),
			}
		detail = short(data.get("error_description") or data.get("error") or data.get("detail") or f"HTTP {status}")
		if status >= 500 or status == 429:
			raise TemporaryError(f"X could not issue a token now: {detail}", {"status": status})
		raise ConfigError(f"X refused the token request ({detail}): connect the account again", {"status": status})

	# Posting

	def _text(self, text, link):
		text = (text or "").strip()
		if link:
			link = link.strip()
			if link not in text:
				text = f"{text}\n{link}" if text else link
		return text

	def check(self, text, link=None):
		full = self._text(text, link)
		length = textlen.weighted_length(full)
		warnings = []
		if not full:
			return {"ok": False, "length": 0, "max_length": self.account_max_length(), "warnings": ["the text is empty"]}
		limit = self.account_max_length()
		if length > limit:
			warnings.append(f"too long for X: {length} of {limit}")
		if textlen.urls(full):
			warnings.append("contains a link: X charges more for posts with links")
		return {"ok": length <= limit, "length": length, "max_length": limit, "warnings": warnings}

	def prepare(self, text, link=None, media=None):
		self.validate()
		result = self.check(text, link)
		if not result["ok"] and not (media and not self._text(text, link)):
			raise PermanentError("; ".join(result["warnings"]) or "text not accepted")
		body = {"text": self._text(text, link)}
		payload = {"method": "POST", "url": f"{self._api()}/2/tweets", "body": body}
		if media:
			body["media"] = {"media_ids": [m["media_id"] for m in media]}
			payload["alt_texts"] = [{"id": m["media_id"], "text": m["alt"]} for m in media if m.get("alt")]
		return payload

	def _price(self, field):
		try:
			return float(self.setting(field) or 0)
		except (TypeError, ValueError):
			return 0.0

	def estimate_cost(self, payload):
		has_link = bool(textlen.urls(payload["body"]["text"]))
		cost = self._price("price_link_usd" if has_link else "price_post_usd")
		return cost + self._price("price_alt_usd") * len(payload.get("alt_texts", []))

	# Media

	def check_media(self, sources):
		if not sources:
			return []
		kinds = [source.kind for source in sources]
		for source, kind in zip(sources, kinds):
			name = short(source.info.get("filename") or source.url or "file", 80)
			if not kind:
				raise PermanentError(f"X cannot post {name} ({short(source.info.get('content_type', '?'), 40)})")
			size = source.info.get("size")
			if size and size > LIMITS[kind]:
				raise PermanentError(f"{name} is larger than X allows for {kind}s ({LIMITS[kind] // MB} MB)")
		if ("video" in kinds or "gif" in kinds) and len(kinds) > 1:
			raise PermanentError("X takes either up to 4 images, or 1 GIF, or 1 video per post")
		if len(kinds) > MAX_IMAGES:
			raise PermanentError(f"X takes at most {MAX_IMAGES} images per post")
		return []

	def _media_scope(self):
		granted = self.tokens.get("scope", "").split()
		if granted and "media" not in granted:
			raise ConfigError("the connection to X does not allow media: click \"Connect again\"")

	def dry_media(self, sources):
		self.check_media(sources)
		return [
			{"media_id": f"(uploaded when posting: {short(s.info.get('filename') or s.url or s.kind, 60)})",
				"alt": s.info.get("alt", "")}
			for s in sources
		]

	def upload_media(self, sources):
		self.validate()
		self.check_media(sources)
		self._media_scope()
		refs = []
		for source in sources:
			source.fetch()
			self.check_media([source])
			if source.kind == "video" or source.info["size"] > SIMPLE_MAX:
				media_id = self._upload_chunked(source)
			else:
				media_id = self._upload_simple(source)
			refs.append({"media_id": media_id, "alt": source.info.get("alt", "")})
		return refs

	def _category(self, source):
		return {"image": "tweet_image", "gif": "tweet_gif", "video": "tweet_video"}[source.kind]

	def _media_id(self, status, data, step):
		media_id = str((data.get("data") or {}).get("id") or "")
		if status in (200, 201, 202) and media_id.isdigit():
			return media_id
		if status in (200, 201, 202):
			raise TemporaryError(f"X answered the media {step} without a media id")
		self._raise(status, data)

	def _upload_simple(self, source):
		body, content_type = multipart([
			("media_category", self._category(source), None, None),
			("media", source.read_all(), source.info.get("filename") or "media", source.info["content_type"]),
		])
		status, data = self._request_raw("POST", f"{self._api()}/2/media/upload", body, content_type)
		return self._media_id(status, data, "upload")

	def _upload_chunked(self, source):
		status, data = self._request("POST", f"{self._api()}/2/media/upload/initialize", {
			"media_type": source.info["content_type"],
			"total_bytes": source.info["size"],
			"media_category": self._category(source),
		})
		media_id = self._media_id(status, data, "initialize")
		stream = source.open()
		index = 0
		while True:
			chunk = stream.read(CHUNK)
			if not chunk:
				break
			body, content_type = multipart([
				("segment_index", str(index), None, None),
				("media", chunk, "chunk", "application/octet-stream"),
			])
			status, data = self._request_raw("POST", f"{self._api()}/2/media/upload/{media_id}/append", body, content_type)
			if status not in (200, 201, 202, 204):
				self._raise(status, data)
			index += 1
		status, data = self._request_raw("POST", f"{self._api()}/2/media/upload/{media_id}/finalize", b"", None)
		self._media_id(status, data, "finalize")
		self._wait_processing(media_id, (data.get("data") or {}).get("processing_info"))
		return media_id

	def _wait_processing(self, media_id, info):
		deadline = time.monotonic() + PROCESSING_WAIT
		while info and info.get("state") in ("pending", "in_progress"):
			if time.monotonic() > deadline:
				raise TemporaryError("X is still processing the video: it will be tried again")
			time.sleep(min(max(int(info.get("check_after_secs") or 1), 1), 30))
			status, data = self._request(
				"GET", f"{self._api()}/2/media/upload?command=STATUS&media_id={media_id}", None)
			if status != 200:
				self._raise(status, data)
			info = (data.get("data") or {}).get("processing_info")
		if info and info.get("state") == "failed":
			error = info.get("error") or {}
			raise PermanentError(f"X could not process the video: {short(error.get('message') or error or 'failed', 200)}")

	def send(self, payload):
		self.validate()
		alt_failed = []
		for alt in payload.get("alt_texts", []):
			status, data = self._request("POST", f"{self._api()}/2/media/metadata", {
				"id": alt["id"],
				"metadata": {"alt_text": {"text": alt["text"][:1000]}},
			})
			if status not in (200, 201):
				alt_failed.append(alt["id"])
		status, data = self._request("POST", payload["url"], payload["body"])
		post_id = str((data.get("data") or {}).get("id") or "")
		if status in (200, 201) and post_id.isdigit():
			user = self._username() or "i/web"
			details = {"status": status}
			if alt_failed:
				details["alt_text_not_saved"] = ", ".join(alt_failed)
			return {
				"remote_id": post_id,
				"url": f"https://x.com/{user}/status/{post_id}",
				"details": details,
			}
		if status in (200, 201):
			raise UnknownOutcomeError("X answered without a post id: check on X whether the post exists",
				{"status": status})
		self._raise(status, data)

	def balance(self):
		"""Pay-per-use credit balance: GET /2/usage/credits (docs.x.com, read 2026-12-14)."""
		self.validate()
		status, data = self._request("GET", f"{self._api()}/2/usage/credits", None)
		if status != 200:
			self._raise(status, data)
		info = data.get("data") or {}
		try:
			total = float(info["total_balance"])
			parts = [
				("Prepaid", float(info.get("prepaid_balance", 0))),
				("Free credits", float(info.get("free_balance", 0))),
			]
		except (KeyError, TypeError, ValueError):
			raise TemporaryError("X sent no readable balance", {"status": status})
		grants = []
		for grant in info.get("free_grants") or []:
			if isinstance(grant, dict):
				grants.append({"amount": float(grant.get("amount") or 0), "expires": short(grant.get("expires_at") or "", 40)})
		return {"total": total, "currency": "USD", "parts": parts, "grants": grants}

	def _premium(self):
		return self.tokens.get("subscription_type") not in (None, "", "None")

	def account_max_length(self):
		if self._premium():
			try:
				return max(textlen.MAX_WEIGHTED, int(self.setting("long_post_length") or 0))
			except (TypeError, ValueError):
				return textlen.MAX_WEIGHTED
		return textlen.MAX_WEIGHTED

	def limit_note(self):
		if self._premium():
			return f"X {short(self.tokens['subscription_type'], 30)}"
		if self.tokens.get("access_token") and "subscription_type" not in self.tokens:
			return "Test connection to check for X Premium"
		return ""

	def test_connection(self):
		self.validate()
		status, data = self._request("GET", f"{self._api()}/2/users/me?user.fields=subscription_type", None)
		if status == 200:
			user = data.get("data") or {}
			username = short(user.get("username", ""), 30)
			ok = not self._username() or username.lower() == self._username().lower()
			message = f"logged in as @{username}"
			if not ok:
				message += f", but the account was connected as @{self._username()}: connect it again"
			subscription = short(user.get("subscription_type") or "None", 30)
			self.tokens["subscription_type"] = subscription
			self.tokens["subscription_ts"] = time.time()
			message += f"; subscription: {subscription}, longest post {self.account_max_length()} characters"
			return {"ok": ok, "message": message, "tokens": self.tokens}
		try:
			self._raise(status, data)
		except Exception as exc:
			return {"ok": False, "message": short(exc)}

	# HTTP

	def _connection(self, parts):
		if parts.scheme == "https":
			return http.client.HTTPSConnection(
				parts.hostname, parts.port, timeout=self.timeout, context=ssl.create_default_context())
		return http.client.HTTPConnection(parts.hostname, parts.port, timeout=self.timeout)

	def _exchange(self, method, url, raw, headers):
		"""(status, parsed JSON dict). Errors before the request is sent are temporary; errors while waiting
		for the answer make the outcome of a post unknown."""
		parts = urlsplit(url)
		path = parts.path + (f"?{parts.query}" if parts.query else "")
		headers = dict(headers, **{"User-Agent": "Products.SocialPublisher", "Accept": "application/json"})
		conn = self._connection(parts)
		try:
			try:
				conn.request(method, path, body=raw, headers=headers)
			except (OSError, http.client.HTTPException) as exc:
				raise TemporaryError(f"could not send the request: {short(exc, 120)}") from None
			try:
				response = conn.getresponse()
				status = response.status
				reset = response.getheader("x-rate-limit-reset", "")
				content = response.read(MAX_RESPONSE)
			except (OSError, http.client.HTTPException) as exc:
				if method == "POST" and parts.path.endswith("/2/tweets"):
					raise UnknownOutcomeError(
						f"no answer after sending ({short(exc, 120)}): check on X whether the post exists") from None
				raise TemporaryError(f"no answer: {short(exc, 120)}") from None
		finally:
			conn.close()
		try:
			data = json.loads(content.decode("utf-8")) if content else {}
		except (UnicodeDecodeError, ValueError):
			data = {"detail": short(content[:300])}
		if not isinstance(data, dict):
			data = {}
		if reset:
			data["_rate_limit_reset"] = short(reset, 20)
		return status, data

	def _request(self, method, url, body):
		"""API request with the account's access token (Bearer)."""
		headers = {"Authorization": f"Bearer {self.tokens.get('access_token', '')}"}
		raw = None
		if body is not None:
			raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
			headers["Content-Type"] = "application/json"
		return self._exchange(method, url, raw, headers)

	def _request_raw(self, method, url, raw, content_type):
		"""API request with a prepared body (multipart uploads)."""
		headers = {"Authorization": f"Bearer {self.tokens.get('access_token', '')}"}
		if content_type:
			headers["Content-Type"] = content_type
		return self._exchange(method, url, raw, headers)

	def _form_request(self, url, params):
		"""Token endpoint request, authenticated as the app (HTTP Basic, confidential client)."""
		pair = f"{self.setting('client_id')}:{self.setting('client_secret')}".encode("utf-8")
		headers = {
			"Authorization": "Basic " + base64.b64encode(pair).decode("ascii"),
			"Content-Type": "application/x-www-form-urlencoded",
		}
		return self._exchange("POST", url, urlencode(params).encode("ascii"), headers)

	def _raise(self, status, data):
		detail = short(
			data.get("detail")
			or data.get("title")
			or "; ".join(str(e.get("message", "")) for e in data.get("errors", []) if isinstance(e, dict))
			or f"HTTP {status}"
		)
		details = {"status": status, "detail": detail}
		if data.get("_rate_limit_reset"):
			details["rate_limit_reset"] = data["_rate_limit_reset"]
		if status == 401:
			raise PermanentError(f"authentication failed ({detail}): connect the account again", details)
		if status == 402:
			raise BudgetError(f"X reports no credits: {detail}", details)
		if status == 403 and "duplicate" in detail.lower():
			raise PermanentError(f"duplicate post: {detail}", details)
		if status == 429:
			raise TemporaryError(f"rate limited: {detail}", details)
		if status >= 500:
			raise TemporaryError(f"X server error {status}: {detail}", details)
		raise PermanentError(f"refused ({status}): {detail}", details)
