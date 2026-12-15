"""Facebook Pages and Instagram professional accounts through Meta's Graph API (developers.facebook.com,
read 2026-12-14; Graph API v27.0 in the examples).

One Meta app (developers.facebook.com, use case for managing Pages / Instagram content). Facebook Login:
authorize https://www.facebook.com/<version>/dialog/oauth → code → GET /oauth/access_token (short-lived user
token) → grant_type=fb_exchange_token (long-lived user token, about 60 days) → GET /me/accounts: the Pages the
user manages with their Page tokens (Page tokens from a long-lived user token do not expire).
- Facebook Page: POST /{page}/feed (message, link); photos POST /{page}/photos (multipart "source", caption);
  several photos: each with published=false, then /feed with attached_media; video POST /{page}/videos.
- Instagram (professional account linked to the Page, Page token): POST /{ig}/media (image_url, or video_url with
  media_type=REELS, caption; carousel: children with is_carousel_item, then media_type=CAROUSEL) → poll
  status_code until FINISHED → POST /{ig}/media_publish (creation_id). Meta downloads media from public URLs:
  uploaded files are offered at the object's temporary signed address (public_address). 100 posts per 24 hours.
Your own Pages and accounts can post while the app is in development mode; other people's need App Review.
"""

import http.client
import json
import ssl
import time
import uuid
from urllib.parse import quote
from urllib.parse import urlencode
from urllib.parse import urlsplit

from Products.SocialPublisher.lib import media as media_lib
from Products.SocialPublisher.platforms.base import ConfigError
from Products.SocialPublisher.platforms.base import Field
from Products.SocialPublisher.platforms.base import PermanentError
from Products.SocialPublisher.platforms.base import Platform
from Products.SocialPublisher.platforms.base import TemporaryError
from Products.SocialPublisher.platforms.base import UnknownOutcomeError

DEFAULT_GRAPH = "https://graph.facebook.com"
DEFAULT_DIALOG = "https://www.facebook.com"
DEFAULT_VERSION = "v27.0"
MB = 1024 * 1024
MAX_RESPONSE = 512 * 1024
PROCESSING_WAIT = 300
RATE_CODES = (4, 17, 32, 613, 80001)
TEMPORARY_CODES = (1, 2)


def short(text, limit=300):
	text = "".join(ch if ch.isprintable() else " " for ch in str(text))
	return text if len(text) <= limit else text[: limit - 1] + "…"


class Meta(Platform):
	"""Common part: the Meta app, Facebook Login, the chosen Page, Graph API calls."""

	uses_authorization = True
	media_support = True
	scopes = ()
	fields = (
		Field("app_id", "App ID", required=True,
			help="From your app at developers.facebook.com (App settings → Basic)."),
		Field("app_secret", "App secret", secret=True, required=True),
		Field("page", "Facebook Page (name or id)", default="",
			help="The Page to use when you manage more than one. Empty: your only Page."),
		Field("config_id", "Login configuration ID (Facebook Login for Business)", default="",
			help="Only if your app uses Facebook Login for Business: create a configuration (User access token) with "
				"the permissions listed under this account type in the README, and enter its ID. Empty: classic "
				"Facebook Login with the permission list."),
		Field("callback_url", "Callback URL (only if different)", default="",
			help="Leave empty to use this object's address. Add the same URL under Facebook Login → Valid OAuth Redirect URIs."),
		Field("graph_version", "Graph API version", default=DEFAULT_VERSION, advanced=True,
			help="Meta retires versions after about two years: raise it when Meta announces it."),
		Field("graph_base", "Graph API address", default=DEFAULT_GRAPH, advanced=True),
		Field("dialog_base", "Login dialog address", default=DEFAULT_DIALOG, advanced=True),
	)

	# Settings and connection

	def _base(self, field, default):
		url = str(self.setting(field) or default).rstrip("/")
		parts = urlsplit(url)
		if parts.scheme != "https" and parts.hostname not in ("127.0.0.1", "localhost"):
			raise ConfigError(f"the {field.replace('_', ' ')} must start with https://")
		return url

	def _graph(self, path):
		version = str(self.setting("graph_version") or DEFAULT_VERSION).strip()
		return f"{self._base('graph_base', DEFAULT_GRAPH)}/{version}{path}"

	def _validate_app(self):
		super().validate()
		self._base("graph_base", DEFAULT_GRAPH)
		self._base("dialog_base", DEFAULT_DIALOG)
		version = str(self.setting("graph_version") or DEFAULT_VERSION)
		if not (version.startswith("v") and version[1:].replace(".", "").isdigit()):
			raise ConfigError("the Graph API version has the form v27.0")
		if not str(self.setting("config_id") or "").strip().isdigit() and str(self.setting("config_id") or "").strip():
			raise ConfigError("the login configuration ID is a number (Facebook Login for Business → Configurations)")

	def callback_url(self, default):
		return (self.setting("callback_url") or "").strip() or default

	def _page(self):
		"""The chosen Page: {"id", "name", "token", ...} from the connection."""
		pages = self.tokens.get("pages") or []
		wanted = str(self.setting("page") or "").strip()
		if wanted:
			for page in pages:
				if wanted in (page["id"], page["name"]):
					return page
			names = ", ".join(p["name"] for p in pages) or "none"
			raise ConfigError(f"the Page {short(wanted, 60)} is not among your Pages ({short(names, 200)}): check the "
				f"Page setting, or Connect again and allow it")
		if len(pages) == 1:
			return pages[0]
		if not pages:
			raise ConfigError("the connection gives access to no Facebook Page: Connect again and choose your Page")
		raise ConfigError("you manage several Pages: enter one in the Page setting ("
			+ short(", ".join(p["name"] for p in pages), 200) + ")")

	def validate(self):
		self._validate_app()
		if not self.tokens.get("pages") and not self.tokens.get("user_token"):
			raise ConfigError("not connected to Facebook: click \"Connect\"")
		self._page()

	def connection_status(self):
		if not self.tokens.get("user_token"):
			return ""
		text = f"connected as {short(self.tokens.get('user_name') or 'a Facebook user', 60)}"
		try:
			page = self._page()
			text += f", Page {short(page['name'], 60)}"
		except ConfigError as exc:
			text += f" ({exc})"
		return text

	def start_authorization(self, redirect_uri, state):
		self._validate_app()
		version = str(self.setting("graph_version") or DEFAULT_VERSION)
		params = {
			"client_id": self.setting("app_id"),
			"redirect_uri": redirect_uri,
			"state": state,
			"response_type": "code",
		}
		config = str(self.setting("config_id") or "").strip()
		if config:
			params["config_id"] = config
			params["override_default_response_type"] = "true"
		else:
			params["scope"] = ",".join(self.scopes)
		query = urlencode(params, quote_via=quote)
		return f"{self._base('dialog_base', DEFAULT_DIALOG)}/{version}/dialog/oauth?{query}", {}

	def finish_authorization(self, code, redirect_uri, private):
		self._validate_app()
		short_token = self._get("/oauth/access_token", {
			"client_id": self.setting("app_id"),
			"client_secret": self.setting("app_secret"),
			"redirect_uri": redirect_uri,
			"code": code,
		}, token=None, step="connect")["access_token"]
		long = self._get("/oauth/access_token", {
			"grant_type": "fb_exchange_token",
			"client_id": self.setting("app_id"),
			"client_secret": self.setting("app_secret"),
			"fb_exchange_token": short_token,
		}, token=None, step="connect")
		user_token = long["access_token"]
		granted = self._get("/me/permissions", {}, token=user_token, step="connect").get("data") or []
		allowed = {p.get("permission") for p in granted if p.get("status") == "granted"}
		missing = [s for s in self.scopes if s not in allowed]
		if missing:
			if str(self.setting("config_id") or "").strip():
				raise ConfigError(f"Facebook did not grant {', '.join(missing)}: add {'them' if len(missing) > 1 else 'it'} "
					f"to the login configuration in your Meta app, then click Connect and allow everything")
			raise ConfigError(f"Facebook did not grant {', '.join(missing)}: click Connect and allow everything, "
				f"including your Page{'s' if len(missing) > 1 else ''}")
		me = self._get("/me", {"fields": "id,name"}, token=user_token, step="connect")
		accounts = self._get("/me/accounts", {"fields": "id,name,access_token,instagram_business_account{id,username}"},
			token=user_token, step="connect").get("data") or []
		pages = []
		for page in accounts:
			if not page.get("access_token"):
				continue
			entry = {"id": short(page["id"], 40), "name": short(page.get("name", ""), 100), "token": page["access_token"]}
			ig = page.get("instagram_business_account") or {}
			if ig.get("id"):
				entry["ig_id"] = short(ig["id"], 40)
				entry["ig_username"] = short(ig.get("username", ""), 60)
			pages.append(entry)
		now = time.time()
		tokens = {
			"user_token": user_token,
			"user_expires_ts": now + int(long.get("expires_in") or 0) if long.get("expires_in") else 0,
			"user_id": short(me.get("id", ""), 40),
			"user_name": short(me.get("name", ""), 60),
			"pages": pages,
			"connected_ts": now,
		}
		self.tokens = tokens
		return tokens

	def revoke_tokens(self):
		token = self.tokens.get("user_token")
		if not token:
			return
		try:
			self._call("DELETE", self._graph("/me/permissions"), None, token=token, step="disconnect")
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
		limit = self.max_length
		if not full:
			return {"ok": False, "length": 0, "max_length": limit, "warnings": ["the text is empty"]}
		warnings = []
		if len(full) > limit:
			warnings.append(f"too long for {self.title}: {len(full)} of {limit}")
		return {"ok": len(full) <= limit, "length": len(full), "max_length": limit, "warnings": warnings}

	def _check_kinds(self, sources):
		for source in sources:
			if not source.kind:
				name = short(source.info.get("filename") or source.url or "file", 80)
				raise PermanentError(f"{self.title} cannot post {name} ({short(source.info.get('content_type', '?'), 40)})")

	def dry_media(self, sources):
		self.check_media(sources)
		return [{"index": i, "kind": s.kind, "alt": s.info.get("alt", ""),
			"name": short(s.info.get("filename") or s.url or "file", 80)} for i, s in enumerate(sources)]

	def upload_media(self, sources):
		for source in sources:
			source.fetch()
		return self.dry_media(sources)

	def test_connection(self):
		self.validate()
		page = self._page()
		info = self._get(f"/{page['id']}", {"fields": "id,name"}, token=page["token"], step="test")
		return {"ok": True, "message": f"{self.connection_status()}; the Page answers as {short(info.get('name', ''), 80)}"}

	# HTTP

	def _get(self, path, params, token, step):
		query = dict(params)
		if token:
			query["access_token"] = token
		return self._call("GET", self._graph(path) + "?" + urlencode(query), None, token=None, step=step)

	def _call(self, method, url, fields, token, step, files=(), post=False):
		"""Graph API call. fields: form fields (urlencoded, or multipart with files [(name, MediaSource)])."""
		fields = dict(fields or {})
		if token:
			fields["access_token"] = token
		parts_url = urlsplit(url)
		if files:
			boundary = uuid.uuid4().hex
			body = [b"".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8")
				for k, v in fields.items())]
			for name, source in files:
				filename = short(source.info.get("filename") or "file", 100).replace('"', "")
				body.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
					f"Content-Type: {source.info.get('content_type') or 'application/octet-stream'}\r\n\r\n").encode("utf-8"))
				body.append(source)
				body.append(b"\r\n")
			body.append(f"--{boundary}--\r\n".encode())
			headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
		elif fields:
			body = [urlencode(fields).encode("utf-8")]
			headers = {"Content-Type": "application/x-www-form-urlencoded"}
		else:
			body = []
			headers = {}
		headers["Content-Length"] = str(sum(len(p) if isinstance(p, bytes) else p.info["size"] for p in body))
		headers["User-Agent"] = "Products.SocialPublisher"
		timeout = max(self.timeout, 300) if files else self.timeout
		if parts_url.scheme == "https":
			conn = http.client.HTTPSConnection(parts_url.hostname, parts_url.port, timeout=timeout,
				context=ssl.create_default_context())
		else:
			conn = http.client.HTTPConnection(parts_url.hostname, parts_url.port, timeout=timeout)
		path = parts_url.path + (f"?{parts_url.query}" if parts_url.query else "")
		try:
			try:
				conn.putrequest(method, path)
				for name, value in headers.items():
					conn.putheader(name, value)
				conn.endheaders()
				for part in body:
					if isinstance(part, bytes):
						conn.send(part)
					else:
						stream = part.open()
						while chunk := stream.read(256 * 1024):
							conn.send(chunk)
			except (OSError, http.client.HTTPException) as exc:
				if post and files:
					raise UnknownOutcomeError(f"the upload broke off ({short(exc, 120)}): check {self.title}") from None
				raise TemporaryError(f"could not reach {self.title}: {short(exc, 120)}") from None
			try:
				response = conn.getresponse()
				status = response.status
				content = response.read(MAX_RESPONSE)
			except (OSError, http.client.HTTPException) as exc:
				if post:
					raise UnknownOutcomeError(f"no answer after sending ({short(exc, 120)}): check {self.title}") from None
				raise TemporaryError(f"no answer from {self.title}: {short(exc, 120)}") from None
		finally:
			conn.close()
		try:
			data = json.loads(content.decode("utf-8")) if content else {}
		except (UnicodeDecodeError, ValueError):
			data = {}
		data = data if isinstance(data, dict) else {}
		if status == 200 and "error" not in data:
			return data
		error = data.get("error") if isinstance(data.get("error"), dict) else {}
		code = error.get("code")
		detail = short(error.get("error_user_msg") or error.get("message") or f"HTTP {status}", 200)
		details = {"status": status, "code": code, "detail": detail, "step": step}
		if code == 190 or status == 401:
			raise ConfigError(f"Facebook refused the connection ({detail}): click Connect again", details)
		if code in RATE_CODES or status == 429:
			raise TemporaryError(f"{self.title} rate limit ({detail})", details)
		if code in TEMPORARY_CODES or status >= 500:
			raise TemporaryError(f"{self.title} error ({detail})", details)
		if code in (10, 200) or (isinstance(code, int) and 200 <= code < 300):
			raise ConfigError(f"{self.title} permission missing ({detail}): Connect again and allow it", details)
		raise PermanentError(f"{self.title} refused the {step} ({detail})", details)


class Facebook(Meta):
	id = "facebook"
	title = "Facebook Page"
	max_length = 63206
	scopes = ("pages_show_list", "pages_read_engagement", "pages_manage_posts")

	def identify(self):
		try:
			return self._page()["name"]
		except ConfigError:
			return ""

	def profile_url(self):
		try:
			return f"https://www.facebook.com/{self._page()['id']}"
		except ConfigError:
			return ""

	def check_media(self, sources):
		if not sources:
			return []
		self._check_kinds(sources)
		if any(s.kind == "video" for s in sources) and len(sources) > 1:
			raise PermanentError("a Facebook post takes either photos or one video")
		return []

	media_at_send = True

	def prepare(self, text, link=None, media=None):
		full = self._text(text, link)
		result = self.check(text, link)
		if not result["ok"] and not (media and not full):
			raise PermanentError("; ".join(result["warnings"]))
		return {"text": (text or "").strip(), "link": (link or "").strip(), "message": full, "media": list(media or [])}

	def send(self, payload, media=None):
		self.validate()
		page = self._page()
		token = page["token"]
		if payload.get("media"):
			if not media or len(media) != len(payload["media"]):
				raise PermanentError("the files of this post are not available any more")
			for source in media:
				source.fetch()
			message = payload["message"]
			if len(media) == 1 and media[0].kind == "video":
				data = self._call("POST", self._graph(f"/{page['id']}/videos").replace("graph.facebook", "graph-video.facebook"),
					{"description": message}, token=token, step="video", files=[("source", media[0])], post=True)
				post_id = str(data.get("id") or "")
				return self._done(post_id, f"https://www.facebook.com/{page['id']}/videos/{post_id}" if post_id else "")
			if len(media) == 1:
				data = self._call("POST", self._graph(f"/{page['id']}/photos"), {"caption": message}, token=token,
					step="photo", files=[("source", media[0])], post=True)
				return self._done(str(data.get("post_id") or data.get("id") or ""))
			attached = {}
			for i, source in enumerate(media):
				data = self._call("POST", self._graph(f"/{page['id']}/photos"), {"published": "false"}, token=token,
					step="photo", files=[("source", source)])
				attached[f"attached_media[{i}]"] = json.dumps({"media_fbid": data["id"]})
			data = self._call("POST", self._graph(f"/{page['id']}/feed"), dict(attached, message=message), token=token,
				step="post", post=True)
			return self._done(str(data.get("id") or ""))
		fields = {"message": payload["text"]} if payload["text"] else {}
		if payload["link"]:
			fields["link"] = payload["link"]
			if payload["link"] not in payload["text"] and not payload["text"]:
				fields.pop("message", None)
		data = self._call("POST", self._graph(f"/{page['id']}/feed"), fields, token=token, step="post", post=True)
		return self._done(str(data.get("id") or ""))

	def _done(self, post_id, url=""):
		if not post_id:
			raise UnknownOutcomeError("Facebook answered without a post id: check the Page")
		return {"remote_id": post_id, "url": url or f"https://www.facebook.com/{post_id}", "details": {}}


class Instagram(Meta):
	id = "instagram"
	title = "Instagram"
	max_length = 2200
	scopes = ("pages_show_list", "pages_read_engagement", "instagram_basic", "instagram_content_publish")
	media_required = True
	media_at_send = True
	poll_seconds = 3
	ratio_range = (4 / 5, 1.91)          # width / height Instagram accepts for images (outside: padded)

	def _ig(self):
		page = self._page()
		if not page.get("ig_id"):
			raise ConfigError(f"the Page {short(page['name'], 60)} has no Instagram professional account linked: link it "
				f"in the Page's settings (Linked accounts), then Connect again")
		return page

	def validate(self):
		super().validate()
		self._ig()

	def identify(self):
		try:
			page = self._ig()
		except ConfigError:
			return ""
		return f"@{page.get('ig_username', '')}" if page.get("ig_username") else page["ig_id"]

	def profile_url(self):
		try:
			name = self._ig().get("ig_username")
		except ConfigError:
			return ""
		return f"https://www.instagram.com/{name}/" if name else ""

	def check_media(self, sources):
		if not sources:
			return []
		self._check_kinds(sources)
		if len(sources) > 10:
			raise PermanentError("Instagram takes at most 10 images or videos per post")
		for source in sources:
			name = short(source.info.get("filename") or source.url or "file", 80)
			content_type = source.info.get("content_type")
			if source.kind == "video" and content_type not in ("video/mp4", "video/quicktime"):
				raise PermanentError(f"Instagram takes videos as MP4 or MOV only: {name}")
			if source.kind != "video" and content_type != "image/jpeg" and not media_lib.can_convert():
				raise PermanentError(f"Instagram takes images as JPEG only: {name} is {short(content_type or '?', 40)} "
					f"(converting needs Pillow)")
			if not self._direct_url(source) and not self.public_base:
				if source.kind != "video" and content_type != "image/jpeg":
					reason = "it is converted to JPEG first"
				elif source.url and not self._fits(source):
					reason = "its shape is outside 4:5 to 1.91:1, so it is padded first"
				else:
					reason = "it is not on the web"
				raise PermanentError(f"Instagram downloads {name} from a public https address, and {reason}: this needs "
					f"the object on its public https site (property public_address). Or give a JPEG by web address")
		return []

	def _fits(self, source):
		"""True unless the image is known to be outside Instagram's shapes (4:5 to 1.91:1; unknown counts as fitting)."""
		if source.kind == "video":
			return True
		try:
			ratio = media_lib.image_ratio(source.open())
		except media_lib.MediaError:
			return True
		low, high = self.ratio_range
		return ratio is None or low - 0.005 <= ratio <= high + 0.005

	def _direct_url(self, source):
		"""The source's own web address when Instagram can fetch it as it is (MP4/MOV video, or a JPEG image whose
		shape Instagram accepts)."""
		if not source.url.startswith("https://"):
			return ""
		if source.kind == "video" or (source.info.get("content_type") == "image/jpeg" and self._fits(source)):
			return source.url
		return ""

	def _public_url(self, source):
		"""Address Instagram downloads the source from: its own, or a temporary one of the object (JPEG if needed)."""
		direct = self._direct_url(source)
		if direct:
			return direct
		if not self.public_file or not self.public_base:
			raise PermanentError("Instagram needs the files on a public https address (property public_address)")
		source.fetch()
		if source.kind != "video" and (source.info.get("content_type") != "image/jpeg" or not self._fits(source)):
			try:
				data = media_lib.to_jpeg(source.open(), ratio=self.ratio_range)
			except media_lib.MediaError as exc:
				raise PermanentError(str(exc)) from None
			return self.public_file(data, "image/jpeg")
		return self.public_file(source.open(), source.info.get("content_type"))

	def prepare(self, text, link=None, media=None):
		if not media:
			raise PermanentError("an Instagram post needs an image or video")
		full = self._text(text, link)
		result = self.check(text, link)
		if full and not result["ok"]:
			raise PermanentError("; ".join(result["warnings"]))
		return {"caption": full, "media": list(media)}

	def send(self, payload, media=None):
		self.validate()
		page = self._ig()
		token = page["token"]
		if not media or len(media) != len(payload["media"]):
			raise PermanentError("the files of this post are not available any more")
		self.check_media(media)
		ig = page["ig_id"]
		urls = [self._public_url(source) for source in media]
		media = list(zip(media, urls))
		if len(media) == 1:
			creation = self._container(ig, media[0], token, {"caption": payload["caption"]})
		else:
			children = [self._container(ig, source, token, {"is_carousel_item": "true"}) for source in media]
			for child in children:
				self._wait(child, token)
			creation = self._call("POST", self._graph(f"/{ig}/media"), {"media_type": "CAROUSEL",
				"children": ",".join(children), "caption": payload["caption"]}, token=token, step="carousel")["id"]
		self._wait(creation, token)
		data = self._call("POST", self._graph(f"/{ig}/media_publish"), {"creation_id": creation}, token=token,
			step="publish", post=True)
		media_id = str(data.get("id") or "")
		if not media_id:
			raise UnknownOutcomeError("Instagram answered without a post id: check the account")
		url = ""
		try:
			url = str(self._get(f"/{media_id}", {"fields": "permalink"}, token=token, step="link").get("permalink") or "")
		except Exception:
			pass
		return {"remote_id": media_id, "url": url if url.startswith("https://") else "", "details": {}}

	def _container(self, ig, item, token, extra):
		source, url = item
		fields = dict(extra)
		if source.kind == "video":
			fields.update(media_type="REELS" if "is_carousel_item" not in extra else "VIDEO", video_url=url)
		else:
			fields["image_url"] = url
		if source.info.get("alt") and source.kind != "video":
			fields["alt_text"] = short(source.info["alt"], 1000)
		return self._call("POST", self._graph(f"/{ig}/media"), fields, token=token, step="media")["id"]

	def test_connection(self):
		self.validate()
		page = self._ig()
		info = self._get(f"/{page['ig_id']}", {"fields": "id,username"}, token=page["token"], step="test")
		name = short(info.get("username") or page.get("ig_username") or page["ig_id"], 60)
		return {"ok": True, "message": f"{self.connection_status()}; posts to Instagram @{name}"}

	def _wait(self, container, token):
		deadline = time.time() + PROCESSING_WAIT
		while True:
			status = self._get(f"/{container}", {"fields": "status_code"}, token=token, step="status").get("status_code")
			if status in ("FINISHED", "PUBLISHED"):
				return
			if status in ("ERROR", "EXPIRED"):
				raise PermanentError(f"Instagram could not process the media ({status})")
			if time.time() > deadline:
				raise TemporaryError("Instagram is still processing the media: try again later")
			time.sleep(self.poll_seconds)
